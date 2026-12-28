from __future__ import annotations

import base64
from decimal import Decimal
from typing import Any

import base58
from solders.compute_budget import (
    set_compute_unit_limit,
    set_compute_unit_price,
)
from solders.hash import Hash
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction
from spl.token.constants import ASSOCIATED_TOKEN_PROGRAM_ID
from spl.token.instructions import get_associated_token_address

from app.blockchain.adapters.base import BroadcastResult, FeeEstimate
from app.blockchain.adapters.mainnet_readonly_rpc import (
    MainnetReadOnlyRpcPool,
    MainnetRpcError,
)
from app.blockchain.adapters.solana import TOKEN_PROGRAM, SolanaAdapter
from app.core import financial_execution
from app.core.config import Settings
from app.core.mainnet_networks import (
    SOLANA_MAINNET_CHAIN_ID,
    SOLANA_MAINNET_NETWORK_KEY,
)

SYSTEM_PROGRAM_ID = "11111111111111111111111111111111"
TOKEN_PROGRAM_ID = str(TOKEN_PROGRAM)
_CROSS_CHECKED_METHODS = frozenset(
    {
        "getAccountInfo",
        "getBlock",
        "getTokenAccountsByOwner",
        "getTokenSupply",
        "getTransaction",
    }
)
ASSOCIATED_TOKEN_PROGRAM_ID_STR = str(ASSOCIATED_TOKEN_PROGRAM_ID)
SOLANA_COMPUTE_UNIT_LIMIT = 200_000
SOLANA_SPL_COMPUTE_UNIT_LIMIT = 300_000


class SolanaMainnetAdapter(SolanaAdapter):
    network_key = SOLANA_MAINNET_NETWORK_KEY
    chain_id = SOLANA_MAINNET_CHAIN_ID
    native_symbol = "SOL"

    def __init__(
        self,
        settings: Settings,
        *,
        rpc_pool: MainnetReadOnlyRpcPool | None = None,
    ) -> None:
        if settings.is_testnet:
            raise ValueError("Solana Mainnet RPC requires NETWORK_MODE=mainnet")
        self.settings = settings
        self.rpc_pool = rpc_pool or MainnetReadOnlyRpcPool.from_settings(
            "solana",
            settings,
        )
        self.rpc_url = ""
        self.expected_testnet = False
        self._mint_decimals: dict[str, int] = {}

    async def _rpc(
        self,
        method: str,
        params: list[Any] | None = None,
    ) -> Any:
        request_params = list(params or [])
        commitment_index = {
            "getAccountInfo": 1,
            "getBlock": 1,
            "getBalance": 1,
            "getLatestBlockhash": 0,
            "getSignaturesForAddress": 1,
            "getSlot": 0,
            "getTokenSupply": 1,
            "getTokenAccountsByOwner": 2,
            "getTransaction": 1,
        }.get(method)
        if commitment_index is not None:
            while len(request_params) <= commitment_index:
                request_params.append({})
            config = request_params[commitment_index]
            if not isinstance(config, dict):
                raise ValueError("Solana RPC configuration is invalid")
            config = dict(config)
            if config.get("commitment", "finalized") != "finalized":
                raise ValueError("Solana Mainnet reads require finalized commitment")
            config["commitment"] = "finalized"
            request_params[commitment_index] = config
        if method in _CROSS_CHECKED_METHODS:
            return await self.rpc_pool.call_consistent(method, request_params)
        return await self.rpc_pool.call(method, request_params)

    async def _verify_cluster(self) -> None:
        health = await self.rpc_pool.health_check()
        if not health.healthy:
            raise MainnetRpcError("solana", "mainnet_identity_unavailable")

    async def verify_network_identity(self) -> None:
        await self._verify_cluster()

    async def get_balance(self, address: str) -> Decimal:
        await self._verify_cluster()
        owner = self.validate_address(address)
        result = await self._rpc("getBalance", [owner, {}])
        value = result.get("value") if isinstance(result, dict) else None
        if type(value) is not int or value < 0:
            raise RuntimeError("Solana Mainnet balance response is invalid")
        return Decimal(value).scaleb(-9)

    async def get_token_balance(
        self,
        address: str,
        contract: str,
        decimals: int,
    ) -> Decimal:
        await self._verify_cluster()
        owner = self.validate_address(address)
        mint = self.validate_address(contract)
        verified_decimals = await self.validate_token_mint(mint, decimals)
        accounts = await self.get_token_accounts_by_owner(owner, mint, verified_decimals)
        total = sum(item["amount"] for item in accounts)
        return Decimal(total).scaleb(-verified_decimals)

    async def get_token_accounts_by_owner(
        self,
        address: str,
        mint_address: str,
        decimals: int | None = None,
    ) -> list[dict[str, Any]]:
        await self._verify_cluster()
        owner = self.validate_address(address)
        mint = self.validate_address(mint_address)
        verified_decimals = await self.validate_token_mint(mint, decimals)
        try:
            result = await self._rpc(
                "getTokenAccountsByOwner",
                [owner, {"mint": mint}, {"encoding": "jsonParsed"}],
            )
        except MainnetRpcError as exc:
            # Some public RPC providers reject indexed owner lookups (HTTP 403).
            # Fall back to the owner's associated token account, read via getAccountInfo.
            if exc.category not in {"http_rejected", "all_providers_failed"}:
                raise
            return await self._associated_token_account(owner, mint, verified_decimals)
        accounts = result.get("value") if isinstance(result, dict) else None
        if not isinstance(accounts, list):
            raise RuntimeError("Solana Mainnet token-account response is invalid")
        found: list[dict[str, Any]] = []
        seen_addresses: set[str] = set()
        for item in accounts:
            pubkey = item.get("pubkey") if isinstance(item, dict) else None
            account = item.get("account") if isinstance(item, dict) else None
            data = account.get("data") if isinstance(account, dict) else None
            parsed = data.get("parsed") if isinstance(data, dict) else None
            info = parsed.get("info") if isinstance(parsed, dict) else None
            token_amount = info.get("tokenAmount") if isinstance(info, dict) else None
            raw_amount = token_amount.get("amount") if isinstance(token_amount, dict) else None
            account_decimals = (
                token_amount.get("decimals") if isinstance(token_amount, dict) else None
            )
            state = info.get("state") if isinstance(info, dict) else None
            if (
                not isinstance(pubkey, str)
                or self.validate_address(pubkey) != pubkey
                or pubkey in seen_addresses
                or not isinstance(account, dict)
                or account.get("owner") != TOKEN_PROGRAM_ID
                or not isinstance(data, dict)
                or data.get("program") != "spl-token"
                or not isinstance(parsed, dict)
                or parsed.get("type") != "account"
                or not isinstance(info, dict)
                or info.get("mint") != mint
                or info.get("owner") != owner
                or state not in {"initialized", "frozen"}
                or not isinstance(raw_amount, str)
                or not raw_amount.isdecimal()
                or type(account_decimals) is not int
                or account_decimals != verified_decimals
            ):
                raise RuntimeError("Solana Mainnet token account failed validation")
            seen_addresses.add(pubkey)
            found.append(
                {
                    "token_account": pubkey,
                    "owner": owner,
                    "mint": mint,
                    "program_id": TOKEN_PROGRAM_ID,
                    "amount": int(raw_amount),
                    "decimals": verified_decimals,
                }
            )
        return found

    async def _associated_token_account(
        self,
        owner: str,
        mint: str,
        verified_decimals: int,
    ) -> list[dict[str, Any]]:
        ata = str(
            get_associated_token_address(Pubkey.from_string(owner), Pubkey.from_string(mint))
        )
        account_result = await self._rpc(
            "getAccountInfo",
            [ata, {"encoding": "jsonParsed"}],
        )
        value = account_result.get("value") if isinstance(account_result, dict) else None
        if value is None:
            return []
        data = value.get("data") if isinstance(value, dict) else None
        parsed = data.get("parsed") if isinstance(data, dict) else None
        info = parsed.get("info") if isinstance(parsed, dict) else None
        token_amount = info.get("tokenAmount") if isinstance(info, dict) else None
        raw_amount = token_amount.get("amount") if isinstance(token_amount, dict) else None
        account_decimals = (
            token_amount.get("decimals") if isinstance(token_amount, dict) else None
        )
        state = info.get("state") if isinstance(info, dict) else None
        if (
            not isinstance(value, dict)
            or value.get("owner") != TOKEN_PROGRAM_ID
            or not isinstance(data, dict)
            or data.get("program") != "spl-token"
            or not isinstance(parsed, dict)
            or parsed.get("type") != "account"
            or not isinstance(info, dict)
            or info.get("mint") != mint
            or info.get("owner") != owner
            or state not in {"initialized", "frozen"}
            or not isinstance(raw_amount, str)
            or not raw_amount.isdecimal()
            or type(account_decimals) is not int
            or account_decimals != verified_decimals
        ):
            raise RuntimeError("Solana Mainnet token account failed validation")
        return [
            {
                "token_account": ata,
                "owner": owner,
                "mint": mint,
                "program_id": TOKEN_PROGRAM_ID,
                "amount": int(raw_amount),
                "decimals": verified_decimals,
            }
        ]

    async def validate_token_mint(
        self,
        mint_address: str,
        expected_decimals: int | None = None,
    ) -> int:
        mint = self.validate_address(mint_address)
        if expected_decimals is not None and (
            type(expected_decimals) is not int or not 0 <= expected_decimals <= 18
        ):
            raise ValueError("Configured SPL token decimals are invalid")
        account_result = await self._rpc(
            "getAccountInfo",
            [mint, {"encoding": "jsonParsed"}],
        )
        value = account_result.get("value") if isinstance(account_result, dict) else None
        data = value.get("data") if isinstance(value, dict) else None
        parsed = data.get("parsed") if isinstance(data, dict) else None
        mint_info = parsed.get("info") if isinstance(parsed, dict) else None
        decimals = mint_info.get("decimals") if isinstance(mint_info, dict) else None
        if (
            not isinstance(value, dict)
            or value.get("owner") != TOKEN_PROGRAM_ID
            or not isinstance(data, dict)
            or data.get("program") != "spl-token"
            or not isinstance(parsed, dict)
            or parsed.get("type") != "mint"
            or not isinstance(mint_info, dict)
            or mint_info.get("isInitialized") is not True
            or type(decimals) is not int
            or not 0 <= decimals <= 18
            or (expected_decimals is not None and decimals != expected_decimals)
        ):
            raise RuntimeError("Solana Mainnet SPL mint failed validation")

        try:
            supply_result = await self._rpc("getTokenSupply", [mint, {}])
        except MainnetRpcError as exc:
            # Public providers may reject the indexed getTokenSupply call (HTTP 403).
            # The mint account above is already validated, including its decimals.
            if exc.category not in {"http_rejected", "all_providers_failed"}:
                raise
            self._mint_decimals[mint] = decimals
            return decimals
        supply = supply_result.get("value") if isinstance(supply_result, dict) else None
        supply_decimals = supply.get("decimals") if isinstance(supply, dict) else None
        amount = supply.get("amount") if isinstance(supply, dict) else None
        if (
            type(supply_decimals) is not int
            or supply_decimals != decimals
            or not isinstance(amount, str)
            or not amount.isdecimal()
        ):
            raise RuntimeError("Solana Mainnet SPL supply failed validation")
        self._mint_decimals[mint] = decimals
        return decimals

    async def estimate_fee(
        self,
        *,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 9,
    ) -> FeeEstimate:
        await self._verify_cluster()
        if token_contract is not None:
            await self.validate_token_mint(token_contract, token_decimals)
        from solders.message import Message
        from solders.pubkey import Pubkey

        owner = Pubkey.from_string(self.validate_address(from_address))
        destination = Pubkey.from_string(self.validate_address(to_address))
        blockhash = await self._latest_blockhash()
        transfer_instructions = await self._transfer_instructions(
            owner=owner,
            destination=destination,
            value=value,
            token_contract=token_contract,
            token_decimals=token_decimals,
        )
        unit_limit = (
            SOLANA_SPL_COMPUTE_UNIT_LIMIT
            if token_contract is not None
            else SOLANA_COMPUTE_UNIT_LIMIT
        )
        fee_message = Message.new_with_blockhash(
            transfer_instructions,
            owner,
            blockhash,
        )
        priority_response = await self._rpc(
            "getRecentPrioritizationFees",
            [list(dict.fromkeys(str(key) for key in fee_message.account_keys))],
        )
        if not isinstance(priority_response, list):
            raise RuntimeError("Solana Mainnet prioritization fee response is invalid")
        observed_priorities: list[int] = []
        for item in priority_response:
            priority = item.get("prioritizationFee") if isinstance(item, dict) else None
            if type(priority) is not int or priority < 0:
                raise RuntimeError("Solana Mainnet prioritization fee is invalid")
            observed_priorities.append(priority)
        observed_priorities.sort()
        priority_price = (
            observed_priorities[(len(observed_priorities) - 1) * 3 // 4]
            if observed_priorities
            else 0
        )
        final_instructions = [set_compute_unit_limit(unit_limit)]
        if priority_price:
            final_instructions.append(set_compute_unit_price(priority_price))
        final_instructions.extend(transfer_instructions)
        message = Message.new_with_blockhash(final_instructions, owner, blockhash)
        fee_lamports = await self._estimate_message_fee(message)
        priority_fee_lamports = (
            unit_limit * priority_price + 999_999
        ) // 1_000_000
        if fee_lamports < priority_fee_lamports:
            raise RuntimeError(
                "Solana Mainnet message fee is below its quoted priority fee"
            )

        rent_lamports = 0
        if token_contract is not None:
            mint = Pubkey.from_string(self.validate_address(token_contract))
            destination_ata = get_associated_token_address(destination, mint)
            account_info = await self._rpc(
                "getAccountInfo",
                [str(destination_ata), {"encoding": "jsonParsed"}],
            )
            account_value = (
                account_info.get("value")
                if isinstance(account_info, dict)
                else None
            )
            if account_value is None:
                rent_lamports = await self._minimum_token_account_rent()

        base_fee_lamports = fee_lamports - priority_fee_lamports
        return FeeEstimate(
            gas_limit=unit_limit,
            max_fee_per_gas_wei=0,
            max_priority_fee_per_gas_wei=priority_price,
            estimated_fee_native=Decimal(fee_lamports).scaleb(-9),
            native_symbol=self.native_symbol,
            base_fee_lamports=base_fee_lamports,
            priority_fee_lamports=priority_fee_lamports,
            rent_reserve_lamports=rent_lamports,
            compute_unit_limit=unit_limit,
            compute_unit_price_micro_lamports=priority_price,
        )

    async def _minimum_token_account_rent(self) -> int:
        result = await self._rpc(
            "getMinimumBalanceForRentExemption",
            [165, {"commitment": "finalized"}],
        )
        if type(result) is not int or result <= 0:
            raise RuntimeError("Solana Mainnet token-account rent response is invalid")
        return result

    async def _latest_blockhash(self) -> Hash:
        result = await self._rpc(
            "getLatestBlockhash",
            [{"commitment": "finalized"}],
        )
        value = result.get("value") if isinstance(result, dict) else None
        blockhash = value.get("blockhash") if isinstance(value, dict) else None
        if not isinstance(blockhash, str) or not blockhash:
            raise RuntimeError("Solana Mainnet latest blockhash is invalid")
        try:
            return Hash.from_string(blockhash)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Solana Mainnet latest blockhash is invalid") from exc

    async def send_transaction(
        self,
        *,
        private_key: str = "",
        to_address: str = "",
        value: Decimal | None = None,
        token_contract: str | None = None,
        token_decimals: int = 9,
        maximum_fee_native: Decimal | None = None,
        on_signed=None,
        execution_settings: Settings | None = None,
    ) -> BroadcastResult:
        financial_execution.assert_mainnet_broadcast_allowed("Solana Mainnet broadcast")
        if not financial_execution.mainnet_broadcast_enabled():
            raise financial_execution.FinancialExecutionDisabledError(
                "Solana Mainnet broadcast is disabled"
            )
        if execution_settings is not None and execution_settings.is_testnet:
            raise financial_execution.FinancialExecutionDisabledError(
                "Solana Mainnet broadcast requires Mainnet mode"
            )
        if not private_key or not to_address or value is None:
            raise financial_execution.FinancialExecutionDisabledError(
                "Solana Mainnet broadcast is disabled"
            )
        await self._verify_cluster()
        keypair = self._keypair(private_key)
        destination = Pubkey.from_string(self.validate_address(to_address))
        blockhash = await self._latest_blockhash()
        instructions = await self._transfer_instructions(
            owner=keypair.pubkey(),
            destination=destination,
            value=value,
            token_contract=token_contract,
            token_decimals=token_decimals,
        )
        message = Message.new_with_blockhash(
            instructions,
            keypair.pubkey(),
            blockhash,
        )
        fee_lamports = await self._estimate_message_fee(message)
        estimated_fee = Decimal(fee_lamports) / Decimal(10**9)
        if maximum_fee_native is not None and estimated_fee > maximum_fee_native:
            raise ValueError("Current network fee exceeds the approved quote maximum")
        tx = Transaction.new_unsigned(message)
        tx.sign([keypair], blockhash)
        signed_hash = str(tx.signatures[0])
        if on_signed is not None:
            await on_signed(signed_hash, None)
        raw = base64.b64encode(bytes(tx)).decode()
        txid = await self._rpc(
            "sendTransaction",
            [raw, {"encoding": "base64", "preflightCommitment": "confirmed"}],
        )
        if str(txid) != signed_hash:
            raise RuntimeError("Broadcast transaction hash did not match signed transaction")
        return BroadcastResult(tx_hash=signed_hash)

    async def get_latest_block(self) -> int:
        await self._verify_cluster()
        result = await self._rpc("getSlot", [{}])
        if type(result) is not int or result < 0:
            raise RuntimeError("Solana Mainnet finalized slot is invalid")
        return result

    async def get_block_hash(self, block_number: int) -> str:
        if type(block_number) is not int or block_number < 0:
            raise ValueError("Invalid Solana Mainnet slot")
        await self._verify_cluster()
        result = await self._rpc(
            "getBlock",
            [
                block_number,
                {
                    "transactionDetails": "none",
                    "rewards": False,
                },
            ],
        )
        if not isinstance(result, dict):
            raise RuntimeError("Solana Mainnet finalized block is unavailable")
        return self.normalize_block_hash(result.get("blockhash"))

    async def verify_native_transfer_event(
        self,
        *,
        transaction_hash: str,
        recipient: str,
        amount_base_units: int,
        event_index: int,
        block_number: int,
        expected_block_hash: str,
    ) -> bool:
        if await self.get_block_hash(block_number) != expected_block_hash.lower():
            return False
        events = await self.get_native_incoming(
            recipient,
            block_number,
            block_number,
        )
        return any(
            event["tx_hash"] == transaction_hash
            and event["event_index"] == event_index
            and event["value_wei"] == amount_base_units
            and event["to"] == self.validate_address(recipient)
            for event in events
        )

    async def verify_spl_transfer_event(
        self,
        *,
        transaction_hash: str,
        recipient: str,
        mint: str,
        decimals: int,
        amount_base_units: int,
        event_index: int,
        block_number: int,
        expected_block_hash: str,
        token_account_address: str | None = None,
    ) -> bool:
        if await self.get_block_hash(block_number) != expected_block_hash.lower():
            return False
        if await self.validate_token_mint(mint, decimals) != decimals:
            return False
        if token_account_address is None:
            events = await self.get_token_transfers(
                recipient,
                mint,
                block_number,
                block_number,
            )
        else:
            events = await self.get_token_account_transfers(
                recipient,
                mint,
                token_account_address,
                block_number,
                block_number,
            )
        return any(
            event["tx_hash"] == transaction_hash
            and event["event_index"] == event_index
            and event["value"] == amount_base_units
            and event["to"] == self.validate_address(recipient)
            and event["contract_address"] == mint
            and event["decimals"] == decimals
            for event in events
        )

    async def _signatures_in_slot_range(
        self,
        address: str,
        from_slot: int,
        to_slot: int,
    ) -> list[dict[str, Any]]:
        signatures = await super()._signatures_in_slot_range(
            address,
            from_slot,
            to_slot,
        )
        if any(not self._is_solana_signature(item.get("signature")) for item in signatures):
            raise RuntimeError("Solana Mainnet transaction signature is invalid")
        return [item for item in signatures if item.get("confirmationStatus") == "finalized"]

    @staticmethod
    def _is_solana_signature(value: object) -> bool:
        if not isinstance(value, str) or not value:
            return False
        try:
            decoded = base58.b58decode(value)
        except ValueError:
            return False
        return len(decoded) == 64 and base58.b58encode(decoded).decode("ascii") == value

    @staticmethod
    def _verified_transaction(
        parsed: object,
        *,
        tx_hash: str,
        expected_slot: int,
        from_slot: int,
        to_slot: int,
    ) -> dict[str, Any] | None:
        if not isinstance(parsed, dict):
            raise RuntimeError("Solana Mainnet transaction response is invalid")
        slot = parsed.get("slot")
        transaction = parsed.get("transaction")
        signatures = transaction.get("signatures") if isinstance(transaction, dict) else None
        meta = parsed.get("meta")
        if (
            type(slot) is not int
            or slot != expected_slot
            or not from_slot <= slot <= to_slot
            or not SolanaMainnetAdapter._is_solana_signature(tx_hash)
            or not isinstance(signatures, list)
            or not signatures
            or signatures[0] != tx_hash
            or not isinstance(meta, dict)
            or "err" not in meta
        ):
            raise RuntimeError("Solana Mainnet transaction inclusion is invalid")
        if meta["err"] is not None:
            return None
        return meta

    async def get_native_incoming(
        self,
        address: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, Any]]:
        await self._verify_cluster()
        owner = self.validate_address(address)
        signatures = await self._signatures_in_slot_range(
            owner,
            from_block,
            to_block,
        )
        found: list[dict[str, Any]] = []
        for item in signatures:
            tx_hash = item["signature"]
            slot = item["slot"]
            parsed = await self._rpc(
                "getTransaction",
                [
                    tx_hash,
                    {
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": 0,
                    },
                ],
            )
            meta = self._verified_transaction(
                parsed,
                tx_hash=tx_hash,
                expected_slot=slot,
                from_slot=from_block,
                to_slot=to_block,
            )
            if meta is None:
                continue
            for event_index, instruction in self._transaction_instructions(parsed):
                parsed_instruction = instruction.get("parsed")
                if (
                    instruction.get("program") != "system"
                    or instruction.get("programId") != SYSTEM_PROGRAM_ID
                    or not isinstance(parsed_instruction, dict)
                    or parsed_instruction.get("type") not in {"transfer", "transferWithSeed"}
                ):
                    continue
                info = parsed_instruction.get("info")
                if not isinstance(info, dict) or info.get("destination") != owner:
                    continue
                source_value = info.get("source")
                source = self.validate_address(source_value)
                if source == owner:
                    continue
                amount = self._parsed_transfer_amount(info.get("lamports"))
                if amount is None:
                    raise RuntimeError("Solana Mainnet native amount is invalid")
                found.append(
                    {
                        "tx_hash": tx_hash,
                        "from": source,
                        "to": owner,
                        "value_wei": amount,
                        "block_number": slot,
                        "event_index": event_index,
                    }
                )
        return found

    @staticmethod
    def _token_balance_entries(
        meta: dict[str, Any],
        key_indexes: dict[str, int],
    ) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
        parsed_sets: list[dict[int, dict[str, Any]]] = []
        for name in ("preTokenBalances", "postTokenBalances"):
            raw_entries = meta.get(name)
            if not isinstance(raw_entries, list):
                raise RuntimeError("Solana Mainnet token balance metadata is invalid")
            entries: dict[int, dict[str, Any]] = {}
            for raw in raw_entries:
                if not isinstance(raw, dict):
                    raise RuntimeError("Solana Mainnet token balance entry is invalid")
                index = raw.get("accountIndex")
                token_mint = raw.get("mint")
                owner = raw.get("owner")
                amount_info = raw.get("uiTokenAmount")
                amount = amount_info.get("amount") if isinstance(amount_info, dict) else None
                entry_decimals = (
                    amount_info.get("decimals") if isinstance(amount_info, dict) else None
                )
                if (
                    type(index) is not int
                    or not 0 <= index < len(key_indexes)
                    or not isinstance(token_mint, str)
                    or not isinstance(amount, str)
                    or not amount.isdecimal()
                    or type(entry_decimals) is not int
                    or (owner is not None and not isinstance(owner, str))
                    or index in entries
                ):
                    raise RuntimeError("Solana Mainnet token balance entry is invalid")
                entries[index] = {
                    "mint": token_mint,
                    "owner": owner,
                    "amount": int(amount),
                    "decimals": entry_decimals,
                }
            parsed_sets.append(entries)
        return parsed_sets[0], parsed_sets[1]

    @staticmethod
    def _account_key_indexes(parsed: dict[str, Any]) -> dict[str, int]:
        transaction = parsed.get("transaction")
        message = transaction.get("message") if isinstance(transaction, dict) else None
        keys = message.get("accountKeys") if isinstance(message, dict) else None
        if not isinstance(keys, list):
            raise RuntimeError("Solana Mainnet transaction account keys are invalid")
        indexes: dict[str, int] = {}
        for index, key in enumerate(keys):
            address = key.get("pubkey") if isinstance(key, dict) else key
            if not isinstance(address, str) or address in indexes:
                raise RuntimeError("Solana Mainnet transaction account key is invalid")
            indexes[address] = index
        return indexes

    @staticmethod
    def _token_instruction_amount(
        instruction: dict[str, Any],
        *,
        mint: str,
        decimals: int,
    ) -> int:
        parsed_instruction = instruction.get("parsed")
        info = parsed_instruction.get("info") if isinstance(parsed_instruction, dict) else None
        if not isinstance(parsed_instruction, dict) or not isinstance(info, dict):
            raise RuntimeError("Solana Mainnet SPL transfer instruction is invalid")
        if parsed_instruction.get("type") == "transferChecked":
            if info.get("mint") != mint:
                raise RuntimeError("Solana Mainnet SPL transfer mint is invalid")
            token_amount = info.get("tokenAmount")
            if (
                not isinstance(token_amount, dict)
                or type(token_amount.get("decimals")) is not int
                or token_amount.get("decimals") != decimals
            ):
                raise RuntimeError("Solana Mainnet SPL transfer decimals are invalid")
            amount_value = token_amount.get("amount")
        elif parsed_instruction.get("type") == "transfer":
            amount_value = info.get("amount")
        else:
            raise RuntimeError("Solana Mainnet SPL transfer type is invalid")
        amount = SolanaAdapter._parsed_transfer_amount(amount_value)
        if amount is None:
            raise RuntimeError("Solana Mainnet SPL transfer amount is invalid")
        return amount

    async def get_token_account_lifecycle_events(
        self,
        address: str,
        contract: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, Any]]:
        await self._verify_cluster()
        owner = self.validate_address(address)
        mint = self.validate_address(contract)
        decimals = self._mint_decimals.get(mint)
        if decimals is None:
            decimals = await self.validate_token_mint(mint)
        signatures_by_id: dict[str, dict[str, Any]] = {}
        for indexed_address in (owner, mint):
            for item in await self._signatures_in_slot_range(
                indexed_address,
                from_block,
                to_block,
            ):
                signature = item["signature"]
                previous = signatures_by_id.get(signature)
                if previous is not None and previous.get("slot") != item.get("slot"):
                    raise RuntimeError("Solana Mainnet signature index returned conflicting slots")
                signatures_by_id[signature] = item
        signatures = sorted(
            signatures_by_id.values(),
            key=lambda item: (item["slot"], item["signature"]),
        )
        events: list[dict[str, Any]] = []
        for signature in signatures:
            tx_hash = signature["signature"]
            slot = signature["slot"]
            parsed = await self._rpc(
                "getTransaction",
                [
                    tx_hash,
                    {
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": 0,
                    },
                ],
            )
            meta = self._verified_transaction(
                parsed,
                tx_hash=tx_hash,
                expected_slot=slot,
                from_slot=from_block,
                to_slot=to_block,
            )
            if meta is None:
                continue
            key_indexes = self._account_key_indexes(parsed)
            pre_balances, post_balances = self._token_balance_entries(
                meta,
                key_indexes,
            )
            for event_index, instruction in self._transaction_instructions(parsed):
                parsed_instruction = instruction.get("parsed")
                if not isinstance(parsed_instruction, dict):
                    continue
                instruction_type = parsed_instruction.get("type")
                info = parsed_instruction.get("info")
                if not isinstance(info, dict):
                    continue
                program_id = instruction.get("programId")
                action: str | None = None
                token_account: object = None
                if (
                    program_id == TOKEN_PROGRAM_ID
                    and instruction.get("program") == "spl-token"
                    and instruction_type
                    in {"initializeAccount", "initializeAccount2", "initializeAccount3"}
                    and info.get("owner") == owner
                    and info.get("mint") == mint
                ):
                    action = "open"
                    token_account = info.get("account")
                elif (
                    program_id == ASSOCIATED_TOKEN_PROGRAM_ID_STR
                    and instruction.get("program") == "spl-associated-token-account"
                    and instruction_type in {"create", "createIdempotent"}
                    and info.get("wallet") == owner
                    and info.get("mint") == mint
                    and info.get("tokenProgram", TOKEN_PROGRAM_ID) == TOKEN_PROGRAM_ID
                ):
                    action = "open"
                    token_account = info.get("account")
                elif (
                    program_id == TOKEN_PROGRAM_ID
                    and instruction.get("program") == "spl-token"
                    and instruction_type == "closeAccount"
                ):
                    token_account = info.get("account")
                    token_account_index = key_indexes.get(token_account)
                    pre_entry = (
                        pre_balances.get(token_account_index)
                        if token_account_index is not None
                        else None
                    )
                    if (
                        pre_entry is not None
                        and pre_entry["mint"] == mint
                        and pre_entry["owner"] == owner
                        and pre_entry["decimals"] == decimals
                    ):
                        action = "close"
                if action is None:
                    continue
                if not isinstance(token_account, str):
                    raise RuntimeError("Solana Mainnet token-account lifecycle identity is invalid")
                token_account = self.validate_address(token_account)
                account_index = key_indexes.get(token_account)
                if account_index is None:
                    raise RuntimeError(
                        "Solana Mainnet lifecycle account is missing from transaction"
                    )
                if action == "open":
                    post_entry = post_balances.get(account_index)
                    if post_entry is not None and (
                        post_entry["mint"] != mint
                        or post_entry["owner"] != owner
                        or post_entry["decimals"] != decimals
                    ):
                        raise RuntimeError(
                            "Solana Mainnet initialized token account failed validation"
                        )
                events.append(
                    {
                        "tx_hash": tx_hash,
                        "event_index": event_index,
                        "token_account": token_account,
                        "owner": owner,
                        "mint": mint,
                        "program_id": TOKEN_PROGRAM_ID,
                        "action": action,
                        "block_number": slot,
                    }
                )
        return events

    async def get_token_transfers(
        self,
        address: str,
        contract: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, Any]]:
        owner = self.validate_address(address)
        mint = self.validate_address(contract)
        decimals = self._mint_decimals.get(mint)
        if decimals is None:
            decimals = await self.validate_token_mint(mint)
        accounts = await self.get_token_accounts_by_owner(owner, mint, decimals)
        transfers: list[dict[str, Any]] = []
        for account in accounts:
            transfers.extend(
                await self.get_token_account_transfers(
                    owner,
                    mint,
                    account["token_account"],
                    from_block,
                    to_block,
                )
            )
        return transfers

    async def get_token_account_transfers(
        self,
        address: str,
        contract: str,
        token_account_address: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, Any]]:
        await self._verify_cluster()
        owner = self.validate_address(address)
        mint = self.validate_address(contract)
        token_account = self.validate_address(token_account_address)
        decimals = self._mint_decimals.get(mint)
        if decimals is None:
            decimals = await self.validate_token_mint(mint)
        signatures = await self._signatures_in_slot_range(
            token_account,
            from_block,
            to_block,
        )
        found: list[dict[str, Any]] = []
        for signature in signatures:
            tx_hash = signature["signature"]
            slot = signature["slot"]
            parsed = await self._rpc(
                "getTransaction",
                [
                    tx_hash,
                    {
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": 0,
                    },
                ],
            )
            meta = self._verified_transaction(
                parsed,
                tx_hash=tx_hash,
                expected_slot=slot,
                from_slot=from_block,
                to_slot=to_block,
            )
            if meta is None:
                continue
            key_indexes = self._account_key_indexes(parsed)
            token_account_index = key_indexes.get(token_account)
            if token_account_index is None:
                raise RuntimeError("Solana Mainnet destination token account is missing")
            pre_balances, post_balances = self._token_balance_entries(
                meta,
                key_indexes,
            )
            pre_destination = pre_balances.get(token_account_index)
            post_destination = post_balances.get(token_account_index)
            expected_delta = 0
            transfers: list[dict[str, Any]] = []
            for event_index, instruction in self._transaction_instructions(parsed):
                if (
                    instruction.get("program") != "spl-token"
                    or instruction.get("programId") != TOKEN_PROGRAM_ID
                ):
                    continue
                parsed_instruction = instruction.get("parsed")
                info = (
                    parsed_instruction.get("info") if isinstance(parsed_instruction, dict) else None
                )
                if not isinstance(info, dict):
                    continue
                source = info.get("source")
                destination = info.get("destination")
                if source != token_account and destination != token_account:
                    continue
                if not isinstance(source, str) or not isinstance(destination, str):
                    raise RuntimeError("Solana Mainnet SPL transfer accounts are invalid")
                amount = self._token_instruction_amount(
                    instruction,
                    mint=mint,
                    decimals=decimals,
                )
                source_index = key_indexes.get(source)
                destination_index = key_indexes.get(destination)
                if source_index is None or destination_index is None:
                    raise RuntimeError("Solana Mainnet SPL transfer accounts are invalid")
                source_entry = pre_balances.get(source_index) or post_balances.get(source_index)
                destination_entry = pre_balances.get(destination_index) or post_balances.get(
                    destination_index
                )
                if (
                    source_entry is None
                    or destination_entry is None
                    or source_entry["mint"] != mint
                    or destination_entry["mint"] != mint
                    or source_entry["decimals"] != decimals
                    or destination_entry["decimals"] != decimals
                ):
                    raise RuntimeError("Solana Mainnet SPL transfer token identity is invalid")
                if destination == token_account:
                    expected_delta += amount
                    transfers.append(
                        {
                            "tx_hash": tx_hash,
                            "from": self.validate_address(source),
                            "to": owner,
                            "value": amount,
                            "block_number": slot,
                            "event_index": event_index,
                            "contract_address": mint,
                            "decimals": decimals,
                            "token_account_address": token_account,
                        }
                    )
                else:
                    expected_delta -= amount

            if not transfers:
                continue
            if pre_destination is None and post_destination is None:
                raise RuntimeError("Solana Mainnet destination token account is invalid")
            for entry in (pre_destination, post_destination):
                if entry is not None and (
                    entry["mint"] != mint
                    or entry["owner"] != owner
                    or entry["decimals"] != decimals
                ):
                    raise RuntimeError("Solana Mainnet destination token account is invalid")
            actual_delta = (post_destination["amount"] if post_destination else 0) - (
                pre_destination["amount"] if pre_destination is not None else 0
            )
            if actual_delta != expected_delta:
                raise RuntimeError("Solana Mainnet SPL transfer does not match balance changes")
            found.extend(transfers)
        return found

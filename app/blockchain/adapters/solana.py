"""Solana mainnet/devnet adapter (SOL + SPL tokens like USDT)."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import base58
import httpx
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction
from spl.token.instructions import (
    TransferCheckedParams,
    create_associated_token_account,
    get_associated_token_address,
    transfer_checked,
)

from app.blockchain.adapters.base import BroadcastResult, FeeEstimate, TxInfo
from app.core import financial_execution
from app.core.config import Settings
from app.core.rpc_policy import assert_testnet_rpc_endpoint

TOKEN_PROGRAM = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
DEVNET_GENESIS_HASH = "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"


class SolanaAdapter:
    network_key = "solana"
    chain_id = 101
    native_symbol = "SOL"

    def __init__(
        self,
        rpc_url: str,
        chain_id: int | None = None,
        native_symbol: str | None = None,
        *,
        expected_testnet: bool = True,
    ) -> None:
        if not expected_testnet:
            raise ValueError("Solana Mainnet RPC is disabled")
        assert_testnet_rpc_endpoint(self.network_key, rpc_url)
        self.rpc_url = rpc_url
        self.expected_testnet = True
        if chain_id is not None:
            self.chain_id = chain_id
        if native_symbol is not None:
            self.native_symbol = native_symbol

    def validate_address(self, address: str) -> str:
        try:
            return str(Pubkey.from_string(address.strip()))
        except Exception as exc:
            raise ValueError("Invalid Solana address") from exc

    async def _rpc(self, method: str, params: list[Any] | None = None) -> Any:
        assert_testnet_rpc_endpoint(self.network_key, self.rpc_url)
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(self.rpc_url, json=payload)
            response.raise_for_status()
            data = response.json()
        if "error" in data:
            raise RuntimeError(str(data["error"]))
        return data.get("result")

    async def _verify_cluster(self) -> None:
        genesis_hash = await self._rpc("getGenesisHash")
        if genesis_hash != DEVNET_GENESIS_HASH:
            raise RuntimeError("Solana RPC cluster does not match Devnet")

    async def get_balance(self, address: str) -> Decimal:
        await self._verify_cluster()
        owner = self.validate_address(address)
        result = await self._rpc("getBalance", [owner])
        lamports = int(result["value"])
        return Decimal(lamports) / Decimal(10**9)

    async def get_token_balance(self, address: str, contract: str, decimals: int) -> Decimal:
        await self._verify_cluster()
        owner = self.validate_address(address)
        mint = self.validate_address(contract)
        result = await self._rpc(
            "getTokenAccountsByOwner",
            [owner, {"mint": mint}, {"encoding": "jsonParsed"}],
        )
        total = 0
        for item in result.get("value") or []:
            amount = item["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"]
            total += int(amount)
        return Decimal(total) / Decimal(10**decimals)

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
        owner = Pubkey.from_string(self.validate_address(from_address))
        destination = Pubkey.from_string(self.validate_address(to_address))
        blockhash = await self._latest_blockhash()
        instructions = await self._transfer_instructions(
            owner=owner,
            destination=destination,
            value=value,
            token_contract=token_contract,
            token_decimals=token_decimals,
        )
        message = Message.new_with_blockhash(instructions, owner, blockhash)
        fee_lamports = await self._estimate_message_fee(message)
        return FeeEstimate(
            gas_limit=1,
            max_fee_per_gas_wei=0,
            max_priority_fee_per_gas_wei=0,
            estimated_fee_native=Decimal(fee_lamports) / Decimal(10**9),
            native_symbol=self.native_symbol,
        )

    async def _latest_blockhash(self) -> Hash:
        result = await self._rpc(
            "getLatestBlockhash",
            [{"commitment": "confirmed"}],
        )
        value = result.get("value") if isinstance(result, dict) else None
        blockhash = value.get("blockhash") if isinstance(value, dict) else None
        if not isinstance(blockhash, str) or not blockhash:
            raise RuntimeError("Solana latest blockhash response is invalid")
        try:
            return Hash.from_string(blockhash)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Solana latest blockhash response is invalid") from exc

    async def _transfer_instructions(
        self,
        *,
        owner: Pubkey,
        destination: Pubkey,
        value: Decimal,
        token_contract: str | None,
        token_decimals: int,
    ) -> list[Any]:
        if not value.is_finite() or value <= 0:
            raise ValueError("Solana transfer amount must be positive and finite")
        if token_contract is not None:
            if type(token_decimals) is not int or not 0 <= token_decimals <= 255:
                raise ValueError("SPL token decimals must be between 0 and 255")
            mint = Pubkey.from_string(self.validate_address(token_contract))
            amount_decimal = value * (10**token_decimals)
            if (
                amount_decimal != amount_decimal.to_integral_value()
                or amount_decimal > (2**64 - 1)
            ):
                raise ValueError("SPL token amount exceeds its supported precision")
            amount = int(amount_decimal)
            if amount <= 0:
                raise ValueError("SPL token amount must be positive")
            source_ata = get_associated_token_address(owner, mint)
            destination_ata = get_associated_token_address(destination, mint)
            account_info = await self._rpc(
                "getAccountInfo",
                [str(destination_ata), {"encoding": "jsonParsed"}],
            )
            if not isinstance(account_info, dict) or "value" not in account_info:
                raise RuntimeError("Solana destination token account response is invalid")
            instructions = []
            if account_info["value"] is None:
                instructions.append(
                    create_associated_token_account(
                        payer=owner,
                        owner=destination,
                        mint=mint,
                    )
                )
            else:
                value_info = account_info["value"]
                data = value_info.get("data") if isinstance(value_info, dict) else None
                parsed = data.get("parsed") if isinstance(data, dict) else None
                info = parsed.get("info") if isinstance(parsed, dict) else None
                if (
                    not isinstance(value_info, dict)
                    or value_info.get("owner") != str(TOKEN_PROGRAM)
                    or not isinstance(data, dict)
                    or data.get("program") != "spl-token"
                    or not isinstance(parsed, dict)
                    or parsed.get("type") != "account"
                    or not isinstance(info, dict)
                    or info.get("owner") != str(destination)
                    or info.get("mint") != str(mint)
                    or info.get("state") != "initialized"
                ):
                    raise RuntimeError(
                        "Solana destination token account failed ownership validation"
                    )
            instructions.append(
                transfer_checked(
                    TransferCheckedParams(
                        program_id=TOKEN_PROGRAM,
                        source=source_ata,
                        mint=mint,
                        dest=destination_ata,
                        owner=owner,
                        amount=amount,
                        decimals=token_decimals,
                    )
                )
            )
            return instructions

        lamports_decimal = value * Decimal(10**9)
        if (
            lamports_decimal != lamports_decimal.to_integral_value()
            or lamports_decimal > (2**64 - 1)
        ):
            raise ValueError("SOL amount exceeds its supported precision")
        lamports = int(lamports_decimal)
        if lamports <= 0:
            raise ValueError("SOL amount must be positive")
        return [
            transfer(
                TransferParams(
                    from_pubkey=owner,
                    to_pubkey=destination,
                    lamports=lamports,
                )
            )
        ]

    async def _estimate_message_fee(self, message: Message) -> int:
        encoded_message = base64.b64encode(bytes(message)).decode("ascii")
        result = await self._rpc(
            "getFeeForMessage",
            [encoded_message, {"commitment": "confirmed"}],
        )
        fee = result.get("value") if isinstance(result, dict) else None
        if type(fee) is not int or fee < 0:
            raise RuntimeError("Solana fee response is unavailable or invalid")
        return fee

    def _keypair(self, private_key: str) -> Keypair:
        raw = private_key.strip()
        if raw.startswith("["):
            import json

            secret = bytes(json.loads(raw))
        else:
            secret = base58.b58decode(raw)
        if len(secret) == 64:
            return Keypair.from_bytes(secret)
        if len(secret) == 32:
            return Keypair.from_seed(secret)
        raise RuntimeError("Invalid Solana private key")

    async def send_transaction(
        self,
        *,
        private_key: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 9,
        maximum_fee_native: Decimal | None = None,
        on_signed: Callable[[str, int | None], Awaitable[None]] | None = None,
        execution_settings: Settings | None = None,
    ) -> BroadcastResult:
        if execution_settings is None:
            financial_execution.assert_financial_execution_allowed("Solana broadcast")
        financial_execution.assert_testnet_execution_allowed(
            execution_settings,
            network_key=self.network_key,
            network_is_testnet=self.expected_testnet,
            chain_id=self.chain_id,
        )
        if (
            execution_settings.rpc_for(self.network_key).rstrip("/")
            != self.rpc_url.rstrip("/")
        ):
            raise financial_execution.FinancialExecutionDisabledError(
                "Solana RPC does not match the explicitly configured testnet"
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
        if (
            maximum_fee_native is not None
            and estimated_fee > maximum_fee_native
        ):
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

    async def get_transaction(self, tx_hash: str) -> TxInfo | None:
        await self._verify_cluster()
        result = await self._rpc(
            "getTransaction",
            [
                tx_hash,
                {
                    "encoding": "json",
                    "maxSupportedTransactionVersion": 0,
                    "commitment": "finalized",
                },
            ],
        )
        if result is None:
            return TxInfo(
                tx_hash=tx_hash,
                status="pending",
                block_number=None,
                confirmations=0,
                from_address=None,
                to_address=None,
                value_wei=0,
            )
        if not isinstance(result, dict):
            raise RuntimeError("Solana transaction response is invalid")
        meta = result.get("meta")
        if not isinstance(meta, dict) or "err" not in meta:
            raise RuntimeError("Solana transaction metadata is incomplete")
        fee = meta.get("fee")
        if fee is not None and (type(fee) is not int or fee < 0):
            raise RuntimeError("Solana transaction fee is invalid")
        network_fee = Decimal(fee) / Decimal(10**9) if fee is not None else None
        err = meta["err"]
        slot = result.get("slot")
        if type(slot) is not int or slot < 0:
            raise RuntimeError("Solana transaction slot is invalid")
        return TxInfo(
            tx_hash=tx_hash,
            status="failed" if err else "success",
            block_number=slot,
            confirmations=1,
            from_address=None,
            to_address=None,
            value_wei=0,
            network_fee=network_fee,
            finalized=True,
        )

    async def get_transaction_status(self, tx_hash: str) -> str:
        info = await self.get_transaction(tx_hash)
        return info.status if info else "pending"

    async def get_latest_block(self) -> int:
        await self._verify_cluster()
        return int(await self._rpc("getSlot", []))

    async def get_block_hash(self, block_number: int) -> str:
        if type(block_number) is not int or block_number < 0:
            raise ValueError("Invalid Solana slot")
        await self._verify_cluster()
        result = await self._rpc(
            "getBlock",
            [
                block_number,
                {
                    "commitment": "confirmed",
                    "transactionDetails": "none",
                    "rewards": False,
                },
            ],
        )
        if not isinstance(result, dict):
            raise RuntimeError("Solana block response is invalid")
        return self.normalize_block_hash(result.get("blockhash"))

    @staticmethod
    def normalize_block_hash(value: object) -> str:
        if not isinstance(value, str) or not value:
            raise RuntimeError("Solana block hash is invalid")
        try:
            decoded = base58.b58decode(value)
        except ValueError as exc:
            raise RuntimeError("Solana block hash is invalid") from exc
        if len(decoded) != 32:
            raise RuntimeError("Solana block hash is invalid")
        return decoded.hex()

    async def _signatures_in_slot_range(
        self,
        address: str,
        from_slot: int,
        to_slot: int,
    ) -> list[dict[str, Any]]:
        if from_slot > to_slot:
            return []
        found: list[dict[str, Any]] = []
        before: str | None = None
        while True:
            config: dict[str, Any] = {"limit": 1000}
            if before is not None:
                config["before"] = before
            page = await self._rpc("getSignaturesForAddress", [address, config])
            if not isinstance(page, list):
                raise RuntimeError("Solana signature response is invalid")
            if not page:
                break

            reached_start = False
            for item in page:
                if not isinstance(item, dict):
                    raise RuntimeError("Solana signature entry is invalid")
                signature = item.get("signature")
                slot = item.get("slot")
                if not isinstance(signature, str) or not signature or type(slot) is not int:
                    raise RuntimeError("Solana signature identity is invalid")
                if slot < from_slot:
                    reached_start = True
                    break
                if slot <= to_slot and not item.get("err"):
                    found.append(item)

            if reached_start or len(page) < 1000:
                break
            next_before = page[-1].get("signature")
            if (
                not isinstance(next_before, str)
                or not next_before
                or next_before == before
            ):
                raise RuntimeError("Solana signature pagination did not advance")
            before = next_before
        return found

    @staticmethod
    def _transaction_instructions(
        parsed: dict[str, Any],
    ) -> list[tuple[int, dict[str, Any]]]:
        transaction = parsed.get("transaction")
        message = transaction.get("message") if isinstance(transaction, dict) else None
        meta = parsed.get("meta")
        if not isinstance(message, dict) or not isinstance(meta, dict):
            raise RuntimeError("Solana transaction instruction metadata is incomplete")
        instructions = message.get("instructions")
        inner_groups = meta.get("innerInstructions") or []
        if not isinstance(instructions, list) or not isinstance(inner_groups, list):
            raise RuntimeError("Solana transaction instruction metadata is invalid")

        inner_by_index: dict[int, list[dict[str, Any]]] = {}
        for group in inner_groups:
            if not isinstance(group, dict):
                raise RuntimeError("Solana inner instruction group is invalid")
            outer_index = group.get("index")
            inner = group.get("instructions")
            if (
                type(outer_index) is not int
                or not 0 <= outer_index < len(instructions)
                or not isinstance(inner, list)
                or outer_index in inner_by_index
                or any(not isinstance(item, dict) for item in inner)
            ):
                raise RuntimeError("Solana inner instruction group is invalid")
            inner_by_index[outer_index] = inner

        flattened: list[tuple[int, dict[str, Any]]] = []
        for outer_index, instruction in enumerate(instructions):
            if not isinstance(instruction, dict):
                raise RuntimeError("Solana transaction instruction is invalid")
            flattened.append((len(flattened), instruction))
            for inner_instruction in inner_by_index.get(outer_index, []):
                flattened.append((len(flattened), inner_instruction))
        return flattened

    @staticmethod
    def _parsed_transfer_amount(value: object) -> int | None:
        if type(value) is int and value > 0:
            return value
        if isinstance(value, str) and value.isdecimal():
            amount = int(value)
            return amount if amount > 0 else None
        return None

    async def get_native_incoming(self, address: str, from_block: int, to_block: int) -> list[dict]:
        await self._verify_cluster()
        owner = self.validate_address(address)
        sigs = await self._signatures_in_slot_range(owner, from_block, to_block)
        found: list[dict] = []
        for item in sigs or []:
            if item.get("err"):
                continue
            txid = item["signature"]
            parsed = await self._rpc(
                "getTransaction",
                [
                    txid,
                    {
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": 0,
                        "commitment": "finalized",
                    },
                ],
            )
            if not parsed:
                continue
            meta = parsed.get("meta")
            if not isinstance(meta, dict):
                raise RuntimeError("Solana transaction metadata is incomplete")
            if meta.get("err"):
                continue
            for event_index, instruction in self._transaction_instructions(parsed):
                parsed_instruction = instruction.get("parsed")
                if (
                    instruction.get("program") != "system"
                    or not isinstance(parsed_instruction, dict)
                    or parsed_instruction.get("type")
                    not in {"transfer", "transferWithSeed"}
                ):
                    continue
                info = parsed_instruction.get("info")
                if not isinstance(info, dict) or info.get("destination") != owner:
                    continue
                amount = self._parsed_transfer_amount(info.get("lamports"))
                if amount is None:
                    raise RuntimeError("Solana native transfer amount is invalid")
                found.append(
                    {
                        "tx_hash": txid,
                        "from": info.get("source"),
                        "to": owner,
                        "value_wei": amount,
                        "block_number": parsed.get("slot") or 0,
                        "event_index": event_index,
                    }
                )
        return found

    async def get_token_transfers(
        self, address: str, contract: str, from_block: int, to_block: int
    ) -> list[dict]:
        await self._verify_cluster()
        owner = self.validate_address(address)
        mint = self.validate_address(contract)
        ata = str(get_associated_token_address(Pubkey.from_string(owner), Pubkey.from_string(mint)))
        info = await self._rpc("getAccountInfo", [ata, {"encoding": "base64"}])
        if not info or not info.get("value"):
            return []
        sigs = await self._signatures_in_slot_range(ata, from_block, to_block)
        found: list[dict] = []
        for item in sigs or []:
            if item.get("err"):
                continue
            txid = item["signature"]
            parsed = await self._rpc(
                "getTransaction",
                [
                    txid,
                    {
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": 0,
                        "commitment": "finalized",
                    },
                ],
            )
            if not parsed or (parsed.get("meta") or {}).get("err"):
                continue
            meta = parsed["meta"]
            pre_map = {
                (x.get("mint"), x.get("owner")): int(x["uiTokenAmount"]["amount"])
                for x in (meta.get("preTokenBalances") or [])
                if x.get("mint") == mint
            }
            post_map = {
                (x.get("mint"), x.get("owner")): int(x["uiTokenAmount"]["amount"])
                for x in (meta.get("postTokenBalances") or [])
                if x.get("mint") == mint
            }
            delta = post_map.get((mint, owner), 0) - pre_map.get((mint, owner), 0)
            if delta <= 0:
                continue
            found.append(
                {
                    "tx_hash": txid,
                    "from": None,
                    "to": owner,
                    "value": delta,
                    "block_number": parsed.get("slot") or 0,
                }
            )
        return found

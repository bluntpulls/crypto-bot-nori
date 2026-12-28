from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

import httpx
from web3 import Web3

from app.blockchain.adapters.base import TxInfo
from app.blockchain.adapters.evm_token_metadata import decode_erc20_symbol
from app.blockchain.adapters.mainnet_readonly_rpc import (
    MainnetReadOnlyRpcPool,
    MainnetRpcError,
    MainnetRpcHealth,
)
from app.core.config import Settings
from app.core.mainnet_networks import EVM_MAINNET_CHAIN_IDS
from app.services.mainnet_asset_registry import (
    MainnetAssetRoute,
    assets_for_network,
)

_HASH32 = re.compile(r"0x[0-9a-fA-F]{64}\Z")
_HEX_DATA = re.compile(r"(?:[0-9a-fA-F]{2})*\Z")
_HEX_QUANTITY = re.compile(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)\Z")
_WEI_PER_ETH = 10**18
_TRANSFER_TOPIC = Web3.keccak(text="Transfer(address,address,uint256)").hex()
_MAX_DEPOSIT_SCAN_BLOCKS = 100


class EthereumMainnetDataError(ValueError):
    """An Ethereum Mainnet RPC response or asset identity failed validation."""


@dataclass(frozen=True)
class EthereumFeeEstimate:
    fee_model: Literal["eip1559", "legacy"]
    gas_limit: int
    max_fee_per_gas_wei: int
    max_priority_fee_per_gas_wei: int
    maximum_fee_wei: int

    @property
    def maximum_fee_eth(self) -> Decimal:
        return Decimal(self.maximum_fee_wei) / Decimal(_WEI_PER_ETH)


class EthereumMainnetProvider:
    """Read-only EVM Mainnet RPC operations with strict response validation."""

    network_key = "ethereum_mainnet"
    chain_id = 1
    native_symbol = "ETH"
    network_family = "evm"

    def __init__(
        self,
        rpc: MainnetReadOnlyRpcPool,
        *,
        assets: tuple[MainnetAssetRoute, ...] | None = None,
    ) -> None:
        if rpc.network_key not in {"ethereum", "bsc", "polygon"}:
            raise ValueError("EVM Mainnet provider requires a supported EVM RPC")
        self.rpc = rpc
        self.rpc_network_key = rpc.network_key
        self.chain_id = EVM_MAINNET_CHAIN_IDS[rpc.network_key]
        self.native_symbol = {
            "ethereum": "ETH",
            "bsc": "BNB",
            "polygon": "POL",
        }[rpc.network_key]
        self.network_key = f"{rpc.network_key}_mainnet"
        configured_assets = (
            assets_for_network(rpc.network_key) if assets is None else assets
        )
        self.assets = {
            asset.symbol: asset
            for asset in configured_assets
            if asset.network_key == rpc.network_key
        }

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        network_key: str = "ethereum",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> EthereumMainnetProvider:
        if network_key not in EVM_MAINNET_CHAIN_IDS:
            raise ValueError("Unsupported EVM Mainnet provider network")
        return cls(
            MainnetReadOnlyRpcPool.from_settings(
                network_key,
                settings,
                transport=transport,
            ),
            assets=assets_for_network(network_key, settings),
        )

    async def verify_chain_identity(self) -> None:
        result = await self.rpc.call("eth_chainId")
        if self._quantity(result, "chain ID") != self.chain_id:
            raise MainnetRpcError(self.rpc_network_key, "network_mismatch")

    async def verify_network_identity(self) -> None:
        await self.verify_chain_identity()

    @staticmethod
    def validate_address(address: str) -> str:
        return EthereumMainnetProvider._address(address)

    async def health_check(self) -> MainnetRpcHealth:
        return await self.rpc.health_check()

    async def get_native_balance_wei(self, address: str) -> int:
        account = self._address(address)
        result = await self.rpc.call("eth_getBalance", [account, "latest"])
        return self._quantity(result, "native balance")

    async def get_native_balance(self, address: str) -> Decimal:
        return Decimal(await self.get_native_balance_wei(address)) / Decimal(
            _WEI_PER_ETH
        )

    async def get_transaction_count(
        self,
        address: str,
        *,
        block_tag: Literal["latest", "pending"] = "pending",
    ) -> int:
        if block_tag not in {"latest", "pending"}:
            raise ValueError("Unsupported Ethereum nonce block selector")
        result = await self.rpc.call(
            "eth_getTransactionCount",
            [self._address(address), block_tag],
        )
        return self._quantity(result, "transaction count")

    async def get_asset_balance(
        self,
        address: str,
        asset: MainnetAssetRoute,
    ) -> int:
        registered_asset = self._registered_asset(asset)
        if registered_asset.kind == "native":
            return await self.get_native_balance_wei(address)
        if registered_asset.kind != "token" or not registered_asset.contract_or_mint:
            raise EthereumMainnetDataError(
                "Ethereum token is unsupported or not explicitly configured"
            )
        return await self._get_erc20_balance(
            address,
            registered_asset.contract_or_mint,
            expected_decimals=registered_asset.decimals,
            expected_symbol=registered_asset.symbol,
        )

    async def _get_erc20_balance(
        self,
        address: str,
        contract_address: str,
        *,
        expected_decimals: int,
        expected_symbol: str,
    ) -> int:
        owner = self._address(address)
        contract = self._address(contract_address)
        if (
            type(expected_decimals) is not int
            or not 0 <= expected_decimals <= 18
        ):
            raise EthereumMainnetDataError("Unsupported EVM token decimals")
        await self._validate_token_contract(
            contract,
            expected_decimals,
            expected_symbol,
        )
        call_data = "0x70a08231" + owner[2:].lower().rjust(64, "0")
        result = await self.rpc.call(
            "eth_call",
            [{"to": contract, "data": call_data}, "latest"],
        )
        return self._abi_uint256(result, "token balance")

    async def get_transaction(
        self,
        transaction_hash: str,
    ) -> Mapping[str, object] | None:
        tx_hash = self._hash32(transaction_hash)
        result = await self.rpc.call("eth_getTransactionByHash", [tx_hash])
        if result is None:
            return None
        transaction = self._mapping(result, "transaction")
        returned_hash = transaction.get("hash")
        if not isinstance(returned_hash, str) or returned_hash.lower() != tx_hash.lower():
            raise EthereumMainnetDataError("Transaction hash does not match the query")
        chain_id = transaction.get("chainId")
        if (
            chain_id is not None
            and self._quantity(chain_id, "transaction chain ID") != self.chain_id
        ):
            raise EthereumMainnetDataError("Transaction is on a different EVM network")
        block_number = transaction.get("blockNumber")
        if block_number is not None:
            self._quantity(block_number, "transaction block number")
        return transaction

    async def get_transaction_info(self, transaction_hash: str) -> TxInfo | None:
        tx_hash = self._hash32(transaction_hash)
        transaction = await self.get_transaction(tx_hash)
        if transaction is None:
            return None
        sender = transaction.get("from")
        recipient = transaction.get("to")
        value = self._quantity(transaction.get("value"), "transaction value")
        if not isinstance(sender, str):
            raise EthereumMainnetDataError("Transaction has no valid sender")
        sender = self._address(sender)
        if recipient is not None:
            if not isinstance(recipient, str):
                raise EthereumMainnetDataError("Transaction has an invalid recipient")
            recipient = self._address(recipient)

        receipt = await self.get_receipt(tx_hash)
        if receipt is None:
            return TxInfo(
                tx_hash=tx_hash,
                status="pending",
                block_number=None,
                confirmations=0,
                from_address=sender,
                to_address=recipient,
                value_wei=value,
            )
        block_number = self._quantity(receipt.get("blockNumber"), "receipt block number")
        receipt_block_hash = self._hash32(receipt.get("blockHash"))
        tx_block_number = transaction.get("blockNumber")
        if tx_block_number is not None and self._quantity(
            tx_block_number,
            "transaction block number",
        ) != block_number:
            raise EthereumMainnetDataError(
                "Transaction and receipt block numbers do not match"
            )
        canonical_block = await self.get_block_by_number(block_number)
        if canonical_block is None or self._hash32(
            canonical_block.get("hash")
        ).lower() != receipt_block_hash.lower():
            return TxInfo(
                tx_hash=tx_hash,
                status="pending",
                block_number=None,
                confirmations=0,
                from_address=sender,
                to_address=recipient,
                value_wei=value,
            )
        latest_block = await self.get_latest_block()
        confirmations = max(0, latest_block - block_number + 1)
        status_value = self._quantity(receipt.get("status"), "receipt status")
        gas_used_value = receipt.get("gasUsed")
        effective_gas_price_value = receipt.get("effectiveGasPrice")
        network_fee = None
        if gas_used_value is not None and effective_gas_price_value is not None:
            network_fee = Decimal(
                self._quantity(gas_used_value, "receipt gas used")
                * self._quantity(
                    effective_gas_price_value,
                    "receipt effective gas price",
                )
            ) / Decimal(_WEI_PER_ETH)
        return TxInfo(
            tx_hash=tx_hash,
            status="success" if status_value == 1 else "failed",
            block_number=block_number,
            confirmations=confirmations,
            from_address=sender,
            to_address=recipient,
            value_wei=value,
            network_fee=network_fee,
            block_hash=receipt_block_hash[2:].lower(),
        )

    async def get_receipt(
        self,
        transaction_hash: str,
    ) -> Mapping[str, object] | None:
        tx_hash = self._hash32(transaction_hash)
        result = await self.rpc.call("eth_getTransactionReceipt", [tx_hash])
        if result is None:
            return None
        receipt = self._mapping(result, "transaction receipt")
        returned_hash = receipt.get("transactionHash")
        if not isinstance(returned_hash, str) or returned_hash.lower() != tx_hash.lower():
            raise EthereumMainnetDataError("Receipt hash does not match the query")
        status = self._quantity(receipt.get("status"), "receipt status")
        if status not in {0, 1}:
            raise EthereumMainnetDataError("Receipt has an invalid execution status")
        self._quantity(receipt.get("blockNumber"), "receipt block number")
        self._hash32(receipt.get("blockHash"))
        return receipt

    async def get_block_by_number(
        self,
        block_number: int | Literal["latest", "pending", "safe", "finalized"],
        *,
        full_transactions: bool = False,
    ) -> Mapping[str, object] | None:
        if type(block_number) is int:
            if block_number < 0:
                raise ValueError("Block number must be non-negative")
            tag = hex(block_number)
        elif block_number in {"latest", "pending", "safe", "finalized"}:
            tag = block_number
        else:
            raise ValueError("Unsupported Ethereum block selector")
        result = await self.rpc.call(
            "eth_getBlockByNumber",
            [tag, full_transactions],
        )
        if result is None:
            return None
        block = self._mapping(result, "block")
        self._validate_block(block)
        return block

    async def get_block_by_hash(
        self,
        block_hash: str,
        *,
        full_transactions: bool = False,
    ) -> Mapping[str, object] | None:
        result = await self.rpc.call(
            "eth_getBlockByHash",
            [self._hash32(block_hash), full_transactions],
        )
        if result is None:
            return None
        block = self._mapping(result, "block")
        self._validate_block(block, expected_hash=block_hash)
        return block

    async def get_latest_block(self) -> int:
        return self._quantity(
            await self.rpc.call("eth_blockNumber"),
            "latest block number",
        )

    async def get_block_hash(self, block_number: int) -> str:
        if type(block_number) is not int or block_number < 0:
            raise ValueError("Block number must be non-negative")
        block = await self.get_block_by_number(block_number)
        if block is None:
            raise EthereumMainnetDataError("RPC did not return the requested block")
        return self._hash32(block.get("hash"))[2:].lower()

    async def get_native_incoming(
        self,
        address: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, object]]:
        recipient = self._address(address)
        self._validate_scan_range(from_block, to_block)
        found: list[dict[str, object]] = []
        for block_number in range(from_block, to_block + 1):
            block = await self.get_block_by_number(
                block_number,
                full_transactions=True,
            )
            if block is None:
                raise EthereumMainnetDataError(
                    "RPC did not return a block requested for deposit scanning"
                )
            block_hash = self._hash32(block.get("hash"))[2:].lower()
            transactions = block.get("transactions")
            if not isinstance(transactions, list):
                raise EthereumMainnetDataError(
                    "RPC returned an invalid block transaction list"
                )
            for value in transactions:
                transaction = self._mapping(value, "block transaction")
                transaction_to = transaction.get("to")
                if not isinstance(transaction_to, str):
                    continue
                if self._address(transaction_to).lower() != recipient.lower():
                    continue
                transaction_block = self._quantity(
                    transaction.get("blockNumber"),
                    "transaction block number",
                )
                transaction_block_hash = self._hash32(
                    transaction.get("blockHash")
                )[2:].lower()
                if (
                    transaction_block != block_number
                    or transaction_block_hash != block_hash
                ):
                    raise EthereumMainnetDataError(
                        "Transaction block identity does not match its containing block"
                    )
                sender_value = transaction.get("from")
                if not isinstance(sender_value, str):
                    raise EthereumMainnetDataError(
                        "RPC returned a transaction without a valid sender"
                    )
                sender = self._address(sender_value)
                tx_hash = self._hash32(transaction.get("hash"))
                amount = self._quantity(transaction.get("value"), "native transfer value")
                if amount <= 0:
                    continue
                found.append(
                    {
                        "tx_hash": tx_hash,
                        "from": sender,
                        "to": recipient,
                        "value_wei": amount,
                        "block_number": block_number,
                        "block_hash": block_hash,
                        "event_index": -1,
                    }
                )
        return found

    async def get_token_transfers(
        self,
        address: str,
        contract: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, object]]:
        recipient = self._address(address)
        token_contract = self._address(contract)
        self._validate_scan_range(from_block, to_block)
        asset = next(
            (
                registered
                for registered in self.assets.values()
                if registered.kind == "token"
                and registered.contract_or_mint is not None
                and registered.contract_or_mint.lower() == token_contract.lower()
            ),
            None,
        )
        if asset is None:
            raise EthereumMainnetDataError(
                "Ethereum token contract is not explicitly configured"
            )
        await self._validate_token_contract(
            token_contract,
            asset.decimals,
            asset.symbol,
        )
        recipient_topic = "0x" + recipient[2:].lower().rjust(64, "0")
        result = await self.rpc.call(
            "eth_getLogs",
            [
                {
                    "fromBlock": hex(from_block),
                    "toBlock": hex(to_block),
                    "address": token_contract,
                    "topics": [_TRANSFER_TOPIC, None, recipient_topic],
                }
            ],
        )
        if not isinstance(result, list):
            raise EthereumMainnetDataError("RPC returned an invalid transfer-log list")
        transfers: list[dict[str, object]] = []
        for value in result:
            log = self._mapping(value, "token transfer log")
            topics = log.get("topics")
            if (
                not isinstance(topics, list)
                or len(topics) != 3
                or topics[0] != _TRANSFER_TOPIC
                or topics[2] != recipient_topic
            ):
                raise EthereumMainnetDataError(
                    "RPC returned a log that does not match the requested Transfer event"
                )
            log_address = log.get("address")
            if (
                not isinstance(log_address, str)
                or self._address(log_address).lower() != token_contract.lower()
            ):
                raise EthereumMainnetDataError(
                    "RPC returned a transfer from a different token contract"
                )
            sender_topic = topics[1]
            if (
                not isinstance(sender_topic, str)
                or len(sender_topic) != 66
                or not sender_topic.startswith("0x")
                or not _HEX_DATA.fullmatch(sender_topic[2:26])
                or sender_topic[2:26] != "0" * 24
            ):
                raise EthereumMainnetDataError(
                    "RPC returned an invalid Transfer sender topic"
                )
            sender = self._address("0x" + sender_topic[-40:])
            amount = self._abi_uint256(log.get("data"), "token transfer amount")
            if amount <= 0:
                continue
            block_number = self._quantity(
                log.get("blockNumber"),
                "transfer block number",
            )
            if not from_block <= block_number <= to_block:
                raise EthereumMainnetDataError(
                    "RPC returned a transfer outside the requested block range"
                )
            if log.get("removed") is True:
                continue
            transfers.append(
                {
                    "tx_hash": self._hash32(log.get("transactionHash")),
                    "from": sender,
                    "to": recipient,
                    "value": amount,
                    "block_number": block_number,
                    "block_hash": self._hash32(log.get("blockHash"))[2:].lower(),
                    "event_index": self._quantity(log.get("logIndex"), "log index"),
                    "contract_address": token_contract,
                }
            )
        return transfers

    async def verify_token_transfer_event(
        self,
        *,
        transaction_hash: str,
        event_index: int,
        recipient: str,
        contract: str,
        amount_base_units: int,
        expected_block_hash: str | None = None,
    ) -> bool:
        if type(event_index) is not int or event_index < 0:
            raise ValueError("Token transfer event index must be non-negative")
        if type(amount_base_units) is not int or amount_base_units <= 0:
            raise ValueError("Token transfer amount must be positive base units")
        normalized_recipient = self._address(recipient)
        normalized_contract = self._address(contract)
        route = next(
            (
                asset
                for asset in self.assets.values()
                if asset.kind == "token"
                and asset.contract_or_mint is not None
                and asset.contract_or_mint.lower() == normalized_contract.lower()
            ),
            None,
        )
        if route is None:
            raise EthereumMainnetDataError(
                "Ethereum token contract is not explicitly configured"
            )
        await self._validate_token_contract(
            normalized_contract,
            route.decimals,
            route.symbol,
        )
        receipt = await self.get_receipt(transaction_hash)
        if receipt is None or self._quantity(
            receipt.get("status"),
            "receipt status",
        ) != 1:
            return False
        receipt_block_hash = self._hash32(receipt.get("blockHash"))[2:].lower()
        receipt_block_number = self._quantity(
            receipt.get("blockNumber"),
            "receipt block number",
        )
        canonical_block = await self.get_block_by_number(receipt_block_number)
        if (
            canonical_block is None
            or self._hash32(canonical_block.get("hash"))[2:].lower()
            != receipt_block_hash
        ):
            return False
        if (
            expected_block_hash is not None
            and expected_block_hash.removeprefix("0x").lower()
            != receipt_block_hash
        ):
            return False
        logs = receipt.get("logs")
        if not isinstance(logs, list):
            raise EthereumMainnetDataError("Receipt has an invalid log list")
        target_logs: list[Mapping[str, object]] = []
        for value in logs:
            log = self._mapping(value, "receipt log")
            if self._quantity(log.get("logIndex"), "receipt log index") == event_index:
                target_logs.append(log)
        if len(target_logs) != 1:
            return False
        log = target_logs[0]
        topics = log.get("topics")
        log_address = log.get("address")
        log_transaction_hash = log.get("transactionHash")
        log_block_hash = log.get("blockHash")
        receipt_transaction_hash = receipt.get("transactionHash")
        if (
            not isinstance(topics, list)
            or len(topics) != 3
            or not isinstance(topics[1], str)
            or len(topics[1]) != 66
            or not topics[1].startswith("0x")
            or topics[1][2:26] != "0" * 24
            or not _HEX_DATA.fullmatch(topics[1][2:])
            or not Web3.is_address("0x" + topics[1][-40:])
            or topics[0] != _TRANSFER_TOPIC
            or not isinstance(topics[2], str)
            or topics[2].lower()
            != "0x" + normalized_recipient[2:].lower().rjust(64, "0")
            or not isinstance(log_address, str)
            or self._address(log_address).lower() != normalized_contract.lower()
            or not isinstance(log_transaction_hash, str)
            or not isinstance(receipt_transaction_hash, str)
            or log_transaction_hash.lower() != receipt_transaction_hash.lower()
            or not isinstance(log_block_hash, str)
            or log_block_hash.removeprefix("0x").lower() != receipt_block_hash
            or self._quantity(log.get("blockNumber"), "receipt log block number")
            != receipt_block_number
            or self._abi_uint256(log.get("data"), "token transfer amount")
            != amount_base_units
        ):
            return False
        return True

    async def verify_native_transfer_event(
        self,
        *,
        transaction_hash: str,
        recipient: str,
        amount_wei: int,
        expected_block_hash: str | None = None,
    ) -> bool:
        if type(amount_wei) is not int or amount_wei <= 0:
            raise ValueError("Native transfer amount must be positive wei")
        normalized_recipient = self._address(recipient)
        transaction = await self.get_transaction(transaction_hash)
        if transaction is None:
            return False
        transaction_recipient = transaction.get("to")
        if (
            not isinstance(transaction_recipient, str)
            or self._address(transaction_recipient).lower()
            != normalized_recipient.lower()
            or self._quantity(transaction.get("value"), "native transfer value")
            != amount_wei
        ):
            return False
        receipt = await self.get_receipt(transaction_hash)
        if receipt is None or self._quantity(
            receipt.get("status"),
            "receipt status",
        ) != 1:
            return False
        receipt_block_hash = self._hash32(receipt.get("blockHash"))[2:].lower()
        if (
            expected_block_hash is not None
            and expected_block_hash.removeprefix("0x").lower()
            != receipt_block_hash
        ):
            return False
        receipt_block_number = self._quantity(
            receipt.get("blockNumber"),
            "receipt block number",
        )
        transaction_block_number = transaction.get("blockNumber")
        if (
            transaction_block_number is not None
            and self._quantity(
                transaction_block_number,
                "transaction block number",
            )
            != receipt_block_number
        ):
            return False
        canonical_block = await self.get_block_by_number(receipt_block_number)
        return (
            canonical_block is not None
            and self._hash32(canonical_block.get("hash"))[2:].lower()
            == receipt_block_hash
        )

    async def estimate_gas(
        self,
        *,
        from_address: str,
        to_address: str,
        value_wei: int,
        data: str = "0x",
    ) -> int:
        if type(value_wei) is not int or value_wei < 0:
            raise ValueError("Transaction value must be non-negative wei")
        if not isinstance(data, str) or not data.startswith("0x"):
            raise ValueError("Transaction data must be hexadecimal")
        encoded_data = data[2:]
        if len(encoded_data) % 2 or not _HEX_DATA.fullmatch(encoded_data):
            raise ValueError("Transaction data must be hexadecimal")
        result = await self.rpc.call(
            "eth_estimateGas",
            [
                {
                    "from": self._address(from_address),
                    "to": self._address(to_address),
                    "value": hex(value_wei),
                    "data": data,
                },
                "latest",
            ],
        )
        gas_limit = self._quantity(result, "gas estimate")
        if gas_limit <= 0:
            raise EthereumMainnetDataError("RPC returned a zero gas estimate")
        return gas_limit

    async def estimate_transfer_fee(
        self,
        *,
        from_address: str,
        to_address: str,
        amount_base_units: int,
        asset: MainnetAssetRoute,
    ) -> EthereumFeeEstimate:
        if type(amount_base_units) is not int or amount_base_units <= 0:
            raise ValueError("Transfer amount must be positive base units")
        sender = self._address(from_address)
        recipient = self._address(to_address)
        registered_asset = self._registered_asset(asset)
        if registered_asset.kind == "native":
            value_wei = amount_base_units
            data = "0x"
        elif (
            registered_asset.kind == "token"
            and registered_asset.contract_or_mint
        ):
            contract = self._address(registered_asset.contract_or_mint)
            await self._validate_token_contract(
                contract,
                registered_asset.decimals,
                registered_asset.symbol,
            )
            value_wei = 0
            data = (
                "0xa9059cbb"
                + recipient[2:].lower().rjust(64, "0")
                + format(amount_base_units, "064x")
            )
        else:
            raise EthereumMainnetDataError(
                "Ethereum asset is unsupported or not explicitly configured"
            )

        gas_limit = await self.estimate_gas(
            from_address=sender,
            to_address=registered_asset.contract_or_mint
            if registered_asset.kind == "token"
            and registered_asset.contract_or_mint
            else recipient,
            value_wei=value_wei,
            data=data,
        )
        fee_model, max_fee, priority_fee = await self._fee_per_gas()
        return EthereumFeeEstimate(
            fee_model=fee_model,
            gas_limit=gas_limit,
            max_fee_per_gas_wei=max_fee,
            max_priority_fee_per_gas_wei=priority_fee,
            maximum_fee_wei=gas_limit * max_fee,
        )

    async def _fee_per_gas(self) -> tuple[Literal["eip1559", "legacy"], int, int]:
        latest = await self.get_block_by_number("latest")
        if latest is None:
            raise EthereumMainnetDataError("RPC did not return the latest block")
        base_fee_value = latest.get("baseFeePerGas")
        if base_fee_value is not None:
            base_fee = self._quantity(base_fee_value, "base fee")
            try:
                priority_fee = self._quantity(
                    await self.rpc.call("eth_maxPriorityFeePerGas"),
                    "priority fee",
                )
            except MainnetRpcError as exc:
                if exc.category == "network_mismatch":
                    raise
            else:
                if priority_fee < 0:
                    raise EthereumMainnetDataError("RPC returned a negative priority fee")
                max_fee = base_fee * 2 + priority_fee
                if max_fee <= 0:
                    raise EthereumMainnetDataError("RPC returned a zero EIP-1559 fee")
                return "eip1559", max_fee, priority_fee

        gas_price = self._quantity(
            await self.rpc.call("eth_gasPrice"),
            "legacy gas price",
        )
        if gas_price <= 0:
            raise EthereumMainnetDataError("RPC returned a zero legacy gas price")
        return "legacy", gas_price, 0

    def _validate_block(
        self,
        block: Mapping[str, object],
        *,
        expected_hash: str | None = None,
    ) -> None:
        self._quantity(block.get("number"), "block number")
        returned_hash = self._hash32(block.get("hash"))
        if expected_hash is not None and returned_hash.lower() != expected_hash.lower():
            raise EthereumMainnetDataError("Block hash does not match the query")

    @staticmethod
    def _validate_scan_range(from_block: int, to_block: int) -> None:
        if (
            type(from_block) is not int
            or type(to_block) is not int
            or from_block < 0
            or to_block < from_block
            or to_block - from_block + 1 > _MAX_DEPOSIT_SCAN_BLOCKS
        ):
            raise ValueError("Ethereum deposit scan range is invalid or too large")

    def _registered_asset(self, asset: MainnetAssetRoute) -> MainnetAssetRoute:
        registered = self.assets.get(asset.symbol)
        if (
            registered is None
            or asset.network_key != self.rpc_network_key
            or asset.kind != registered.kind
            or asset.decimals != registered.decimals
            or asset.contract_or_mint != registered.contract_or_mint
        ):
            raise EthereumMainnetDataError(
                "Asset is unsupported or does not match the configured Ethereum registry"
            )
        if registered.kind == "token" and not registered.contract_or_mint:
            raise EthereumMainnetDataError(
                "Ethereum token is unsupported or not explicitly configured"
            )
        return registered

    async def _validate_token_contract(
        self,
        contract_address: str,
        expected_decimals: int,
        expected_symbol: str,
    ) -> None:
        code = await self.rpc.call("eth_getCode", [contract_address, "latest"])
        if not isinstance(code, str) or not code.startswith("0x"):
            raise EthereumMainnetDataError("Token contract code is malformed")
        code_data = code[2:]
        if not code_data or len(code_data) % 2 or not _HEX_DATA.fullmatch(code_data):
            raise EthereumMainnetDataError("Token address has no valid contract code")

        decimals_result = await self.rpc.call(
            "eth_call",
            [{"to": contract_address, "data": "0x313ce567"}, "latest"],
        )
        decimals = self._abi_uint256(decimals_result, "token decimals")
        if decimals != expected_decimals:
            raise EthereumMainnetDataError(
                "Token contract decimals do not match the configured asset"
            )
        symbol_result = await self.rpc.call(
            "eth_call",
            [{"to": contract_address, "data": "0x95d89b41"}, "latest"],
        )
        try:
            symbol = decode_erc20_symbol(symbol_result)
        except ValueError as exc:
            raise EthereumMainnetDataError(
                "Token contract returned invalid symbol metadata"
            ) from exc
        if symbol.casefold() != expected_symbol.casefold():
            raise EthereumMainnetDataError(
                "Token contract symbol does not match the configured asset"
            )

    @staticmethod
    def _address(value: object) -> str:
        if not isinstance(value, str) or not Web3.is_address(value):
            raise ValueError("Invalid Ethereum address")
        return Web3.to_checksum_address(value)

    @staticmethod
    def _hash32(value: object) -> str:
        if not isinstance(value, str) or not _HASH32.fullmatch(value):
            raise ValueError("Invalid Ethereum transaction or block hash")
        return value

    @staticmethod
    def _quantity(value: object, label: str) -> int:
        if not isinstance(value, str) or not _HEX_QUANTITY.fullmatch(value):
            raise EthereumMainnetDataError(f"RPC returned an invalid {label}")
        return int(value, 16)

    @staticmethod
    def _abi_uint256(value: object, label: str) -> int:
        if (
            not isinstance(value, str)
            or not value.startswith("0x")
            or len(value) != 66
            or not _HEX_DATA.fullmatch(value[2:])
        ):
            raise EthereumMainnetDataError(f"RPC returned invalid ABI data for {label}")
        return int(value[2:], 16)

    @staticmethod
    def _mapping(value: object, label: str) -> Mapping[str, object]:
        if not isinstance(value, Mapping) or not all(
            isinstance(key, str) for key in value
        ):
            raise EthereumMainnetDataError(f"RPC returned an invalid {label}")
        return value


EvmMainnetProvider = EthereumMainnetProvider

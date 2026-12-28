"""Shared EVM adapter powered by web3.py (async)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from eth_account import Account
from web3 import Web3
from web3.exceptions import TransactionNotFound
from web3.middleware import ExtraDataToPOAMiddleware

from app.blockchain.adapters.base import BroadcastResult, FeeEstimate, TxInfo
from app.blockchain.contracts.erc20 import ERC20_ABI
from app.core import financial_execution
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.rpc_policy import TESTNET_CHAIN_IDS, assert_testnet_rpc_endpoint

logger = get_logger(__name__)


class EvmAdapter:
    """Concrete EVM implementation reused by network-specific subclasses."""

    network_key: str = "ethereum"
    chain_id: int = 1
    native_symbol: str = "ETH"
    needs_poa: bool = False

    def __init__(
        self,
        rpc_url: str,
        chain_id: int | None = None,
        native_symbol: str | None = None,
    ) -> None:
        assert_testnet_rpc_endpoint(self.network_key, rpc_url)
        self.rpc_url = rpc_url
        if chain_id is not None:
            self.chain_id = chain_id
        if native_symbol is not None:
            self.native_symbol = native_symbol
        self._w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30}))
        if self.needs_poa:
            self._w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

    def _run(self, func, *args, **kwargs):
        assert_testnet_rpc_endpoint(self.network_key, self.rpc_url)
        return asyncio.to_thread(func, *args, **kwargs)

    def validate_address(self, address: str) -> str:
        if not Web3.is_address(address):
            raise ValueError("Invalid address")
        return Web3.to_checksum_address(address)

    async def get_balance(self, address: str) -> Decimal:
        checksum = self.validate_address(address)
        wei = await self._run(self._w3.eth.get_balance, checksum)
        return Decimal(wei) / Decimal(10**18)

    async def get_pending_nonce(self, address: str) -> int:
        checksum = self.validate_address(address)
        nonce = await self._run(self._w3.eth.get_transaction_count, checksum, "pending")
        if not isinstance(nonce, int) or nonce < 0:
            raise RuntimeError("EVM RPC returned an invalid pending nonce")
        return nonce

    async def verify_network_identity(self) -> None:
        expected_chain_id = TESTNET_CHAIN_IDS.get(self.network_key)
        if expected_chain_id is None or self.chain_id != expected_chain_id:
            raise RuntimeError("EVM adapter is not configured for its approved testnet")
        remote_chain_id = await self._run(lambda: self._w3.eth.chain_id)
        if remote_chain_id != expected_chain_id:
            raise RuntimeError("EVM RPC chain ID does not match the approved testnet")

    async def get_token_balance(self, address: str, contract: str, decimals: int) -> Decimal:
        checksum = self.validate_address(address)
        token = self.validate_address(contract)
        contract_obj = self._w3.eth.contract(address=token, abi=ERC20_ABI)
        raw = await self._run(contract_obj.functions.balanceOf(checksum).call)
        return Decimal(raw) / Decimal(10**decimals)

    async def estimate_fee(
        self,
        *,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
    ) -> FeeEstimate:
        sender = self.validate_address(from_address)
        recipient = self.validate_address(to_address)
        latest = await self._run(self._w3.eth.get_block, "latest")
        base_fee_value = latest.get("baseFeePerGas")
        if base_fee_value is None:
            max_fee = int(await self._run(lambda: self._w3.eth.gas_price))
            priority = 0
            fee_model = "legacy"
        else:
            base_fee = int(base_fee_value)
            priority = int(await self._run(lambda: self._w3.eth.max_priority_fee))
            max_fee = base_fee * 2 + priority
            fee_model = "eip1559"

        if token_contract:
            contract = self._w3.eth.contract(
                address=self.validate_address(token_contract), abi=ERC20_ABI
            )
            amount = int(value * (10**token_decimals))
            tx = contract.functions.transfer(recipient, amount).build_transaction(
                {"from": sender, "nonce": 0, "chainId": self.chain_id}
            )
            gas_limit = await self._run(self._w3.eth.estimate_gas, tx)
        else:
            wei = int(value * Decimal(10**18))
            gas_limit = await self._run(
                self._w3.eth.estimate_gas,
                {"from": sender, "to": recipient, "value": wei},
            )

        fee_wei = gas_limit * max_fee
        return FeeEstimate(
            gas_limit=gas_limit,
            max_fee_per_gas_wei=max_fee,
            max_priority_fee_per_gas_wei=int(priority),
            estimated_fee_native=Decimal(fee_wei) / Decimal(10**18),
            native_symbol=self.native_symbol,
            fee_model=fee_model,
        )

    @staticmethod
    def _transaction_fee_fields(fee: FeeEstimate) -> dict[str, int]:
        if fee.fee_model == "legacy":
            return {"gasPrice": fee.max_fee_per_gas_wei}
        if fee.fee_model == "eip1559":
            return {
                "maxFeePerGas": fee.max_fee_per_gas_wei,
                "maxPriorityFeePerGas": fee.max_priority_fee_per_gas_wei,
                "type": 2,
            }
        raise RuntimeError("EVM fee estimate has no supported fee model")

    async def send_transaction(
        self,
        *,
        private_key: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
        maximum_fee_native: Decimal | None = None,
        on_signed: Callable[[str, int | None], Awaitable[None]] | None = None,
        execution_settings: Settings | None = None,
        nonce: int | None = None,
    ) -> BroadcastResult:
        if execution_settings is None:
            financial_execution.assert_financial_execution_allowed("EVM broadcast")
        financial_execution.assert_testnet_execution_allowed(
            execution_settings,
            network_key=self.network_key,
            network_is_testnet=True,
            chain_id=self.chain_id,
        )
        if (
            execution_settings.rpc_for(self.network_key).rstrip("/")
            != self.rpc_url.rstrip("/")
        ):
            raise financial_execution.FinancialExecutionDisabledError(
                "EVM adapter RPC does not match the explicitly configured testnet"
            )
        remote_chain_id = await self._run(lambda: self._w3.eth.chain_id)
        if (
            self.chain_id != TESTNET_CHAIN_IDS[self.network_key]
            or remote_chain_id != self.chain_id
        ):
            raise financial_execution.FinancialExecutionDisabledError(
                "EVM RPC chain ID does not match the approved testnet"
            )
        account = Account.from_key(private_key)
        sender = account.address
        recipient = self.validate_address(to_address)
        if nonce is None:
            nonce = await self.get_pending_nonce(sender)
        elif nonce < 0:
            raise ValueError("Reserved EVM nonce is invalid")
        fee = await self.estimate_fee(
            from_address=sender,
            to_address=recipient,
            value=value,
            token_contract=token_contract,
            token_decimals=token_decimals,
        )
        if (
            maximum_fee_native is not None
            and fee.estimated_fee_native > maximum_fee_native
        ):
            raise ValueError("Current network fee exceeds the approved quote maximum")

        if token_contract:
            contract = self._w3.eth.contract(
                address=self.validate_address(token_contract), abi=ERC20_ABI
            )
            amount = int(value * (10**token_decimals))
            tx: dict[str, Any] = contract.functions.transfer(recipient, amount).build_transaction(
                {
                    "from": sender,
                    "nonce": nonce,
                    "chainId": self.chain_id,
                    "gas": fee.gas_limit,
                    **self._transaction_fee_fields(fee),
                }
            )
        else:
            wei = int(value * Decimal(10**18))
            tx = {
                "from": sender,
                "to": recipient,
                "value": wei,
                "nonce": nonce,
                "chainId": self.chain_id,
                "gas": fee.gas_limit,
                **self._transaction_fee_fields(fee),
            }

        signed = account.sign_transaction(tx)
        raw = signed.raw_transaction
        signed_hash = signed.hash.hex()
        if on_signed is not None:
            await on_signed(signed_hash, None)
        tx_hash = await self._run(self._w3.eth.send_raw_transaction, raw)
        broadcast_hash = tx_hash.hex()
        if broadcast_hash.lower() != signed_hash.lower():
            raise RuntimeError("Broadcast transaction hash did not match signed transaction")
        return BroadcastResult(tx_hash=signed_hash)

    async def get_transaction(self, tx_hash: str) -> TxInfo | None:
        try:
            tx = await self._run(self._w3.eth.get_transaction, tx_hash)
        except TransactionNotFound:
            return None
        if tx is None:
            return None
        receipt = None
        try:
            receipt = await self._run(self._w3.eth.get_transaction_receipt, tx_hash)
        except TransactionNotFound:
            receipt = None
        latest = await self.get_latest_block()
        block_number = receipt["blockNumber"] if receipt else tx.get("blockNumber")
        confirmations = (latest - block_number + 1) if block_number is not None else 0
        if receipt is None:
            status = "pending"
        elif int(receipt.get("status", 0)) == 1:
            status = "success"
        else:
            status = "failed"
        return TxInfo(
            tx_hash=tx_hash,
            status=status,
            block_number=block_number,
            confirmations=confirmations,
            from_address=tx.get("from"),
            to_address=tx.get("to"),
            value_wei=int(tx.get("value") or 0),
            network_fee=(
                Decimal(int(receipt["gasUsed"]) * int(receipt["effectiveGasPrice"]))
                / Decimal(10**18)
                if receipt is not None
                and receipt.get("gasUsed") is not None
                and receipt.get("effectiveGasPrice") is not None
                else None
            ),
            block_hash=(
                self._normalized_hash(receipt["blockHash"])
                if receipt is not None and receipt.get("blockHash") is not None
                else None
            ),
        )

    async def get_transaction_status(self, tx_hash: str) -> str:
        info = await self.get_transaction(tx_hash)
        return info.status if info else "pending"

    async def get_latest_block(self) -> int:
        return int(await self._run(self._w3.eth.get_block_number))

    async def get_block_number_at_or_before(
        self,
        timestamp: int,
        *,
        latest_block: int | None = None,
    ) -> int:
        if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
            raise ValueError("Invalid EVM block timestamp")

        if latest_block is None:
            latest = await self.get_latest_block()
        elif isinstance(latest_block, bool) or not isinstance(latest_block, int) or latest_block < 0:
            raise ValueError("Invalid EVM latest block")
        else:
            latest = latest_block
        latest_block = await self._run(self._w3.eth.get_block, latest)
        latest_timestamp = self._block_timestamp(latest_block)
        if timestamp >= latest_timestamp:
            return latest

        genesis_block = await self._run(self._w3.eth.get_block, 0)
        genesis_timestamp = self._block_timestamp(genesis_block)
        if timestamp < genesis_timestamp:
            return 0

        lower = 0
        upper = latest
        while lower < upper:
            middle = (lower + upper + 1) // 2
            block = await self._run(self._w3.eth.get_block, middle)
            if self._block_timestamp(block) <= timestamp:
                lower = middle
            else:
                upper = middle - 1
        return lower

    @staticmethod
    def _block_timestamp(block: object) -> int:
        if not hasattr(block, "get"):
            raise RuntimeError("EVM block response is invalid")
        timestamp = block.get("timestamp")
        if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
            raise RuntimeError("EVM block response has an invalid timestamp")
        return timestamp

    async def get_block_hash(self, block_number: int) -> str:
        if type(block_number) is not int or block_number < 0:
            raise ValueError("Invalid EVM block number")
        block = await self._run(self._w3.eth.get_block, block_number)
        if not isinstance(block, dict) and not hasattr(block, "get"):
            raise RuntimeError("EVM block response is invalid")
        return self._normalized_hash(block.get("hash"))

    @staticmethod
    def _normalized_hash(value: object) -> str:
        if hasattr(value, "hex"):
            value = value.hex()
        if not isinstance(value, str):
            raise RuntimeError("Blockchain provider returned an invalid block hash")
        normalized = value.removeprefix("0x").lower()
        if len(normalized) != 64 or any(
            character not in "0123456789abcdef" for character in normalized
        ):
            raise RuntimeError("Blockchain provider returned an invalid block hash")
        return normalized

    async def get_native_incoming(self, address: str, from_block: int, to_block: int) -> list[dict]:
        """Best-effort scan of recent blocks for native transfers to address.

        Full archive indexing needs a dedicated indexer; this scans a limited range
        suitable for testnet watching.
        """
        checksum = self.validate_address(address).lower()
        found: list[dict] = []
        if (
            type(from_block) is not int
            or type(to_block) is not int
            or from_block < 0
            or to_block < from_block
            or to_block - from_block > 40
        ):
            raise ValueError("EVM native deposit scan range exceeds its safe limit")
        for block_no in range(from_block, to_block + 1):
            try:
                block = await self._run(self._w3.eth.get_block, block_no, full_transactions=True)
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to scan EVM block {block_no} for native deposits"
                ) from exc
            block_hash = self._normalized_hash(block.get("hash"))
            for tx in block.get("transactions") or []:
                to_addr = (tx.get("to") or "").lower() if tx.get("to") else ""
                if to_addr == checksum and int(tx.get("value") or 0) > 0:
                    found.append(
                        {
                            "tx_hash": tx["hash"].hex() if hasattr(tx["hash"], "hex") else tx["hash"],
                            "from": tx.get("from"),
                            "to": tx.get("to"),
                            "value_wei": int(tx.get("value") or 0),
                            "block_number": block_no,
                            "block_hash": block_hash,
                            "event_index": -1,
                        }
                    )
        return found

    async def get_token_transfers(
        self, address: str, contract: str, from_block: int, to_block: int
    ) -> list[dict]:
        if (
            type(from_block) is not int
            or type(to_block) is not int
            or from_block < 0
            or to_block < from_block
            or to_block - from_block > 2_000
        ):
            raise ValueError("EVM token deposit scan range exceeds its safe limit")
        checksum = self.validate_address(address)
        token = self.validate_address(contract)
        contract_obj = self._w3.eth.contract(address=token, abi=ERC20_ABI)
        event = contract_obj.events.Transfer()
        try:
            logs = await self._run(
                event.get_logs,
                argument_filters={"to": checksum},
                from_block=from_block,
                to_block=to_block,
            )
        except Exception as exc:
            logger.warning("token_logs_failed", network=self.network_key, error=str(exc))
            raise RuntimeError(
                f"Failed to scan {self.network_key} token transfer logs"
            ) from exc
        results = []
        for entry in logs:
            args = entry["args"]
            results.append(
                {
                    "tx_hash": entry["transactionHash"].hex(),
                    "from": args["from"],
                    "to": args["to"],
                    "value": int(args["value"]),
                    "block_number": entry["blockNumber"],
                    "block_hash": self._normalized_hash(entry["blockHash"]),
                    "event_index": int(entry["logIndex"]),
                    "contract_address": token.lower(),
                }
            )
        return results


class EthereumAdapter(EvmAdapter):
    network_key = "ethereum"
    chain_id = 1
    native_symbol = "ETH"


class BscAdapter(EvmAdapter):
    network_key = "bsc"
    chain_id = 56
    native_symbol = "BNB"
    needs_poa = True


class PolygonAdapter(EvmAdapter):
    network_key = "polygon"
    chain_id = 137
    native_symbol = "POL"
    needs_poa = True


class ArbitrumAdapter(EvmAdapter):
    network_key = "arbitrum"
    chain_id = 42161
    native_symbol = "ETH"


class BaseAdapter(EvmAdapter):
    network_key = "base"
    chain_id = 8453
    native_symbol = "ETH"

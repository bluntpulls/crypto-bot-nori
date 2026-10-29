"""Shared EVM adapter powered by web3.py (async)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from eth_account import Account
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware

from app.blockchain.adapters.base import BroadcastResult, FeeEstimate, TxInfo
from app.blockchain.contracts.erc20 import ERC20_ABI
from app.core.logging import get_logger

logger = get_logger(__name__)


class EvmAdapter:
    """Concrete EVM implementation reused by network-specific subclasses."""

    network_key: str = "ethereum"
    chain_id: int = 1
    native_symbol: str = "ETH"
    needs_poa: bool = False

    def __init__(self, rpc_url: str, chain_id: int | None = None, native_symbol: str | None = None) -> None:
        self.rpc_url = rpc_url
        if chain_id is not None:
            self.chain_id = chain_id
        if native_symbol is not None:
            self.native_symbol = native_symbol
        self._w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30}))
        if self.needs_poa:
            self._w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

    def _run(self, func, *args, **kwargs):
        return asyncio.to_thread(func, *args, **kwargs)

    def validate_address(self, address: str) -> str:
        if not Web3.is_address(address):
            raise ValueError("Invalid address")
        return Web3.to_checksum_address(address)

    async def get_balance(self, address: str) -> Decimal:
        checksum = self.validate_address(address)
        wei = await self._run(self._w3.eth.get_balance, checksum)
        return Decimal(wei) / Decimal(10**18)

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
        base_fee = int(latest.get("baseFeePerGas") or await self._run(lambda: self._w3.eth.gas_price))
        priority = int(await self._run(lambda: self._w3.eth.max_priority_fee))
        max_fee = base_fee * 2 + int(priority)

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
        )

    async def send_transaction(
        self,
        *,
        private_key: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 18,
    ) -> BroadcastResult:
        account = Account.from_key(private_key)
        sender = account.address
        recipient = self.validate_address(to_address)
        nonce = await self._run(self._w3.eth.get_transaction_count, sender, "pending")
        fee = await self.estimate_fee(
            from_address=sender,
            to_address=recipient,
            value=value,
            token_contract=token_contract,
            token_decimals=token_decimals,
        )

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
                    "maxFeePerGas": fee.max_fee_per_gas_wei,
                    "maxPriorityFeePerGas": fee.max_priority_fee_per_gas_wei,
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
                "maxFeePerGas": fee.max_fee_per_gas_wei,
                "maxPriorityFeePerGas": fee.max_priority_fee_per_gas_wei,
                "type": 2,
            }

        signed = account.sign_transaction(tx)
        raw = signed.raw_transaction
        tx_hash = await self._run(self._w3.eth.send_raw_transaction, raw)
        return BroadcastResult(tx_hash=tx_hash.hex())

    async def get_transaction(self, tx_hash: str) -> TxInfo | None:
        try:
            tx = await self._run(self._w3.eth.get_transaction, tx_hash)
        except Exception:
            return None
        if tx is None:
            return None
        receipt = None
        try:
            receipt = await self._run(self._w3.eth.get_transaction_receipt, tx_hash)
        except Exception:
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
        )

    async def get_transaction_status(self, tx_hash: str) -> str:
        info = await self.get_transaction(tx_hash)
        return info.status if info else "pending"

    async def get_latest_block(self) -> int:
        return int(await self._run(self._w3.eth.get_block_number))

    async def get_native_incoming(self, address: str, from_block: int, to_block: int) -> list[dict]:
        """Best-effort scan of recent blocks for native transfers to address.

        Full archive indexing needs a dedicated indexer; this scans a limited range
        suitable for testnet watching.
        """
        checksum = self.validate_address(address).lower()
        found: list[dict] = []
        # Cap scan window to avoid long RPC storms
        start = max(from_block, to_block - 40)
        for block_no in range(start, to_block + 1):
            try:
                block = await self._run(self._w3.eth.get_block, block_no, full_transactions=True)
            except Exception:
                continue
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
                        }
                    )
        return found

    async def get_token_transfers(
        self, address: str, contract: str, from_block: int, to_block: int
    ) -> list[dict]:
        checksum = self.validate_address(address)
        token = self.validate_address(contract)
        contract_obj = self._w3.eth.contract(address=token, abi=ERC20_ABI)
        event = contract_obj.events.Transfer()
        try:
            logs = await self._run(
                event.get_logs,
                argument_filters={"to": checksum},
                from_block=max(from_block, to_block - 2_000),
                to_block=to_block,
            )
        except Exception as exc:
            logger.warning("token_logs_failed", network=self.network_key, error=str(exc))
            return []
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

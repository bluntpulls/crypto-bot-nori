from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

import httpx
from web3 import Web3

from app.blockchain.adapters.mainnet_readonly_rpc import (
    MainnetReadOnlyRpcPool,
    MainnetRpcError,
    MainnetRpcHealth,
)
from app.core.config import Settings
from app.services.mainnet_asset_registry import (
    MainnetAssetRoute,
    assets_for_network,
)

_HASH32 = re.compile(r"0x[0-9a-fA-F]{64}\Z")
_HEX_DATA = re.compile(r"(?:[0-9a-fA-F]{2})*\Z")
_HEX_QUANTITY = re.compile(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)\Z")
_WEI_PER_ETH = 10**18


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
    """Read-only Ethereum Mainnet RPC operations with strict response validation."""

    def __init__(
        self,
        rpc: MainnetReadOnlyRpcPool,
        *,
        assets: tuple[MainnetAssetRoute, ...] | None = None,
    ) -> None:
        if rpc.network_key != "ethereum":
            raise ValueError("Ethereum Mainnet provider requires Ethereum RPC")
        self.rpc = rpc
        configured_assets = (
            assets_for_network("ethereum") if assets is None else assets
        )
        self.assets = {
            asset.symbol: asset
            for asset in configured_assets
            if asset.network_key == "ethereum"
        }

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> EthereumMainnetProvider:
        return cls(
            MainnetReadOnlyRpcPool.from_settings(
                "ethereum",
                settings,
                transport=transport,
            ),
            assets=assets_for_network("ethereum", settings),
        )

    async def verify_chain_identity(self) -> None:
        result = await self.rpc.call("eth_chainId")
        if self._quantity(result, "chain ID") != 1:
            raise MainnetRpcError("ethereum", "network_mismatch")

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
        if registered_asset.symbol == "ETH":
            return await self.get_native_balance_wei(address)
        if registered_asset.kind != "token" or not registered_asset.contract_or_mint:
            raise EthereumMainnetDataError(
                "Ethereum token is unsupported or not explicitly configured"
            )
        return await self._get_erc20_balance(
            address,
            registered_asset.contract_or_mint,
            expected_decimals=registered_asset.decimals,
        )

    async def _get_erc20_balance(
        self,
        address: str,
        contract_address: str,
        *,
        expected_decimals: int,
    ) -> int:
        owner = self._address(address)
        contract = self._address(contract_address)
        if type(expected_decimals) is not int or expected_decimals != 6:
            raise EthereumMainnetDataError("Unsupported Ethereum token decimals")
        await self._validate_token_contract(contract, expected_decimals)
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
        if chain_id is not None and self._quantity(chain_id, "transaction chain ID") != 1:
            raise EthereumMainnetDataError("Transaction is not on Ethereum Mainnet")
        block_number = transaction.get("blockNumber")
        if block_number is not None:
            self._quantity(block_number, "transaction block number")
        return transaction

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
        if registered_asset.symbol == "ETH":
            value_wei = amount_base_units
            data = "0x"
        elif (
            registered_asset.kind == "token"
            and registered_asset.symbol in {"USDT", "USDC"}
            and registered_asset.decimals == 6
            and registered_asset.contract_or_mint
        ):
            contract = self._address(registered_asset.contract_or_mint)
            await self._validate_token_contract(
                contract,
                registered_asset.decimals,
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

    def _registered_asset(self, asset: MainnetAssetRoute) -> MainnetAssetRoute:
        registered = self.assets.get(asset.symbol)
        if (
            registered is None
            or asset.network_key != "ethereum"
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

    @staticmethod
    def _address(value: str) -> str:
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

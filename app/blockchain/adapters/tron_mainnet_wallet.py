from __future__ import annotations

import asyncio
import re
from decimal import Decimal

import httpx
from tronpy.keys import to_base58check_address, to_raw_address

from app.blockchain.adapters.evm_token_metadata import decode_erc20_symbol
from app.blockchain.adapters.tron_mainnet_readonly import (
    TronMainnetProviderPair,
    TronMainnetReadOnlyProvider,
    TronProviderError,
)
from app.core.config import Settings
from app.core.tron_mainnet import (
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.services.tron_wallet import validate_tron_address

_HEX = re.compile(r"[0-9a-fA-F]+\Z")


class TronMainnetWalletAdapter:
    """Read-only Mainnet balances; execution remains in reviewed withdrawal services."""

    network_key = "tron_mainnet"
    chain_id = None
    native_symbol = "TRX"

    def __init__(self, providers: TronMainnetProviderPair) -> None:
        self.providers = providers

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        primary_transport: httpx.AsyncBaseTransport | None = None,
        secondary_transport: httpx.AsyncBaseTransport | None = None,
    ) -> TronMainnetWalletAdapter:
        if settings.is_testnet:
            raise ValueError("TRON Mainnet wallet balances require Mainnet mode")
        return cls(
            TronMainnetProviderPair.from_settings(
                settings,
                primary_transport=primary_transport,
                secondary_transport=secondary_transport,
            )
        )

    @staticmethod
    def validate_address(address: str) -> str:
        return validate_tron_address(address)

    async def get_balance(self, address: str) -> Decimal:
        owner = self.validate_address(address)
        before = await self.providers.get_head(solidified=True)
        primary, secondary = await asyncio.gather(
            self._account_balance(self.providers.primary, owner),
            self._account_balance(self.providers.secondary, owner),
        )
        after = await self.providers.get_head(solidified=True)
        self._require_stable_head(before, after)
        if primary != secondary:
            raise TronProviderError("Independent TRON providers disagree on account balance")
        return Decimal(primary).scaleb(-6)

    async def get_token_balance(
        self,
        address: str,
        contract: str,
        decimals: int,
    ) -> Decimal:
        owner = self.validate_address(address)
        token_contract = self.validate_address(contract)
        if (
            token_contract != TRON_MAINNET_USDT_CONTRACT
            or type(decimals) is not int
            or decimals != TRON_MAINNET_USDT_DECIMALS
        ):
            raise ValueError("Only the explicitly configured six-decimal Mainnet USDT is supported")

        before = await self.providers.get_head(solidified=True)
        primary, secondary = await asyncio.gather(
            self._token_balance(self.providers.primary, owner),
            self._token_balance(self.providers.secondary, owner),
        )
        after = await self.providers.get_head(solidified=True)
        self._require_stable_head(before, after)
        if primary != secondary:
            raise TronProviderError("Independent TRON providers disagree on USDT balance")
        return Decimal(primary).scaleb(-decimals)

    async def _account_balance(
        self,
        provider: TronMainnetReadOnlyProvider,
        owner: str,
    ) -> int:
        response = await provider.resource_rpc(
            "walletsolidity/getaccount",
            {"address": owner, "visible": True},
        )
        address_value = response.get("address")
        balance_value = response.get("balance")
        if address_value is None and balance_value is None:
            return 0
        if self._canonical_address(address_value) != owner:
            raise TronProviderError("TRON account response belongs to another address")
        return _provider_uint(balance_value, "TRX balance")

    async def _token_balance(
        self,
        provider: TronMainnetReadOnlyProvider,
        owner: str,
    ) -> int:
        contract_result = await provider.resource_rpc(
            "walletsolidity/getcontract",
            {"value": TRON_MAINNET_USDT_CONTRACT, "visible": True},
        )
        bytecode = contract_result.get("bytecode")
        if (
            not isinstance(bytecode, str)
            or not bytecode
            or len(bytecode) % 2
            or _HEX.fullmatch(bytecode) is None
        ):
            raise TronProviderError("Configured TRON USDT contract code is unavailable")
        returned_contract = contract_result.get("contract_address")
        if (
            returned_contract is not None
            and self._canonical_address(returned_contract)
            != TRON_MAINNET_USDT_CONTRACT
        ):
            raise TronProviderError("TRON provider returned another token contract")

        decimals = await self._constant_call(provider, owner, "decimals()", "")
        if _constant_uint(decimals, "USDT decimals") != TRON_MAINNET_USDT_DECIMALS:
            raise TronProviderError("TRON Mainnet USDT decimals do not match configuration")
        symbol = await self._constant_call(provider, owner, "symbol()", "")
        try:
            decoded_symbol = decode_erc20_symbol("0x" + symbol)
        except ValueError as exc:
            raise TronProviderError("TRON Mainnet USDT symbol metadata is malformed") from exc
        if decoded_symbol.casefold() != "usdt":
            raise TronProviderError("TRON token symbol does not match configured Mainnet USDT")

        parameter = to_raw_address(owner)[1:].hex().rjust(64, "0")
        balance = await self._constant_call(
            provider,
            owner,
            "balanceOf(address)",
            parameter,
        )
        return _constant_uint(balance, "USDT balance")

    @staticmethod
    async def _constant_call(
        provider: TronMainnetReadOnlyProvider,
        owner: str,
        selector: str,
        parameter: str,
    ) -> str:
        response = await provider.resource_rpc(
            "walletsolidity/triggerconstantcontract",
            {
                "owner_address": owner,
                "contract_address": TRON_MAINNET_USDT_CONTRACT,
                "function_selector": selector,
                "parameter": parameter,
                "visible": True,
            },
        )
        result = response.get("result")
        values = response.get("constant_result")
        if (
            not isinstance(result, dict)
            or result.get("result") is not True
            or not isinstance(values, list)
            or len(values) != 1
            or not isinstance(values[0], str)
            or len(values[0]) > 4096
            or len(values[0]) % 2
            or _HEX.fullmatch(values[0]) is None
        ):
            raise TronProviderError(f"TRON token {selector} call failed or was malformed")
        return values[0]

    @staticmethod
    def _canonical_address(value: object) -> str:
        if not isinstance(value, str):
            raise TronProviderError("TRON provider address is malformed")
        if len(value) == 42 and value[:2].lower() == "41" and _HEX.fullmatch(value[2:]):
            try:
                value = to_base58check_address(bytes.fromhex(value))
            except ValueError as exc:
                raise TronProviderError("TRON provider address is malformed") from exc
        try:
            return validate_tron_address(value)
        except ValueError as exc:
            raise TronProviderError("TRON provider address is malformed") from exc

    @staticmethod
    def _require_stable_head(before, after) -> None:
        if before.number != after.number or before.block_id != after.block_id:
            raise TronProviderError("Solidified TRON head changed during balance observation")


def _provider_uint(value: object, field: str) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    raise TronProviderError(f"TRON provider field {field} is malformed")


def _constant_uint(value: str, field: str) -> int:
    if len(value) != 64 or _HEX.fullmatch(value) is None:
        raise TronProviderError(f"TRON provider field {field} is malformed")
    return int(value, 16)

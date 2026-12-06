from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import urlsplit

from tronpy.keys import to_base58check_address, to_raw_address

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronMainnetProviderPair,
    TronMainnetReadOnlyProvider,
    TronProviderError,
)
from app.core.config import Settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.services.tron_wallet import validate_tron_address

_HEX_32 = re.compile(r"[0-9a-fA-F]{64}\Z")
_MAINNET_PROVIDER_HOST = "api.trongrid.io"


class TronTreasuryLiquidityProviderError(RuntimeError):
    """TRON liquidity evidence is missing, stale, malformed, or conflicting."""


@dataclass(frozen=True)
class TronTreasuryLiquidityEvidence:
    network_key: str
    treasury_address: str
    contract_address: str
    token_decimals: int
    usdt_balance_base_units: int
    trx_balance_sun: int
    solidified_block_number: int
    solidified_block_id: str
    observed_at: datetime
    primary_provider_id: str
    secondary_provider_id: str


class TronTreasuryLiquidityProvider(Protocol):
    async def observe(
        self,
        *,
        treasury_address: str,
    ) -> TronTreasuryLiquidityEvidence: ...


class TronMainnetTreasuryLiquidityProvider:
    """Reads Mainnet Treasury balances from independent SolidityNode providers."""

    def __init__(self, providers: TronMainnetProviderPair) -> None:
        primary_host = urlsplit(providers.primary.endpoint).hostname
        if primary_host is None or primary_host.lower() != _MAINNET_PROVIDER_HOST:
            raise ValueError(
                "TRON Mainnet liquidity requires the official TronGrid Mainnet identity provider"
            )
        self.providers = providers

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        primary_transport=None,
        secondary_transport=None,
    ) -> TronMainnetTreasuryLiquidityProvider:
        return cls(
            TronMainnetProviderPair.from_settings(
                settings,
                primary_transport=primary_transport,
                secondary_transport=secondary_transport,
            )
        )

    async def observe(
        self,
        *,
        treasury_address: str,
    ) -> TronTreasuryLiquidityEvidence:
        try:
            canonical_address = validate_tron_address(treasury_address)
        except ValueError as exc:
            raise TronTreasuryLiquidityProviderError(
                "Treasury address is not a valid canonical TRON address"
            ) from exc
        if canonical_address != treasury_address:
            raise TronTreasuryLiquidityProviderError(
                "Treasury address must be stored in canonical TRON form"
            )

        before = await self.providers.get_head(solidified=True)
        primary, secondary = await asyncio.gather(
            self._read_provider(self.providers.primary, canonical_address),
            self._read_provider(self.providers.secondary, canonical_address),
        )
        after = await self.providers.get_head(solidified=True)
        if before.number != after.number or before.block_id != after.block_id:
            raise TronTreasuryLiquidityProviderError(
                "Solidified TRON block changed while liquidity evidence was collected"
            )
        if primary != secondary:
            raise TronTreasuryLiquidityProviderError(
                "Independent TRON providers disagree on Treasury liquidity"
            )

        usdt_balance, trx_balance, decimals = primary
        if decimals != TRON_MAINNET_USDT_DECIMALS:
            raise TronTreasuryLiquidityProviderError(
                "Mainnet USDT contract returned unexpected token decimals"
            )
        return TronTreasuryLiquidityEvidence(
            network_key=TRON_MAINNET_NETWORK_KEY,
            treasury_address=canonical_address,
            contract_address=TRON_MAINNET_USDT_CONTRACT,
            token_decimals=decimals,
            usdt_balance_base_units=usdt_balance,
            trx_balance_sun=trx_balance,
            solidified_block_number=after.number,
            solidified_block_id=after.block_id,
            observed_at=datetime.now(UTC),
            primary_provider_id=self.providers.primary.provider_id,
            secondary_provider_id=self.providers.secondary.provider_id,
        )

    @staticmethod
    async def _read_provider(
        provider: TronMainnetReadOnlyProvider,
        treasury_address: str,
    ) -> tuple[int, int, int]:
        contract = TRON_MAINNET_USDT_CONTRACT
        owner = {"address": treasury_address, "visible": True}
        balance_parameter = to_raw_address(treasury_address)[1:].hex().rjust(64, "0")
        balance_request = {
            "owner_address": treasury_address,
            "contract_address": contract,
            "function_selector": "balanceOf(address)",
            "parameter": balance_parameter,
            "visible": True,
        }
        decimals_request = {
            "owner_address": treasury_address,
            "contract_address": contract,
            "function_selector": "decimals()",
            "parameter": "",
            "visible": True,
        }
        try:
            account, balance_response, decimals_response = await asyncio.gather(
                provider.resource_rpc("walletsolidity/getaccount", owner),
                provider.resource_rpc(
                    "walletsolidity/triggerconstantcontract",
                    balance_request,
                ),
                provider.resource_rpc(
                    "walletsolidity/triggerconstantcontract",
                    decimals_request,
                ),
            )
        except (TimeoutError, OSError, TronProviderError) as exc:
            raise TronTreasuryLiquidityProviderError(
                f"TRON liquidity provider {provider.provider_id} is unavailable"
            ) from exc

        returned_address = _canonical_provider_address(account.get("address"))
        if returned_address != treasury_address:
            raise TronTreasuryLiquidityProviderError(
                f"TRON provider {provider.provider_id} returned another Treasury account"
            )
        trx_balance = _required_uint(account.get("balance"), "TRX balance")
        usdt_balance = _constant_result_uint(balance_response, "USDT balance")
        decimals = _constant_result_uint(decimals_response, "USDT decimals")
        return usdt_balance, trx_balance, decimals


def _required_uint(value: object, field: str) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    raise TronTreasuryLiquidityProviderError(
        f"TRON provider field {field} is malformed"
    )


def _canonical_provider_address(value: object) -> str:
    if not isinstance(value, str):
        raise TronTreasuryLiquidityProviderError(
            "TRON provider account address is malformed"
        )
    try:
        if len(value) == 42 and value[:2].lower() == "41":
            value = to_base58check_address(bytes.fromhex(value))
        return validate_tron_address(value)
    except (ValueError, TypeError) as exc:
        raise TronTreasuryLiquidityProviderError(
            "TRON provider account address is malformed"
        ) from exc


def _constant_result_uint(response: dict[str, object], field: str) -> int:
    result = response.get("result")
    values = response.get("constant_result")
    if (
        not isinstance(result, dict)
        or result.get("result") is not True
        or not isinstance(values, list)
        or len(values) != 1
        or not isinstance(values[0], str)
        or _HEX_32.fullmatch(values[0]) is None
    ):
        raise TronTreasuryLiquidityProviderError(
            f"TRON provider {field} constant call failed or was malformed"
        )
    return int(values[0], 16)

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import financial_execution
from app.core.config import Settings
from app.core.treasury_infrastructure import (
    aws_kms_configuration_present,
    broadcaster_configuration_present,
    signer_configuration_present,
    treasury_infrastructure_configuration_errors,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TreasuryAccount,
    TreasuryLiquidityPosition,
)

ActivationState = Literal["active", "inactive", "unknown"]


@dataclass(frozen=True)
class TreasuryReadinessReport:
    configuration_valid: bool
    configuration_errors: tuple[str, ...]
    primary_rpc_configured: bool
    secondary_rpc_configured: bool
    provider_agreement_healthy: bool | None
    treasury_liquidity_evidence_fresh: bool | None
    signer_interface_present: bool
    signer_configured: bool
    aws_kms_adapter_implemented: bool
    aws_kms_configured: bool
    kms_connectivity_verified: bool | None
    signer_identity_verified: bool | None
    production_signer_approved: bool
    broadcaster_configured: bool
    mainnet_activation_state: ActivationState
    financial_execution_enabled: bool
    execution_kill_switch_engaged: bool
    execution_permitted: bool
    readiness_state: str

    def as_dict(self) -> dict[str, object]:
        value = asdict(self)
        value["configuration_errors"] = list(self.configuration_errors)
        return value


def build_treasury_readiness_report(
    settings: Settings,
    *,
    provider_agreement_healthy: bool | None = None,
    liquidity_observed_at: datetime | None = None,
    liquidity_contradictory: bool = False,
    mainnet_network_active: bool | None = None,
    mainnet_usdt_active: bool | None = None,
    now: datetime | None = None,
) -> TreasuryReadinessReport:
    errors = treasury_infrastructure_configuration_errors(settings)
    observed_at = _as_utc(liquidity_observed_at)
    current_time = _as_utc(now) or datetime.now(UTC)
    evidence_fresh: bool | None = None
    if observed_at is not None:
        evidence_fresh = (
            not liquidity_contradictory
            and observed_at <= current_time + timedelta(seconds=30)
            and current_time - observed_at
            <= timedelta(seconds=settings.tron_mainnet_liquidity_max_age_seconds)
        )
    elif liquidity_contradictory:
        evidence_fresh = False

    if mainnet_network_active is None or mainnet_usdt_active is None:
        activation: ActivationState = "unknown"
    elif mainnet_network_active or mainnet_usdt_active:
        activation = "active"
    else:
        activation = "inactive"

    execution_enabled = financial_execution.FINANCIAL_EXECUTION_ENABLED
    has_required_runtime_evidence = (
        provider_agreement_healthy is True and evidence_fresh is True
    )
    configured = not errors
    if not configured or provider_agreement_healthy is False or evidence_fresh is False:
        state = "degraded"
    elif settings.treasury_signing_mode == "kms":
        state = "kms_adapter_not_implemented"
    elif has_required_runtime_evidence and configured:
        state = "configured_but_execution_disabled"
    else:
        state = "not_observed"

    return TreasuryReadinessReport(
        configuration_valid=configured,
        configuration_errors=errors,
        primary_rpc_configured=bool(settings.tron_mainnet_rpc_url.strip()),
        secondary_rpc_configured=bool(
            settings.tron_mainnet_secondary_rpc_url.strip()
        ),
        provider_agreement_healthy=provider_agreement_healthy,
        treasury_liquidity_evidence_fresh=evidence_fresh,
        signer_interface_present=True,
        signer_configured=signer_configuration_present(settings),
        aws_kms_adapter_implemented=False,
        aws_kms_configured=aws_kms_configuration_present(settings),
        kms_connectivity_verified=None,
        signer_identity_verified=None,
        production_signer_approved=False,
        broadcaster_configured=broadcaster_configuration_present(settings),
        mainnet_activation_state=activation,
        financial_execution_enabled=execution_enabled,
        execution_kill_switch_engaged=not execution_enabled,
        execution_permitted=False,
        readiness_state=state,
    )


async def load_treasury_readiness_report(
    session: AsyncSession,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> TreasuryReadinessReport:
    network = await session.scalar(
        select(SupportedNetwork).where(
            SupportedNetwork.key == TRON_MAINNET_NETWORK_KEY
        )
    )
    usdt = None
    trx = None
    usdt_position = None
    trx_position = None
    if network is not None:
        tokens = list(
            await session.scalars(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol.in_(("USDT", "TRX")),
                )
            )
        )
        usdt = next(
            (
                token
                for token in tokens
                if token.symbol == "USDT"
                and token.contract_address == TRON_MAINNET_USDT_CONTRACT
                and token.decimals == 6
            ),
            None,
        )
        trx = next(
            (
                token
                for token in tokens
                if token.symbol == "TRX"
                and token.kind.value == "native"
                and token.decimals == 6
            ),
            None,
        )
        if settings.treasury_tron_mainnet_address and usdt is not None and trx is not None:
            usdt_account = await _treasury_account(
                session,
                network_id=network.id,
                token_id=usdt.id,
                address=settings.treasury_tron_mainnet_address,
            )
            trx_account = await _treasury_account(
                session,
                network_id=network.id,
                token_id=trx.id,
                address=settings.treasury_tron_mainnet_address,
            )
            if usdt_account is not None:
                usdt_position = await session.scalar(
                    select(TreasuryLiquidityPosition).where(
                        TreasuryLiquidityPosition.treasury_account_id
                        == usdt_account.id
                    )
                )
            if trx_account is not None:
                trx_position = await session.scalar(
                    select(TreasuryLiquidityPosition).where(
                        TreasuryLiquidityPosition.treasury_account_id
                        == trx_account.id
                    )
                )

    network_active = network.is_active if network is not None else None
    usdt_active = usdt.is_active if usdt is not None else None
    agreement: bool | None = None
    observed_at: datetime | None = None
    contradictory = False
    if usdt_position is not None and trx_position is not None:
        contradictory = (
            usdt_position.evidence_hash != trx_position.evidence_hash
            or usdt_position.observed_block_number != trx_position.observed_block_number
            or usdt_position.observed_block_id != trx_position.observed_block_id
        )
        agreement = not contradictory
        observed_at = min(
            usdt_position.verified_at,
            trx_position.verified_at,
        )
        contradictory = contradictory or (
            usdt_position.requires_refresh or trx_position.requires_refresh
        )
    elif usdt_position is not None or trx_position is not None:
        observed_at = min(
            position.verified_at
            for position in (usdt_position, trx_position)
            if position is not None
        )
        agreement = False
        contradictory = True

    return build_treasury_readiness_report(
        settings,
        provider_agreement_healthy=agreement,
        liquidity_observed_at=observed_at,
        liquidity_contradictory=contradictory,
        mainnet_network_active=network_active,
        mainnet_usdt_active=usdt_active,
        now=now,
    )


async def _treasury_account(
    session: AsyncSession,
    *,
    network_id: int,
    token_id: int,
    address: str,
) -> TreasuryAccount | None:
    return await session.scalar(
        select(TreasuryAccount).where(
            TreasuryAccount.network_id == network_id,
            TreasuryAccount.asset_token_id == token_id,
            TreasuryAccount.address == address,
        )
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(UTC)

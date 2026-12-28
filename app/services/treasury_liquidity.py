from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.adapters.tron_treasury_liquidity import (
    TronTreasuryLiquidityEvidence,
    TronTreasuryLiquidityProvider,
    TronTreasuryLiquidityProviderError,
)
from app.core.config import get_settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
    validate_mainnet_usdt_asset_identity,
    validate_mainnet_usdt_identity,
)
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TreasuryAccount,
    TreasuryLiquidityEvent,
    TreasuryLiquidityPosition,
    TreasuryLiquidityReservation,
    TreasuryTrxFeeReservation,
)
from app.services.tron_wallet import validate_tron_address

_EVIDENCE_HASH = re.compile(r"[0-9a-f]{64}\Z")
_BLOCK_ID = re.compile(r"[0-9a-f]{64}\Z")
_MAX_OBSERVATION_AGE = timedelta(minutes=5)


class TreasuryLiquidityError(RuntimeError):
    pass


@dataclass(frozen=True)
class TreasuryLiquidityRefresh:
    usdt_balance_base_units: int
    trx_balance_sun: int
    funding_events: tuple[TreasuryLiquidityEvent, ...]


class TreasuryLiquidityService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def refresh_from_provider(
        self,
        *,
        treasury_account_id: UUID,
        provider: TronTreasuryLiquidityProvider,
    ) -> TreasuryLiquidityRefresh:
        treasury = await self.session.get(TreasuryAccount, treasury_account_id)
        if treasury is None:
            raise LookupError("Treasury account was not found")
        network = await self.session.get(SupportedNetwork, treasury.network_id)
        token = await self.session.get(SupportedToken, treasury.asset_token_id)
        if network is None or token is None or token.contract_address is None:
            raise TreasuryLiquidityError("Treasury network or asset metadata is missing")
        try:
            validate_mainnet_usdt_identity(
                network_key=network.key,
                network_family=network.network_family,
                chain_id=network.chain_id,
                is_testnet=network.is_testnet,
                network_active=network.is_active,
                token_symbol=token.symbol,
                token_kind=token.kind.value,
                token_contract_address=token.contract_address,
                token_decimals=token.decimals,
                token_active=token.is_active,
            )
        except ValueError as exc:
            raise TreasuryLiquidityError(
                "Treasury liquidity must be official inactive TRON Mainnet USDT"
            ) from exc
        if treasury.status != "active":
            raise TreasuryLiquidityError("Treasury account is not active")
        try:
            address = validate_tron_address(treasury.address or "")
        except ValueError as exc:
            raise TreasuryLiquidityError(
                "Treasury account has no canonical TRON Mainnet address"
            ) from exc
        if treasury.address != address:
            raise TreasuryLiquidityError(
                "Treasury address must be stored in canonical TRON form"
            )

        trx_token = await self.session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "TRX",
            )
        )
        if (
            trx_token is None
            or trx_token.kind.value != "native"
            or trx_token.decimals != 6
            or trx_token.contract_address is not None
        ):
            raise TreasuryLiquidityError(
                "TRON Mainnet native TRX asset metadata is unavailable"
            )
        trx_treasury = await self.session.scalar(
            select(TreasuryAccount).where(
                TreasuryAccount.network_id == network.id,
                TreasuryAccount.asset_token_id == trx_token.id,
            )
        )
        if (
            trx_treasury is None
            or trx_treasury.status != "active"
            or trx_treasury.address != address
        ):
            raise TreasuryLiquidityError(
                "TRX Treasury identity must match the verified USDT Treasury address"
            )
        try:
            evidence = await provider.observe(treasury_address=address)
        except TronTreasuryLiquidityProviderError as exc:
            raise TreasuryLiquidityError(str(exc)) from exc
        self._validate_provider_evidence(evidence, address)
        observed_at = evidence.observed_at.astimezone(UTC)
        now = datetime.now(UTC)
        if observed_at > now + timedelta(seconds=30) or now - observed_at > _MAX_OBSERVATION_AGE:
            raise TreasuryLiquidityError("Verified TRON liquidity evidence is stale")
        evidence_hash = self._evidence_hash(evidence)

        async with self.session.begin_nested():
            locked_treasury = await self.session.scalar(
                select(TreasuryAccount)
                .where(TreasuryAccount.id == treasury_account_id)
                .with_for_update()
            )
            if (
                locked_treasury is None
                or locked_treasury.address != address
                or locked_treasury.network_id != network.id
                or locked_treasury.asset_token_id != token.id
                or locked_treasury.status != "active"
            ):
                raise TreasuryLiquidityError(
                    "Treasury identity changed while liquidity evidence was collected"
                )
            locked_trx_treasury = await self.session.scalar(
                select(TreasuryAccount)
                .where(TreasuryAccount.id == trx_treasury.id)
                .with_for_update()
            )
            if (
                locked_trx_treasury is None
                or locked_trx_treasury.address != address
                or locked_trx_treasury.network_id != network.id
                or locked_trx_treasury.asset_token_id != trx_token.id
                or locked_trx_treasury.status != "active"
            ):
                raise TreasuryLiquidityError(
                    "TRX Treasury identity changed while liquidity evidence was collected"
                )
            evidence_items = (
                (
                    locked_treasury,
                    token,
                    evidence.usdt_balance_base_units,
                ),
                (
                    locked_trx_treasury,
                    trx_token,
                    evidence.trx_balance_sun,
                ),
            )
            funding_events: list[TreasuryLiquidityEvent] = []
            for account, asset, amount in evidence_items:
                _, _, funding_event = await self._record_balance(
                    treasury_account=account,
                    network=network,
                    token=asset,
                    amount_base_units=amount,
                    block_number=evidence.solidified_block_number,
                    block_id=evidence.solidified_block_id,
                    evidence_hash=evidence_hash,
                    observed_at=observed_at,
                )
                if funding_event is not None:
                    funding_events.append(funding_event)
            await self.session.flush()
            return TreasuryLiquidityRefresh(
                usdt_balance_base_units=evidence.usdt_balance_base_units,
                trx_balance_sun=evidence.trx_balance_sun,
                funding_events=tuple(funding_events),
            )

    @staticmethod
    def _validate_provider_evidence(
        evidence: TronTreasuryLiquidityEvidence,
        treasury_address: str,
    ) -> None:
        if not isinstance(evidence, TronTreasuryLiquidityEvidence):
            raise TreasuryLiquidityError(
                "Authoritative TRON liquidity provider returned invalid evidence"
            )
        if (
            not isinstance(evidence.network_key, str)
            or not isinstance(evidence.treasury_address, str)
            or not isinstance(evidence.contract_address, str)
            or evidence.network_key != TRON_MAINNET_NETWORK_KEY
            or evidence.treasury_address != treasury_address
            or evidence.contract_address != TRON_MAINNET_USDT_CONTRACT
            or evidence.token_decimals != TRON_MAINNET_USDT_DECIMALS
            or type(evidence.usdt_balance_base_units) is not int
            or evidence.usdt_balance_base_units < 0
            or type(evidence.trx_balance_sun) is not int
            or evidence.trx_balance_sun < 0
            or type(evidence.solidified_block_number) is not int
            or evidence.solidified_block_number < 0
            or not isinstance(evidence.solidified_block_id, str)
            or _BLOCK_ID.fullmatch(evidence.solidified_block_id) is None
            or not isinstance(evidence.primary_provider_id, str)
            or not evidence.primary_provider_id.strip()
            or not isinstance(evidence.secondary_provider_id, str)
            or not evidence.secondary_provider_id.strip()
            or evidence.primary_provider_id == evidence.secondary_provider_id
            or not isinstance(evidence.observed_at, datetime)
            or evidence.observed_at.tzinfo is None
            or evidence.observed_at.utcoffset() is None
        ):
            raise TreasuryLiquidityError(
                "Authoritative TRON liquidity provider returned invalid evidence"
            )

    @staticmethod
    def _evidence_hash(evidence: TronTreasuryLiquidityEvidence) -> str:
        payload = {
            "network_key": evidence.network_key,
            "treasury_address": evidence.treasury_address,
            "contract_address": evidence.contract_address,
            "token_decimals": evidence.token_decimals,
            "usdt_balance_base_units": evidence.usdt_balance_base_units,
            "trx_balance_sun": evidence.trx_balance_sun,
            "solidified_block_number": evidence.solidified_block_number,
            "solidified_block_id": evidence.solidified_block_id.lower(),
            "primary_provider_id": evidence.primary_provider_id,
            "secondary_provider_id": evidence.secondary_provider_id,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()

    async def _record_balance(
        self,
        *,
        treasury_account: TreasuryAccount,
        network: SupportedNetwork,
        token: SupportedToken,
        amount_base_units: int,
        block_number: int,
        block_id: str,
        evidence_hash: str,
        observed_at: datetime,
    ) -> tuple[
        TreasuryLiquidityPosition,
        int,
        TreasuryLiquidityEvent | None,
    ]:
        position = await self.session.scalar(
            select(TreasuryLiquidityPosition)
            .where(
                TreasuryLiquidityPosition.treasury_account_id == treasury_account.id
            )
            .with_for_update()
        )
        previous_balance = (
            int(Decimal(str(position.verified_balance_base_units)))
            if position is not None
            else 0
        )
        if position is not None:
            if (
                position.network_id != network.id
                or position.asset_token_id != token.id
            ):
                raise TreasuryLiquidityError(
                    "Persisted Treasury liquidity has a different network or asset identity"
                )
            if block_number < position.observed_block_number:
                raise TreasuryLiquidityError(
                    "TRON liquidity evidence is older than the persisted position"
                )
            if (
                block_number == position.observed_block_number
                and (
                    block_id != position.observed_block_id
                    or amount_base_units != previous_balance
                )
            ):
                raise TreasuryLiquidityError(
                    "Provider evidence conflicts with the persisted solidified balance"
                )
            position.verified_balance_base_units = Decimal(amount_base_units)
            position.observed_block_number = block_number
            position.observed_block_id = block_id.lower()
            position.evidence_hash = evidence_hash
            position.verified_at = observed_at
            position.requires_refresh = False
        else:
            position = TreasuryLiquidityPosition(
                id=uuid4(),
                treasury_account_id=treasury_account.id,
                network_id=network.id,
                asset_token_id=token.id,
                verified_balance_base_units=Decimal(amount_base_units),
                observed_block_number=block_number,
                observed_block_id=block_id.lower(),
                evidence_hash=evidence_hash,
                verified_at=observed_at,
                requires_refresh=False,
            )
            self.session.add(position)
            await self.session.flush()

        balance_event = await self.session.scalar(
            select(TreasuryLiquidityEvent).where(
                TreasuryLiquidityEvent.position_id == position.id,
                TreasuryLiquidityEvent.event_type == "balance_verified",
                TreasuryLiquidityEvent.observed_block_number == block_number,
            )
        )
        if balance_event is None:
            self.session.add(
                TreasuryLiquidityEvent(
                    id=uuid4(),
                    position_id=position.id,
                    event_type="balance_verified",
                    observed_block_number=block_number,
                    observed_block_id=block_id.lower(),
                    evidence_hash=evidence_hash,
                )
            )
        elif (
            balance_event.observed_block_id != block_id.lower()
            or balance_event.evidence_hash != evidence_hash
        ):
            raise TreasuryLiquidityError(
                "A different liquidity evidence record already exists at this block"
            )

        delta = amount_base_units - previous_balance
        if not delta:
            return position, delta, None
        event_type = "prefunded" if previous_balance == 0 else "balance_adjustment"
        funding_event = await self.session.scalar(
            select(TreasuryLiquidityEvent).where(
                TreasuryLiquidityEvent.position_id == position.id,
                TreasuryLiquidityEvent.event_type == event_type,
                TreasuryLiquidityEvent.observed_block_number == block_number,
            )
        )
        if funding_event is None:
            funding_event = TreasuryLiquidityEvent(
                id=uuid4(),
                position_id=position.id,
                event_type=event_type,
                amount_base_units=Decimal(abs(delta)),
                direction="in" if delta > 0 else "out",
                observed_block_number=block_number,
                observed_block_id=block_id.lower(),
                evidence_hash=evidence_hash,
            )
            self.session.add(funding_event)
        elif (
            int(Decimal(str(funding_event.amount_base_units or 0))) != abs(delta)
            or funding_event.direction != ("in" if delta > 0 else "out")
            or funding_event.evidence_hash != evidence_hash
        ):
            raise TreasuryLiquidityError(
                "A different Treasury balance adjustment already exists at this block"
            )
        return position, delta, funding_event

    async def available_base_units(
        self,
        *,
        treasury_account_id: UUID,
        lock: bool = False,
    ) -> int:
        statement = select(TreasuryLiquidityPosition).where(
            TreasuryLiquidityPosition.treasury_account_id == treasury_account_id
        )
        if lock:
            statement = statement.with_for_update()
        position = await self.session.scalar(statement)
        if position is None:
            raise TreasuryLiquidityError("No verified TRON Treasury liquidity is recorded")
        if (
            position.requires_refresh
            or position.verified_at.tzinfo is None
            or datetime.now(UTC) - position.verified_at.astimezone(UTC)
            > _MAX_OBSERVATION_AGE
        ):
            raise TreasuryLiquidityError("Verified TRON Treasury liquidity must be refreshed")
        treasury = await self.session.get(TreasuryAccount, treasury_account_id)
        if treasury is None:
            raise TreasuryLiquidityError("Treasury liquidity owner is missing")
        network = await self.session.get(SupportedNetwork, treasury.network_id)
        token = await self.session.get(SupportedToken, treasury.asset_token_id)
        if network is None or token is None or token.contract_address is None:
            raise TreasuryLiquidityError("Treasury liquidity asset identity is missing")
        try:
            validate_mainnet_usdt_asset_identity(
                network_key=network.key,
                network_family=network.network_family,
                chain_id=network.chain_id,
                is_testnet=network.is_testnet,
                token_symbol=token.symbol,
                token_kind=token.kind.value,
                token_contract_address=token.contract_address,
                token_decimals=token.decimals,
            )
        except ValueError as exc:
            raise TreasuryLiquidityError(
                "Treasury liquidity position is not TRON Mainnet USDT"
            ) from exc
        if (
            treasury.status != "active"
            or position.network_id != treasury.network_id
            or position.asset_token_id != treasury.asset_token_id
        ):
            raise TreasuryLiquidityError(
                "Treasury liquidity position has a mismatched account identity"
            )
        reserved = await self.session.scalar(
            select(func.coalesce(func.sum(TreasuryLiquidityReservation.amount_base_units), 0))
            .where(
                TreasuryLiquidityReservation.treasury_account_id
                == treasury_account_id,
                TreasuryLiquidityReservation.status == "reserved",
            )
        )
        available = int(Decimal(str(position.verified_balance_base_units))) - int(
            Decimal(str(reserved or 0))
        )
        if available < 0:
            raise TreasuryLiquidityError(
                "Treasury liquidity reservations exceed the verified balance"
            )
        return available

    async def reserve_payout(
        self,
        *,
        execution_id: UUID,
        treasury_account_id: UUID,
        network_id: int,
        asset_token_id: int,
        amount_base_units: int,
    ) -> TreasuryLiquidityReservation:
        if type(amount_base_units) is not int or amount_base_units <= 0:
            raise ValueError("Treasury reservation must use positive integer base units")
        async with self.session.begin_nested():
            treasury = await self.session.scalar(
                select(TreasuryAccount)
                .where(TreasuryAccount.id == treasury_account_id)
                .with_for_update()
            )
            if (
                treasury is None
                or treasury.network_id != network_id
                or treasury.asset_token_id != asset_token_id
            ):
                raise TreasuryLiquidityError("Treasury reservation asset identity changed")
            existing = await self.session.scalar(
                select(TreasuryLiquidityReservation)
                .where(TreasuryLiquidityReservation.execution_id == execution_id)
                .with_for_update()
            )
            if existing is not None:
                if (
                    existing.treasury_account_id != treasury_account_id
                    or existing.network_id != network_id
                    or existing.asset_token_id != asset_token_id
                    or int(Decimal(str(existing.amount_base_units))) != amount_base_units
                    or existing.status != "reserved"
                ):
                    raise TreasuryLiquidityError(
                        "Treasury payout already has a conflicting liquidity reservation"
                    )
                return existing
            available = await self.available_base_units(
                treasury_account_id=treasury_account_id,
                lock=True,
            )
            if amount_base_units > available:
                raise TreasuryLiquidityError(
                    "Insufficient verified TRON Treasury liquidity"
                )
            position = await self.session.scalar(
                select(TreasuryLiquidityPosition)
                .where(
                    TreasuryLiquidityPosition.treasury_account_id
                    == treasury_account_id
                )
                .with_for_update()
            )
            if position is None:
                raise TreasuryLiquidityError("Verified Treasury position disappeared")
            reservation = TreasuryLiquidityReservation(
                id=uuid4(),
                execution_id=execution_id,
                treasury_account_id=treasury_account_id,
                network_id=network_id,
                asset_token_id=asset_token_id,
                amount_base_units=Decimal(amount_base_units),
                status="reserved",
            )
            self.session.add(reservation)
            self.session.add(
                TreasuryLiquidityEvent(
                    id=uuid4(),
                    position_id=position.id,
                    execution_id=execution_id,
                    event_type="reserved",
                    amount_base_units=Decimal(amount_base_units),
                )
            )
            await self.session.flush()
            return reservation

    async def require_reserved(
        self,
        *,
        execution_id: UUID,
        treasury_account_id: UUID,
        network_id: int,
        asset_token_id: int,
        amount_base_units: int,
        lock: bool = False,
    ) -> TreasuryLiquidityReservation:
        statement = select(TreasuryLiquidityReservation).where(
            TreasuryLiquidityReservation.execution_id == execution_id
        )
        if lock:
            statement = statement.with_for_update()
        reservation = await self.session.scalar(statement)
        if (
            reservation is None
            or reservation.status != "reserved"
            or reservation.treasury_account_id != treasury_account_id
            or reservation.network_id != network_id
            or reservation.asset_token_id != asset_token_id
            or int(Decimal(str(reservation.amount_base_units))) != amount_base_units
        ):
            raise TreasuryLiquidityError(
                "Treasury payout lacks its exact verified-liquidity reservation"
            )
        return reservation

    async def reserve_trx_network_fee(
        self,
        *,
        execution_id: UUID,
        usdt_treasury_account_id: UUID,
    ) -> TreasuryTrxFeeReservation:
        reserve_sun = get_settings().tron_withdrawal_max_fee_sun
        if type(reserve_sun) is not int or reserve_sun <= 0:
            raise TreasuryLiquidityError(
                "A positive configured TRX fee reserve is required for approval"
            )
        async with self.session.begin_nested():
            usdt_account = await self.session.scalar(
                select(TreasuryAccount)
                .where(TreasuryAccount.id == usdt_treasury_account_id)
                .with_for_update()
            )
            if usdt_account is None or usdt_account.status != "active":
                raise TreasuryLiquidityError(
                    "Active USDT Treasury identity is required for TRX fee reservation"
                )
            network = await self.session.get(SupportedNetwork, usdt_account.network_id)
            trx_token = await self.session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == usdt_account.network_id,
                    SupportedToken.symbol == "TRX",
                )
            )
            if (
                network is None
                or network.key != TRON_MAINNET_NETWORK_KEY
                or trx_token is None
                or trx_token.kind.value != "native"
                or trx_token.decimals != 6
            ):
                raise TreasuryLiquidityError(
                    "TRON Mainnet native TRX asset metadata is unavailable"
                )
            trx_account = await self.session.scalar(
                select(TreasuryAccount)
                .where(
                    TreasuryAccount.network_id == network.id,
                    TreasuryAccount.asset_token_id == trx_token.id,
                )
                .with_for_update()
            )
            if (
                trx_account is None
                or trx_account.status != "active"
                or trx_account.address != usdt_account.address
            ):
                raise TreasuryLiquidityError(
                    "TRX Treasury account does not match the approved USDT wallet"
                )
            existing = await self.session.scalar(
                select(TreasuryTrxFeeReservation)
                .where(TreasuryTrxFeeReservation.execution_id == execution_id)
                .with_for_update()
            )
            if existing is not None:
                if (
                    existing.treasury_account_id != trx_account.id
                    or existing.reserved_amount_sun != reserve_sun
                    or existing.status != "reserved"
                ):
                    raise TreasuryLiquidityError(
                        "Treasury payout has a conflicting TRX fee reservation"
                    )
                return existing
            position = await self.session.scalar(
                select(TreasuryLiquidityPosition)
                .where(
                    TreasuryLiquidityPosition.treasury_account_id == trx_account.id
                )
                .with_for_update()
            )
            now = datetime.now(UTC)
            if (
                position is None
                or position.requires_refresh
                or position.network_id != network.id
                or position.asset_token_id != trx_token.id
                or position.verified_at.tzinfo is None
                or now - position.verified_at.astimezone(UTC) > _MAX_OBSERVATION_AGE
                or position.verified_at.astimezone(UTC) > now + timedelta(seconds=30)
            ):
                raise TreasuryLiquidityError(
                    "Fresh verified TRX balance evidence is required for approval"
                )
            reserved = await self.session.scalar(
                select(
                    func.coalesce(
                        func.sum(TreasuryTrxFeeReservation.reserved_amount_sun), 0
                    )
                ).where(
                    TreasuryTrxFeeReservation.treasury_account_id == trx_account.id,
                    TreasuryTrxFeeReservation.status == "reserved",
                )
            )
            available_sun = (
                int(Decimal(str(position.verified_balance_base_units)))
                - int(reserved or 0)
            )
            if reserve_sun > available_sun:
                raise TreasuryLiquidityError(
                    "Insufficient verified TRX balance after fee reservations"
                )
            evidence_hash = hashlib.sha256(
                (
                    f"{position.id}:{position.evidence_hash}:"
                    f"{position.observed_block_id}:{reserve_sun}"
                ).encode()
            ).hexdigest()
            reservation = TreasuryTrxFeeReservation(
                id=uuid4(),
                execution_id=execution_id,
                treasury_account_id=trx_account.id,
                network_id=network.id,
                asset_token_id=trx_token.id,
                position_id=position.id,
                reserved_amount_sun=reserve_sun,
                status="reserved",
                evidence_hash=evidence_hash,
            )
            self.session.add(reservation)
            self.session.add(
                TreasuryLiquidityEvent(
                    id=uuid4(),
                    position_id=position.id,
                    execution_id=execution_id,
                    event_type="reserved",
                    amount_base_units=Decimal(reserve_sun),
                    evidence_hash=evidence_hash,
                )
            )
            await self.session.flush()
            return reservation

    async def release_trx_network_fee(self, *, execution_id: UUID) -> None:
        async with self.session.begin_nested():
            reservation = await self.session.scalar(
                select(TreasuryTrxFeeReservation)
                .where(TreasuryTrxFeeReservation.execution_id == execution_id)
                .with_for_update()
            )
            if reservation is None or reservation.status == "released":
                return
            if reservation.status != "reserved":
                raise TreasuryLiquidityError(
                    "Settled TRX network-fee reserve cannot be released"
                )
            reservation.status = "released"
            reservation.released_at = datetime.now(UTC)
            self.session.add(
                TreasuryLiquidityEvent(
                    id=uuid4(),
                    position_id=reservation.position_id,
                    execution_id=execution_id,
                    event_type="released",
                    amount_base_units=Decimal(reservation.reserved_amount_sun),
                    evidence_hash=reservation.evidence_hash,
                )
            )
            await self.session.flush()

    async def settle_trx_network_fee(
        self,
        *,
        execution_id: UUID,
        actual_fee_sun: int,
        evidence_hash: str,
    ) -> TreasuryTrxFeeReservation:
        if (
            type(actual_fee_sun) is not int
            or actual_fee_sun < 0
            or _EVIDENCE_HASH.fullmatch(evidence_hash) is None
        ):
            raise TreasuryLiquidityError("Actual TRX fee evidence is malformed")
        async with self.session.begin_nested():
            reservation = await self.session.scalar(
                select(TreasuryTrxFeeReservation)
                .where(TreasuryTrxFeeReservation.execution_id == execution_id)
                .with_for_update()
            )
            if reservation is None:
                raise TreasuryLiquidityError("Treasury TRX fee reservation is missing")
            if reservation.status == "settled":
                if (
                    reservation.actual_fee_sun != actual_fee_sun
                    or reservation.settlement_evidence_hash != evidence_hash
                ):
                    raise TreasuryLiquidityError(
                        "Treasury actual TRX fee evidence conflicts with settlement"
                    )
                return reservation
            if (
                reservation.status != "reserved"
                or actual_fee_sun > reservation.reserved_amount_sun
            ):
                raise TreasuryLiquidityError(
                    "Actual TRX fee exceeds or lacks its reserved fee ceiling"
                )
            position = await self.session.scalar(
                select(TreasuryLiquidityPosition)
                .where(TreasuryLiquidityPosition.id == reservation.position_id)
                .with_for_update()
            )
            if position is None:
                raise TreasuryLiquidityError("Reserved TRX liquidity position disappeared")
            reservation.status = "settled"
            reservation.actual_fee_sun = actual_fee_sun
            reservation.settlement_evidence_hash = evidence_hash
            reservation.settled_at = datetime.now(UTC)
            position.requires_refresh = True
            self.session.add(
                TreasuryLiquidityEvent(
                    id=uuid4(),
                    position_id=position.id,
                    execution_id=execution_id,
                    event_type="network_fee",
                    amount_base_units=Decimal(actual_fee_sun) if actual_fee_sun else None,
                    direction="out" if actual_fee_sun else None,
                    evidence_hash=evidence_hash,
                )
            )
            await self.session.flush()
            return reservation

    async def release_payout(self, *, execution_id: UUID) -> None:
        async with self.session.begin_nested():
            reservation = await self.session.scalar(
                select(TreasuryLiquidityReservation)
                .where(TreasuryLiquidityReservation.execution_id == execution_id)
                .with_for_update()
            )
            if reservation is None or reservation.status == "released":
                return
            if reservation.status != "reserved":
                raise TreasuryLiquidityError("Settled Treasury liquidity cannot be released")
            position = await self.session.scalar(
                select(TreasuryLiquidityPosition)
                .where(
                    TreasuryLiquidityPosition.treasury_account_id
                    == reservation.treasury_account_id
                )
                .with_for_update()
            )
            if position is None:
                raise TreasuryLiquidityError("Treasury liquidity position disappeared")
            reservation.status = "released"
            reservation.released_at = datetime.now(UTC)
            self.session.add(
                TreasuryLiquidityEvent(
                    id=uuid4(),
                    position_id=position.id,
                    execution_id=execution_id,
                    event_type="released",
                    amount_base_units=Decimal(str(reservation.amount_base_units)),
                )
            )
            await self.session.flush()

    async def settle_payout(
        self,
        *,
        execution_id: UUID,
        amount_base_units: int,
        block_number: int,
        block_id: str,
        evidence_hash: str,
    ) -> TreasuryLiquidityPosition:
        if (
            type(block_number) is not int
            or block_number < 0
            or _EVIDENCE_HASH.fullmatch(block_id) is None
            or _EVIDENCE_HASH.fullmatch(evidence_hash) is None
        ):
            raise TreasuryLiquidityError("Treasury payout settlement evidence is malformed")
        async with self.session.begin_nested():
            reservation = await self.session.scalar(
                select(TreasuryLiquidityReservation)
                .where(TreasuryLiquidityReservation.execution_id == execution_id)
                .with_for_update()
            )
            if reservation is None:
                raise TreasuryLiquidityError("Treasury payout has no liquidity reservation")
            if reservation.status == "settled":
                settlement_event = await self.session.scalar(
                    select(TreasuryLiquidityEvent).where(
                        TreasuryLiquidityEvent.execution_id == execution_id,
                        TreasuryLiquidityEvent.event_type == "settled",
                    )
                )
                position = await self.session.scalar(
                    select(TreasuryLiquidityPosition).where(
                        TreasuryLiquidityPosition.treasury_account_id
                        == reservation.treasury_account_id
                    )
                )
                if (
                    position is not None
                    and settlement_event is not None
                    and int(Decimal(str(reservation.amount_base_units)))
                    == amount_base_units
                    and int(Decimal(str(settlement_event.amount_base_units or 0)))
                    == amount_base_units
                    and settlement_event.observed_block_number == block_number
                    and settlement_event.observed_block_id == block_id
                    and settlement_event.evidence_hash == evidence_hash
                ):
                    return position
                raise TreasuryLiquidityError("Treasury payout settlement is immutable")
            if (
                reservation.status != "reserved"
                or int(Decimal(str(reservation.amount_base_units))) != amount_base_units
            ):
                raise TreasuryLiquidityError(
                    "Treasury payout settlement does not match its reservation"
                )
            position = await self.session.scalar(
                select(TreasuryLiquidityPosition)
                .where(
                    TreasuryLiquidityPosition.treasury_account_id
                    == reservation.treasury_account_id
                )
                .with_for_update()
            )
            if (
                position is None
                or int(Decimal(str(position.verified_balance_base_units))) < amount_base_units
            ):
                raise TreasuryLiquidityError(
                    "Treasury payout exceeds the recorded liquidity position"
                )
            position.verified_balance_base_units = Decimal(
                int(Decimal(str(position.verified_balance_base_units)))
                - amount_base_units
            )
            position.requires_refresh = True
            reservation.status = "settled"
            reservation.settled_at = datetime.now(UTC)
            self.session.add(
                TreasuryLiquidityEvent(
                    id=uuid4(),
                    position_id=position.id,
                    execution_id=execution_id,
                    event_type="settled",
                    amount_base_units=Decimal(amount_base_units),
                    direction="out",
                    observed_block_number=block_number,
                    observed_block_id=block_id,
                    evidence_hash=evidence_hash,
                )
            )
            await self.session.flush()
            return position

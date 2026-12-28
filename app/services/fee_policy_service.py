"""Persistent, audited fee rules for explicitly compatible quote routes."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.models import (
    FeeRule,
    FeeRuleAuditEvent,
    SupportedNetwork,
    SupportedToken,
)

MAX_SERVICE_FEE_PERCENT = Decimal("2")
MAX_SERVICE_FEE_USD = Decimal("25")
LEGACY_PLATFORM_FEE_USDT = Decimal("20")
USD_QUANTUM = Decimal("0.000000000000000001")
PERCENT_QUANTUM = Decimal("0.000001")


class FeeRuleConflict(RuntimeError):
    """A fee rule conflicts with an existing route or concurrent edit."""


class FeeRuleIntegrityError(RuntimeError):
    """A persisted fee rule no longer satisfies the configured safety policy."""


@dataclass(frozen=True)
class QuoteFeePolicy:
    service_fee_usd: Decimal
    snapshot: dict[str, object]
    legacy_fee_amount_usdt: Decimal | None = None


def _decimal_value(value: Decimal | str | int, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{field} must be a decimal value") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _canonical(value: Decimal) -> str:
    return format(value, "f")


def validate_fee_configuration(
    *,
    percentage_rate: Decimal | str | int,
    fixed_service_fee_usd: Decimal | str | int,
    minimum_service_fee_usd: Decimal | str | int,
    maximum_service_fee_usd: Decimal | str | int,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    percentage = _decimal_value(percentage_rate, "Percentage rate")
    fixed = _decimal_value(fixed_service_fee_usd, "Fixed service fee")
    minimum = _decimal_value(minimum_service_fee_usd, "Minimum service fee")
    maximum = _decimal_value(maximum_service_fee_usd, "Maximum service fee")
    if percentage < 0 or percentage > MAX_SERVICE_FEE_PERCENT:
        raise ValueError("Percentage rate must be between 0 and 2 percent")
    if percentage != percentage.quantize(PERCENT_QUANTUM):
        raise ValueError("Percentage rate supports at most 6 decimal places")
    for label, amount in (
        ("Fixed service fee", fixed),
        ("Minimum service fee", minimum),
        ("Maximum service fee", maximum),
    ):
        if amount < 0 or amount > MAX_SERVICE_FEE_USD:
            raise ValueError(f"{label} must be between 0 and 25 USD")
        if amount != amount.quantize(USD_QUANTUM):
            raise ValueError(f"{label} supports at most 18 decimal places")
    if fixed > maximum or minimum > maximum:
        raise ValueError(
            "Fixed and minimum service fees cannot exceed the maximum service fee"
        )
    return percentage, fixed, minimum, maximum


def calculate_service_fee_usd(
    *,
    amount_usd: Decimal,
    percentage_rate: Decimal,
    fixed_service_fee_usd: Decimal,
    minimum_service_fee_usd: Decimal,
    maximum_service_fee_usd: Decimal,
    enabled: bool = True,
) -> Decimal:
    amount = _decimal_value(amount_usd, "Transfer USD value")
    if amount <= 0:
        raise ValueError("Transfer USD value must be positive")
    percentage, fixed, minimum, maximum = validate_fee_configuration(
        percentage_rate=percentage_rate,
        fixed_service_fee_usd=fixed_service_fee_usd,
        minimum_service_fee_usd=minimum_service_fee_usd,
        maximum_service_fee_usd=maximum_service_fee_usd,
    )
    if not enabled:
        return Decimal("0")
    with localcontext() as context:
        context.prec = 50
        calculated = amount * percentage / Decimal("100") + fixed
        bounded = min(max(calculated, minimum), maximum)
    return bounded.quantize(USD_QUANTUM, rounding=ROUND_HALF_UP)


class FeePolicyService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def quote_policy(
        self,
        *,
        network_id: int,
        asset_token_id: int,
        asset_symbol: str,
        transaction_type: str,
        amount_usd: Decimal,
    ) -> QuoteFeePolicy:
        if transaction_type != "withdrawal" or asset_symbol.upper() == "USDT":
            return self._legacy_policy(transaction_type)
        rule = await self.session.scalar(
            select(FeeRule)
            .where(
                FeeRule.network_id == network_id,
                FeeRule.asset_token_id == asset_token_id,
                FeeRule.transaction_type == transaction_type,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if rule is None:
            return self._legacy_policy(transaction_type)
        try:
            percentage, fixed, minimum, maximum = validate_fee_configuration(
                percentage_rate=Decimal(str(rule.percentage_rate)),
                fixed_service_fee_usd=Decimal(str(rule.fixed_service_fee_usd)),
                minimum_service_fee_usd=Decimal(str(rule.minimum_service_fee_usd)),
                maximum_service_fee_usd=Decimal(str(rule.maximum_service_fee_usd)),
            )
        except ValueError as exc:
            raise FeeRuleIntegrityError("Stored fee rule failed validation") from exc
        fee_usd = calculate_service_fee_usd(
            amount_usd=amount_usd,
            percentage_rate=percentage,
            fixed_service_fee_usd=fixed,
            minimum_service_fee_usd=minimum,
            maximum_service_fee_usd=maximum,
            enabled=rule.enabled,
        )
        snapshot = {
            "mode": "admin_rule",
            "rule_id": rule.id,
            "version": rule.version,
            "transaction_type": rule.transaction_type,
            "percentage_rate": _canonical(percentage),
            "fixed_service_fee_usd": _canonical(fixed),
            "minimum_service_fee_usd": _canonical(minimum),
            "maximum_service_fee_usd": _canonical(maximum),
            "enabled": rule.enabled,
            "service_fee_usd": _canonical(fee_usd),
        }
        return QuoteFeePolicy(service_fee_usd=fee_usd, snapshot=snapshot)

    async def list_compatible_routes(self, settings: Settings) -> list[dict[str, Any]]:
        has_active_usdt = (
            select(SupportedToken.id)
            .where(
                SupportedToken.network_id == SupportedNetwork.id,
                SupportedToken.symbol == "USDT",
                SupportedToken.is_active.is_(True),
            )
            .correlate(SupportedNetwork)
            .exists()
        )
        rows = (
            await self.session.execute(
                select(SupportedNetwork, SupportedToken)
                .join(
                    SupportedToken,
                    SupportedToken.network_id == SupportedNetwork.id,
                )
                .where(
                    SupportedNetwork.is_active.is_(True),
                    SupportedNetwork.is_testnet == settings.is_testnet,
                    SupportedToken.is_active.is_(True),
                    SupportedToken.symbol != "USDT",
                    has_active_usdt,
                )
                .order_by(SupportedNetwork.name, SupportedToken.symbol)
            )
        ).all()
        return [
            {
                "network_id": network.id,
                "network": network.name,
                "network_key": network.key,
                "asset_token_id": token.id,
                "asset": token.symbol.upper(),
                "transaction_types": ["withdrawal"],
            }
            for network, token in rows
        ]

    async def list_rules(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(FeeRule, SupportedNetwork, SupportedToken)
                .join(
                    SupportedNetwork,
                    SupportedNetwork.id == FeeRule.network_id,
                )
                .join(
                    SupportedToken,
                    (SupportedToken.id == FeeRule.asset_token_id)
                    & (SupportedToken.network_id == FeeRule.network_id),
                )
                .order_by(SupportedNetwork.name, SupportedToken.symbol)
            )
        ).all()
        return [
            self.serialize_rule(rule, network, token)
            for rule, network, token in rows
        ]

    async def list_audit_events(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(FeeRuleAuditEvent, SupportedNetwork, SupportedToken)
                .join(
                    SupportedNetwork,
                    SupportedNetwork.id == FeeRuleAuditEvent.network_id,
                )
                .join(
                    SupportedToken,
                    (SupportedToken.id == FeeRuleAuditEvent.asset_token_id)
                    & (SupportedToken.network_id == FeeRuleAuditEvent.network_id),
                )
                .order_by(FeeRuleAuditEvent.created_at.desc())
                .limit(limit)
            )
        ).all()
        return [
            {
                "id": event.id,
                "rule_id": event.fee_rule_id,
                "network": network.name,
                "asset": token.symbol.upper(),
                "transaction_type": event.transaction_type,
                "admin_telegram_id": event.admin_telegram_id,
                "action": event.action,
                "old_configuration": event.old_configuration,
                "new_configuration": event.new_configuration,
                "reason": event.reason,
                "created_at": event.created_at.isoformat(),
            }
            for event, network, token in rows
        ]

    async def create_rule(
        self,
        *,
        settings: Settings,
        network_id: int,
        asset_token_id: int,
        transaction_type: str,
        percentage_rate: Decimal,
        fixed_service_fee_usd: Decimal,
        minimum_service_fee_usd: Decimal,
        maximum_service_fee_usd: Decimal,
        enabled: bool,
        admin_telegram_id: int,
        reason: str | None,
    ) -> FeeRule:
        config = validate_fee_configuration(
            percentage_rate=percentage_rate,
            fixed_service_fee_usd=fixed_service_fee_usd,
            minimum_service_fee_usd=minimum_service_fee_usd,
            maximum_service_fee_usd=maximum_service_fee_usd,
        )
        network, token = await self._validate_route(
            settings,
            network_id=network_id,
            asset_token_id=asset_token_id,
            transaction_type=transaction_type,
        )
        rule = FeeRule(
            network_id=network.id,
            asset_token_id=token.id,
            transaction_type=transaction_type,
            percentage_rate=config[0],
            fixed_service_fee_usd=config[1],
            minimum_service_fee_usd=config[2],
            maximum_service_fee_usd=config[3],
            enabled=enabled,
            version=1,
            updated_by=admin_telegram_id,
        )
        self.session.add(rule)
        try:
            await self.session.flush()
            self.session.add(
                self._audit_event(
                    rule=rule,
                    admin_telegram_id=admin_telegram_id,
                    action="created",
                    old_configuration=None,
                    reason=reason,
                )
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise FeeRuleConflict("A fee rule already exists for this route") from exc
        return rule

    async def update_rule(
        self,
        *,
        rule_id: int,
        percentage_rate: Decimal,
        fixed_service_fee_usd: Decimal,
        minimum_service_fee_usd: Decimal,
        maximum_service_fee_usd: Decimal,
        enabled: bool,
        admin_telegram_id: int,
        reason: str | None,
    ) -> FeeRule | None:
        rule = await self.session.scalar(
            select(FeeRule)
            .where(FeeRule.id == rule_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if rule is None:
            return None
        config = validate_fee_configuration(
            percentage_rate=percentage_rate,
            fixed_service_fee_usd=fixed_service_fee_usd,
            minimum_service_fee_usd=minimum_service_fee_usd,
            maximum_service_fee_usd=maximum_service_fee_usd,
        )
        old_configuration = self._rule_configuration(rule)
        (
            rule.percentage_rate,
            rule.fixed_service_fee_usd,
            rule.minimum_service_fee_usd,
            rule.maximum_service_fee_usd,
        ) = config
        rule.enabled = enabled
        rule.version += 1
        rule.updated_by = admin_telegram_id
        self.session.add(
            self._audit_event(
                rule=rule,
                admin_telegram_id=admin_telegram_id,
                action="updated",
                old_configuration=old_configuration,
                reason=reason,
            )
        )
        await self.session.commit()
        return rule

    async def deactivate_rule(
        self,
        *,
        rule_id: int,
        admin_telegram_id: int,
        reason: str | None,
    ) -> FeeRule | None:
        rule = await self.session.scalar(
            select(FeeRule)
            .where(FeeRule.id == rule_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if rule is None:
            return None
        old_configuration = self._rule_configuration(rule)
        rule.enabled = False
        rule.version += 1
        rule.updated_by = admin_telegram_id
        self.session.add(
            self._audit_event(
                rule=rule,
                admin_telegram_id=admin_telegram_id,
                action="deactivated",
                old_configuration=old_configuration,
                reason=reason,
            )
        )
        await self.session.commit()
        return rule

    async def _validate_route(
        self,
        settings: Settings,
        *,
        network_id: int,
        asset_token_id: int,
        transaction_type: str,
    ) -> tuple[SupportedNetwork, SupportedToken]:
        if transaction_type != "withdrawal":
            raise ValueError(
                "Administrator fees are supported only for compatible withdrawal quotes"
            )
        result = await self.session.execute(
            select(SupportedNetwork, SupportedToken)
            .join(
                SupportedToken,
                SupportedToken.network_id == SupportedNetwork.id,
            )
            .where(
                SupportedNetwork.id == network_id,
                SupportedToken.id == asset_token_id,
            )
        )
        route = result.first()
        if route is None:
            raise ValueError("Unknown asset/network route")
        network, token = route
        if (
            not network.is_active
            or network.is_testnet != settings.is_testnet
            or not token.is_active
            or token.symbol.upper() == "USDT"
        ):
            raise ValueError(
                "Fee rules are limited to active non-USDT withdrawal quote routes"
            )
        fee_token_id = await self.session.scalar(
            select(SupportedToken.id).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
                SupportedToken.is_active.is_(True),
            )
        )
        if fee_token_id is None:
            raise ValueError("An active USDT service-fee asset is required on this network")
        return network, token

    @classmethod
    def serialize_rule(
        cls,
        rule: FeeRule,
        network: SupportedNetwork,
        token: SupportedToken,
    ) -> dict[str, Any]:
        return {
            "id": rule.id,
            "network_id": rule.network_id,
            "network": network.name,
            "network_key": network.key,
            "asset_token_id": rule.asset_token_id,
            "asset": token.symbol.upper(),
            "transaction_type": rule.transaction_type,
            "percentage_rate": _canonical(Decimal(str(rule.percentage_rate))),
            "fixed_service_fee_usd": _canonical(
                Decimal(str(rule.fixed_service_fee_usd))
            ),
            "minimum_service_fee_usd": _canonical(
                Decimal(str(rule.minimum_service_fee_usd))
            ),
            "maximum_service_fee_usd": _canonical(
                Decimal(str(rule.maximum_service_fee_usd))
            ),
            "enabled": rule.enabled,
            "version": rule.version,
            "updated_by": rule.updated_by,
            "updated_at": rule.updated_at.isoformat(),
        }

    @staticmethod
    def _rule_configuration(rule: FeeRule) -> dict[str, object]:
        return {
            "percentage_rate": _canonical(Decimal(str(rule.percentage_rate))),
            "fixed_service_fee_usd": _canonical(
                Decimal(str(rule.fixed_service_fee_usd))
            ),
            "minimum_service_fee_usd": _canonical(
                Decimal(str(rule.minimum_service_fee_usd))
            ),
            "maximum_service_fee_usd": _canonical(
                Decimal(str(rule.maximum_service_fee_usd))
            ),
            "enabled": rule.enabled,
            "version": rule.version,
        }

    @classmethod
    def _audit_event(
        cls,
        *,
        rule: FeeRule,
        admin_telegram_id: int,
        action: str,
        old_configuration: dict[str, object] | None,
        reason: str | None,
    ) -> FeeRuleAuditEvent:
        return FeeRuleAuditEvent(
            fee_rule_id=rule.id,
            network_id=rule.network_id,
            asset_token_id=rule.asset_token_id,
            transaction_type=rule.transaction_type,
            admin_telegram_id=admin_telegram_id,
            action=action,
            old_configuration=old_configuration,
            new_configuration=cls._rule_configuration(rule),
            reason=reason.strip()[:500] if reason and reason.strip() else None,
        )

    @staticmethod
    def _legacy_policy(transaction_type: str) -> QuoteFeePolicy:
        return QuoteFeePolicy(
            service_fee_usd=Decimal("0"),
            snapshot={
                "mode": "legacy_fixed_usdt",
                "rule_id": None,
                "version": 0,
                "transaction_type": transaction_type,
                "percentage_rate": "0",
                "legacy_fee_amount_usdt": _canonical(LEGACY_PLATFORM_FEE_USDT),
                "enabled": True,
            },
            legacy_fee_amount_usdt=LEGACY_PLATFORM_FEE_USDT,
        )

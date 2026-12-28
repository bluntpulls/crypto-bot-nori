"""Platform transfer fee — fixed USD amount credited to fee collector ledger."""

from __future__ import annotations

from decimal import ROUND_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import financial_execution
from app.core.config import Settings
from app.core.logging import get_logger
from app.database.enums import LedgerKind
from app.database.models import LedgerEntry, User
from app.database.repositories import NetworkRepository, UserRepository

logger = get_logger(__name__)


class FeeService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.networks = NetworkRepository(session)
        self.users = UserRepository(session)

    @property
    def fee_usd(self) -> Decimal:
        return Decimal(str(self.settings.transfer_fee_usd or 0)).quantize(Decimal("0.01"))

    def fee_in_asset(self, *, symbol: str, unit_price_usd: Decimal | None) -> Decimal:
        """Convert platform fee USD into asset units (USDT/USDC ≈ $1)."""
        fee = self.fee_usd
        if fee <= 0:
            return Decimal("0")
        sym = symbol.upper()
        if sym in {"USDT", "USDC", "USD"}:
            return fee
        price = Decimal(str(unit_price_usd or 0))
        if price <= 0:
            raise ValueError(
                f"Не удалось посчитать комиссию ${fee} в {sym} — нет цены актива"
            )
        # Round up so platform never under-collects
        raw = fee / price
        return raw.quantize(Decimal("0.000001"), rounding=ROUND_UP)

    async def collector_user(self) -> User | None:
        tid = self.settings.fee_collector_id
        if not tid:
            return None
        return await self.users.get_by_telegram_id(tid)

    async def collect(
        self,
        *,
        payer: User,
        network_key: str,
        symbol: str,
        fee_amount: Decimal,
        transfer_ref: str,
        on_chain_available: Decimal,
        check_reserved: Decimal = Decimal("0"),
        already_debited: Decimal = Decimal("0"),
        fee_usd: Decimal | None = None,
        collector_override: User | None = None,
    ) -> LedgerEntry | None:
        """Debit payer and credit collector; ``already_debited`` is the checked transfer amount."""
        financial_execution.assert_financial_execution_allowed("fee collection")
        if fee_amount <= 0:
            return None
        collector = collector_override or await self.collector_user()
        if collector is None:
            logger.warning("fee_collector_missing", fee=str(fee_amount), symbol=symbol)
            raise ValueError(
                "Комиссия включена, но не задан FEE_COLLECTOR_TELEGRAM_ID "
                "(или ADMIN_IDS). Укажи свой Telegram id в .env"
            )
        if collector.id == payer.id:
            # Don't charge yourself
            return None

        first_id, second_id = sorted((payer.id, collector.id))
        await self.session.execute(
            select(User.id)
            .where(User.id.in_([first_id, second_id]))
            .order_by(User.id)
            .with_for_update()
        )

        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Сеть не найдена")
        sym = symbol.upper()
        ref = f"fee:{transfer_ref}"
        debit = await self.session.scalar(
            select(LedgerEntry).where(
                LedgerEntry.user_id == payer.id,
                LedgerEntry.ref == ref,
                LedgerEntry.kind == LedgerKind.FEE,
            )
        )
        credit = await self.session.scalar(
            select(LedgerEntry).where(
                LedgerEntry.user_id == collector.id,
                LedgerEntry.ref == ref,
                LedgerEntry.kind == LedgerKind.FEE,
            )
        )
        if debit is not None or credit is not None:
            if (
                debit is None
                or credit is None
                or debit.counterparty_user_id != collector.id
                or credit.counterparty_user_id != payer.id
                or debit.network_id != network.id
                or credit.network_id != network.id
                or debit.asset_symbol != sym
                or credit.asset_symbol != sym
                or Decimal(str(debit.amount)) != -fee_amount
                or Decimal(str(credit.amount)) != fee_amount
            ):
                raise ValueError("Fee idempotency key is already bound to another operation")
            return debit

        from app.services.ledger_service import LedgerService

        ledger = LedgerService(self.session)
        ledger_net = await ledger.net_balance(payer.id, network.id, sym)
        free = on_chain_available + ledger_net - check_reserved
        need = already_debited + fee_amount
        if free < need:
            raise ValueError(
                f"Недостаточно средств с учётом комиссии "
                f"${self.fee_usd} ({fee_amount} {sym}). Нужно {need} {sym}, доступно {free} {sym}"
            )

        fee_usd_value = fee_usd if fee_usd is not None else self.fee_usd
        debit = LedgerEntry(
            user_id=payer.id,
            counterparty_user_id=collector.id,
            network_id=network.id,
            asset_symbol=sym,
            amount=-fee_amount,
            kind=LedgerKind.FEE,
            ref=ref,
            note=f"Комиссия сервиса ${fee_usd_value}",
        )
        credit = LedgerEntry(
            user_id=collector.id,
            counterparty_user_id=payer.id,
            network_id=network.id,
            asset_symbol=sym,
            amount=fee_amount,
            kind=LedgerKind.FEE,
            ref=ref,
            note=f"Комиссия с перевода ${fee_usd_value}",
        )
        self.session.add(debit)
        self.session.add(credit)
        await self.session.flush()
        logger.info(
            "platform_fee_collected",
            ref=ref,
            payer=payer.id,
            collector=collector.id,
            amount=str(fee_amount),
            symbol=sym,
            fee_usd=str(fee_usd_value),
        )
        return debit

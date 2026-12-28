"""Internal ledger — CryptoBot-style instant @username transfers."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import financial_execution
from app.core.logging import get_logger
from app.database.enums import LedgerKind
from app.database.models import LedgerEntry, User
from app.database.repositories import NetworkRepository

logger = get_logger(__name__)


class LedgerService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.networks = NetworkRepository(session)

    async def net_balance(self, user_id: int, network_id: int, symbol: str) -> Decimal:
        total = await self.session.scalar(
            select(func.coalesce(func.sum(LedgerEntry.amount), 0)).where(
                LedgerEntry.user_id == user_id,
                LedgerEntry.network_id == network_id,
                LedgerEntry.asset_symbol == symbol.upper(),
            )
        )
        return Decimal(str(total or 0))

    async def transfer(
        self,
        *,
        sender: User,
        recipient: User,
        network_key: str,
        symbol: str,
        amount: Decimal,
        on_chain_available: Decimal,
        check_reserved: Decimal = Decimal("0"),
        note: str | None = None,
        platform_fee: Decimal = Decimal("0"),
        fee_collector: User | None = None,
        fee_usd: Decimal | None = None,
        idempotency_key: str | None = None,
        commit: bool = True,
    ) -> tuple[LedgerEntry, LedgerEntry]:
        financial_execution.assert_financial_execution_allowed("internal ledger transfer")
        if amount <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        if sender.id == recipient.id:
            raise ValueError("Нельзя отправить себе")

        first_id, second_id = sorted((sender.id, recipient.id))
        await self.session.execute(
            select(User.id)
            .where(User.id.in_([first_id, second_id]))
            .order_by(User.id)
            .with_for_update()
        )

        ref = idempotency_key or f"xfer:{sender.id}:{recipient.id}:{secrets_ref()}"
        existing_debit = await self.session.scalar(
            select(LedgerEntry).where(
                LedgerEntry.ref == ref,
                LedgerEntry.user_id == sender.id,
            )
        )
        if existing_debit is not None:
            existing_credit = await self.session.scalar(
                select(LedgerEntry).where(
                    LedgerEntry.ref == ref,
                    LedgerEntry.user_id == recipient.id,
                )
            )
            if existing_credit is not None:
                return existing_debit, existing_credit

        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Сеть не найдена")
        sym = symbol.upper()
        fee = Decimal(str(platform_fee or 0))
        if fee < 0:
            fee = Decimal("0")

        ledger_net = await self.net_balance(sender.id, network.id, sym)
        free = on_chain_available + ledger_net - check_reserved
        total_need = amount + fee
        if free < total_need:
            extra = f" + комиссия {fee} {sym}" if fee > 0 else ""
            raise ValueError(
                f"Недостаточно средств. Нужно {total_need} {sym}{extra}. Доступно: {free} {sym}"
            )

        debit = LedgerEntry(
            user_id=sender.id,
            counterparty_user_id=recipient.id,
            network_id=network.id,
            asset_symbol=sym,
            amount=-amount,
            kind=LedgerKind.TRANSFER,
            ref=ref,
            note=(note or "")[:255] or None,
        )
        credit = LedgerEntry(
            user_id=recipient.id,
            counterparty_user_id=sender.id,
            network_id=network.id,
            asset_symbol=sym,
            amount=amount,
            kind=LedgerKind.TRANSFER,
            ref=ref,
            note=(note or "")[:255] or None,
        )
        self.session.add(debit)
        self.session.add(credit)

        if fee > 0 and fee_collector is not None and fee_collector.id != sender.id:
            fee_ref = f"fee:{ref}"
            usd_note = f"${fee_usd}" if fee_usd is not None else f"{fee} {sym}"
            self.session.add(
                LedgerEntry(
                    user_id=sender.id,
                    counterparty_user_id=fee_collector.id,
                    network_id=network.id,
                    asset_symbol=sym,
                    amount=-fee,
                    kind=LedgerKind.FEE,
                    ref=fee_ref,
                    note=f"Комиссия сервиса {usd_note}"[:255],
                )
            )
            self.session.add(
                LedgerEntry(
                    user_id=fee_collector.id,
                    counterparty_user_id=sender.id,
                    network_id=network.id,
                    asset_symbol=sym,
                    amount=fee,
                    kind=LedgerKind.FEE,
                    ref=fee_ref,
                    note=f"Комиссия с перевода {usd_note}"[:255],
                )
            )
            logger.info(
                "platform_fee_collected",
                ref=fee_ref,
                payer=sender.id,
                collector=fee_collector.id,
                amount=str(fee),
                symbol=sym,
            )

        if commit:
            await self.session.commit()
            await self.session.refresh(debit)
            await self.session.refresh(credit)
        logger.info(
            "ledger_transfer",
            ref=ref,
            from_user=sender.id,
            to_user=recipient.id,
            amount=str(amount),
            symbol=sym,
            fee=str(fee),
        )
        return debit, credit

    async def pay_invoice(
        self,
        *,
        payer: User,
        payee: User,
        network_id: int,
        symbol: str,
        amount: Decimal,
        on_chain_available: Decimal,
        check_reserved: Decimal,
        invoice_code: str,
    ) -> tuple[LedgerEntry, LedgerEntry]:
        financial_execution.assert_financial_execution_allowed("invoice ledger payment")
        if amount <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        first_id, second_id = sorted((payer.id, payee.id))
        await self.session.execute(
            select(User.id)
            .where(User.id.in_([first_id, second_id]))
            .order_by(User.id)
            .with_for_update()
        )
        ref = f"inv:{invoice_code}"
        existing_debit = await self.session.scalar(
            select(LedgerEntry).where(
                LedgerEntry.ref == ref,
                LedgerEntry.user_id == payer.id,
            )
        )
        if existing_debit is not None:
            existing_credit = await self.session.scalar(
                select(LedgerEntry).where(
                    LedgerEntry.ref == ref,
                    LedgerEntry.user_id == payee.id,
                )
            )
            if existing_credit is not None:
                return existing_debit, existing_credit
        sym = symbol.upper()
        ledger_net = await self.net_balance(payer.id, network_id, sym)
        free = on_chain_available + ledger_net - check_reserved
        if free < amount:
            raise ValueError(f"Недостаточно средств. Доступно: {free} {sym}")
        debit = LedgerEntry(
            user_id=payer.id,
            counterparty_user_id=payee.id,
            network_id=network_id,
            asset_symbol=sym,
            amount=-amount,
            kind=LedgerKind.INVOICE_PAY,
            ref=ref,
        )
        credit = LedgerEntry(
            user_id=payee.id,
            counterparty_user_id=payer.id,
            network_id=network_id,
            asset_symbol=sym,
            amount=amount,
            kind=LedgerKind.INVOICE_PAY,
            ref=ref,
        )
        self.session.add(debit)
        self.session.add(credit)
        return debit, credit


def secrets_ref() -> str:
    import secrets

    return secrets.token_hex(6)

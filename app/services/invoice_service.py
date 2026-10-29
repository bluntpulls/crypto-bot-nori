"""CryptoBot / xRocket-style payment invoices."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.database.enums import InvoiceStatus
from app.database.models import PaymentInvoice, User
from app.database.repositories import NetworkRepository
from app.services.balance_service import BalanceService
from app.services.check_service import CheckService
from app.services.ledger_service import LedgerService
from app.services.wallet_service import WalletService

logger = get_logger(__name__)


def _code() -> str:
    return secrets.token_urlsafe(10).replace("-", "").replace("_", "")[:12].upper()


class InvoiceService:
    def __init__(
        self,
        session: AsyncSession,
        wallets: WalletService,
        balances: BalanceService,
        checks: CheckService | None = None,
    ) -> None:
        self.session = session
        self.wallets = wallets
        self.balances = balances
        self.checks = checks
        self.networks = NetworkRepository(session)
        self.ledger = LedgerService(session)

    async def create(
        self,
        *,
        user: User,
        network_key: str,
        symbol: str,
        amount: Decimal,
        note: str | None = None,
        expires_at: datetime | None = None,
    ) -> PaymentInvoice:
        if amount <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Сеть не найдена")
        token = await self.networks.get_token(network.id, symbol)
        if token is None:
            raise ValueError("Актив не найден")
        inv = PaymentInvoice(
            code=_code(),
            creator_user_id=user.id,
            network_id=network.id,
            token_id=token.id,
            asset_symbol=symbol.upper(),
            amount=amount,
            status=InvoiceStatus.ACTIVE,
            note=(note or "")[:255] or None,
            expires_at=expires_at,
        )
        self.session.add(inv)
        await self.session.commit()
        await self.session.refresh(inv)
        logger.info("invoice_created", code=inv.code, user_id=user.id, amount=str(amount))
        return inv

    async def get_by_code(self, code: str) -> PaymentInvoice | None:
        return await self.session.scalar(
            select(PaymentInvoice).where(PaymentInvoice.code == code.upper().strip())
        )

    async def list_for_user(self, user_id: int, limit: int = 10) -> list[PaymentInvoice]:
        rows = await self.session.scalars(
            select(PaymentInvoice)
            .where(PaymentInvoice.creator_user_id == user_id)
            .order_by(PaymentInvoice.id.desc())
            .limit(limit)
        )
        return list(rows)

    async def cancel(self, invoice: PaymentInvoice, user_id: int) -> PaymentInvoice:
        if invoice.creator_user_id != user_id:
            raise ValueError("Это не ваш счёт")
        if invoice.status != InvoiceStatus.ACTIVE:
            raise ValueError("Счёт уже нельзя отменить")
        invoice.status = InvoiceStatus.CANCELLED
        await self.session.commit()
        return invoice

    async def pay(self, *, invoice: PaymentInvoice, payer: User) -> PaymentInvoice:
        now = datetime.now(timezone.utc)
        if invoice.status != InvoiceStatus.ACTIVE:
            raise ValueError("Счёт уже оплачен или отменён")
        if invoice.expires_at and invoice.expires_at <= now:
            invoice.status = InvoiceStatus.EXPIRED
            await self.session.commit()
            raise ValueError("Срок счёта истёк")
        if invoice.creator_user_id == payer.id:
            raise ValueError("Нельзя оплатить свой счёт")

        locked = await self.session.scalar(
            select(PaymentInvoice)
            .where(PaymentInvoice.id == invoice.id, PaymentInvoice.status == InvoiceStatus.ACTIVE)
            .with_for_update()
        )
        if locked is None:
            raise ValueError("Счёт уже оплачен или отменён")
        invoice = locked

        from app.database.models import User as U

        payee = await self.session.get(U, invoice.creator_user_id)
        if payee is None:
            raise ValueError("Получатель недоступен")

        network = await self.networks.get_by_id(invoice.network_id)
        if network is None:
            raise ValueError("Сеть недоступна")

        payer_wallet = await self.wallets.ensure_user_wallet(payer)
        lines = await self.balances.get_wallet_balances(payer_wallet)
        on_chain = Decimal("0")
        for line in lines:
            if line.network_key == network.key and line.symbol == invoice.asset_symbol:
                on_chain = line.amount
                break
        reserved = Decimal("0")
        if self.checks:
            reserved = await self.checks.reserved_amount(
                payer.id, invoice.network_id, invoice.asset_symbol
            )

        await self.ledger.pay_invoice(
            payer=payer,
            payee=payee,
            network_id=invoice.network_id,
            symbol=invoice.asset_symbol,
            amount=Decimal(str(invoice.amount)),
            on_chain_available=on_chain,
            check_reserved=reserved,
            invoice_code=invoice.code,
        )
        invoice.status = InvoiceStatus.PAID
        invoice.payer_user_id = payer.id
        invoice.paid_at = now
        await self.session.commit()
        await self.session.refresh(invoice)
        return invoice

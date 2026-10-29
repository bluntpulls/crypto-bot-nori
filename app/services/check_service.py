"""xRocket / CryptoBot-style payment checks with restrictions."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings
from app.core.logging import get_logger
from app.database.enums import CheckStatus
from app.database.models import PaymentCheck, User, Wallet
from app.database.repositories import NetworkRepository
from app.services.balance_service import BalanceService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

logger = get_logger(__name__)


def _code() -> str:
    return secrets.token_urlsafe(10).replace("-", "").replace("_", "")[:12].upper()


class CheckService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        wallets: WalletService,
        balances: BalanceService,
        txs: TransactionService,
    ) -> None:
        self.session = session
        self.settings = settings
        self.wallets = wallets
        self.balances = balances
        self.txs = txs
        self.networks = NetworkRepository(session)

    def _remaining(self, check: PaymentCheck) -> int:
        max_a = int(check.max_activations or 1)
        used = int(check.activations_used or 0)
        return max(0, max_a - used)

    async def reserved_amount(self, user_id: int, network_id: int, symbol: str) -> Decimal:
        rows = await self.session.scalars(
            select(PaymentCheck).where(
                PaymentCheck.creator_user_id == user_id,
                PaymentCheck.network_id == network_id,
                PaymentCheck.asset_symbol == symbol,
                PaymentCheck.status == CheckStatus.ACTIVE,
            )
        )
        total = Decimal("0")
        now = datetime.now(timezone.utc)
        for r in rows:
            if r.expires_at is not None and r.expires_at <= now:
                continue
            rem = self._remaining(r)
            if rem <= 0:
                continue
            total += Decimal(str(r.amount)) * rem
        return total

    async def create(
        self,
        *,
        user: User,
        wallet: Wallet,
        network_key: str,
        symbol: str,
        amount: Decimal,
        note: str | None = None,
        password: str | None = None,
        allowed_username: str | None = None,
        required_chat_id: int | None = None,
        max_activations: int = 1,
        expires_at: datetime | None = None,
    ) -> PaymentCheck:
        if amount <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        max_activations = max(1, min(int(max_activations), 1000))
        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Сеть не найдена")
        token = await self.networks.get_token(network.id, symbol)
        if token is None:
            raise ValueError("Актив не найден")

        lines = await self.balances.get_wallet_balances(wallet)
        available = Decimal("0")
        for line in lines:
            if line.network_key == network_key and line.symbol == symbol:
                available = line.amount
                break

        # Factor ledger net into free balance
        from app.services.ledger_service import LedgerService

        ledger = LedgerService(self.session)
        ledger_net = await ledger.net_balance(user.id, network.id, symbol)
        reserved = await self.reserved_amount(user.id, network.id, symbol)
        free = available + ledger_net - reserved
        need = amount * max_activations
        if free < need:
            raise ValueError(
                f"Недостаточно средств. Нужно: {need} {symbol}, доступно: {free} {symbol} "
                f"(резерв чеков: {reserved})"
            )

        uname = (allowed_username or "").lstrip("@").strip().lower() or None
        pwd = (password or "").strip() or None
        if pwd and len(pwd) > 64:
            raise ValueError("Пароль слишком длинный")

        check = PaymentCheck(
            code=_code(),
            creator_user_id=user.id,
            creator_wallet_id=wallet.id,
            network_id=network.id,
            token_id=token.id,
            asset_symbol=symbol,
            amount=amount,
            status=CheckStatus.ACTIVE,
            note=(note or "")[:255] or None,
            password=pwd,
            max_activations=max_activations,
            activations_used=0,
            allowed_username=uname,
            required_chat_id=required_chat_id,
            expires_at=expires_at,
        )
        self.session.add(check)
        await self.session.commit()
        await self.session.refresh(check)
        logger.info(
            "check_created",
            code=check.code,
            user_id=user.id,
            amount=str(amount),
            symbol=symbol,
            max_activations=max_activations,
        )
        return check

    async def get_by_code(self, code: str) -> PaymentCheck | None:
        return await self.session.scalar(
            select(PaymentCheck).where(PaymentCheck.code == code.upper().strip())
        )

    async def list_for_user(self, user_id: int, limit: int = 10) -> list[PaymentCheck]:
        rows = await self.session.scalars(
            select(PaymentCheck)
            .where(PaymentCheck.creator_user_id == user_id)
            .order_by(PaymentCheck.id.desc())
            .limit(limit)
        )
        return list(rows)

    async def cancel(self, check: PaymentCheck, user_id: int) -> PaymentCheck:
        if check.creator_user_id != user_id:
            raise ValueError("Это не ваш чек")
        if check.status != CheckStatus.ACTIVE:
            raise ValueError("Чек уже нельзя отменить")
        check.status = CheckStatus.CANCELLED
        await self.session.commit()
        return check

    async def update_amount(
        self,
        *,
        check: PaymentCheck,
        user: User,
        wallet: Wallet,
        amount: Decimal,
    ) -> PaymentCheck:
        if check.creator_user_id != user.id:
            raise ValueError("Это не ваш чек")
        if check.status != CheckStatus.ACTIVE:
            raise ValueError("Чек уже нельзя изменить")
        if amount <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        rem = self._remaining(check)
        if rem <= 0:
            raise ValueError("Чек уже полностью использован")

        network = await self.networks.get_by_id(check.network_id)
        if network is None:
            raise ValueError("Сеть недоступна")

        lines = await self.balances.get_wallet_balances(wallet)
        available = Decimal("0")
        for line in lines:
            if line.network_key == network.key and line.symbol == check.asset_symbol:
                available = line.amount
                break
        from app.services.ledger_service import LedgerService

        ledger_net = await LedgerService(self.session).net_balance(
            user.id, network.id, check.asset_symbol
        )
        # Reserved excluding this check's current hold
        reserved_all = await self.reserved_amount(user.id, network.id, check.asset_symbol)
        current_hold = Decimal(str(check.amount)) * rem
        reserved_others = reserved_all - current_hold
        free = available + ledger_net - reserved_others
        need = amount * rem
        if free < need:
            raise ValueError(f"Недостаточно средств. Нужно: {need}, доступно: {free}")

        check.amount = amount
        await self.session.commit()
        await self.session.refresh(check)
        return check

    async def update_restrictions(
        self,
        *,
        check: PaymentCheck,
        user_id: int,
        password: str | None = None,
        allowed_username: str | None = None,
        required_chat_id: int | None = None,
        max_activations: int | None = None,
        expires_at: datetime | None = None,
        clear_expires: bool = False,
        note: str | None = None,
        set_password: bool = False,
        set_username: bool = False,
        set_chat: bool = False,
        set_note: bool = False,
    ) -> PaymentCheck:
        if check.creator_user_id != user_id:
            raise ValueError("Это не ваш чек")
        if check.status != CheckStatus.ACTIVE:
            raise ValueError("Чек уже нельзя изменить")

        if set_password:
            pwd = (password or "").strip() or None
            if pwd and len(pwd) > 64:
                raise ValueError("Пароль слишком длинный")
            check.password = pwd
        if set_username:
            check.allowed_username = (
                (allowed_username or "").lstrip("@").strip().lower() or None
            )
        if set_chat:
            check.required_chat_id = required_chat_id
        if set_note:
            check.note = (note or "")[:255] or None
        if max_activations is not None:
            max_a = max(1, min(int(max_activations), 1000))
            used = int(check.activations_used or 0)
            if max_a < used:
                raise ValueError(f"Уже использовано {used} активаций")
            check.max_activations = max_a
        if clear_expires:
            check.expires_at = None
        elif expires_at is not None:
            check.expires_at = expires_at

        await self.session.commit()
        await self.session.refresh(check)
        return check

    async def expire_due(self, *, limit: int = 100) -> int:
        now = datetime.now(timezone.utc)
        rows = await self.session.scalars(
            select(PaymentCheck)
            .where(
                PaymentCheck.status == CheckStatus.ACTIVE,
                PaymentCheck.expires_at.is_not(None),
                PaymentCheck.expires_at <= now,
            )
            .limit(limit)
        )
        n = 0
        for check in rows:
            check.status = CheckStatus.EXPIRED
            n += 1
        if n:
            await self.session.commit()
        return n

    def assert_claim_gates(
        self,
        *,
        check: PaymentCheck,
        claimer: User,
        password: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        if check.status != CheckStatus.ACTIVE:
            raise ValueError("Чек уже использован или отменён")
        if check.expires_at is not None and check.expires_at <= now:
            raise ValueError("Срок чека истёк")
        if check.creator_user_id == claimer.id:
            raise ValueError("Нельзя активировать свой чек")
        if self._remaining(check) <= 0:
            raise ValueError("Чек уже использован")
        if check.allowed_username:
            claimer_uname = (claimer.username or "").lower()
            if claimer_uname != check.allowed_username.lower():
                raise ValueError(f"Чек только для @{check.allowed_username}")
        if check.password:
            if not password or password.strip() != check.password:
                raise ValueError("Неверный пароль")

    async def claim(
        self,
        *,
        check: PaymentCheck,
        claimer: User,
        password: str | None = None,
        skip_channel_check: bool = False,
    ) -> PaymentCheck:
        self.assert_claim_gates(check=check, claimer=claimer, password=password)
        if check.required_chat_id and not skip_channel_check:
            # Caller must verify membership via bot API before claim, or pass skip after verify
            raise ValueError("Нужна подписка на канал")

        locked = await self.session.scalar(
            select(PaymentCheck)
            .where(PaymentCheck.id == check.id, PaymentCheck.status == CheckStatus.ACTIVE)
            .with_for_update()
        )
        if locked is None:
            raise ValueError("Чек уже использован или отменён")
        check = locked
        self.assert_claim_gates(check=check, claimer=claimer, password=password)

        network = await self.networks.get_by_id(check.network_id)
        if network is None:
            raise ValueError("Сеть недоступна")

        creator_wallet = await self.session.scalar(
            select(Wallet)
            .where(Wallet.id == check.creator_wallet_id)
            .options(selectinload(Wallet.addresses))
        )
        if creator_wallet is None:
            raise ValueError("Кошелёк отправителя недоступен")

        claimer_wallet = await self.wallets.ensure_user_wallet(claimer)
        to_address = self.wallets.address_for_network(claimer_wallet, network.id)
        if not to_address:
            raise ValueError("Нет адреса получателя в этой сети")

        activation_no = int(check.activations_used or 0) + 1
        try:
            tx = await self.txs.create_and_broadcast(
                user_id=check.creator_user_id,
                wallet=creator_wallet,
                network_key=network.key,
                symbol=check.asset_symbol,
                to_address=to_address,
                amount=Decimal(str(check.amount)),
                idempotency_key=f"check:{check.code}:{activation_no}",
                amount_usd=Decimal("0"),
            )
        except Exception as exc:
            raise ValueError(str(exc)) from exc

        check.activations_used = activation_no
        check.claimer_user_id = claimer.id
        check.claim_tx_id = tx.id
        check.claimed_at = datetime.now(timezone.utc)
        if self._remaining(check) <= 0:
            check.status = CheckStatus.CLAIMED
        await self.session.commit()
        await self.session.refresh(check)
        return check

    async def claim_after_channel_ok(
        self,
        *,
        check: PaymentCheck,
        claimer: User,
        password: str | None = None,
    ) -> PaymentCheck:
        """Claim when channel gate already verified by handler."""
        return await self.claim(
            check=check,
            claimer=claimer,
            password=password,
            skip_channel_check=True,
        )

"""xRocket / CryptoBot-style payment checks with restrictions."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import financial_execution
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.mainnet_networks import is_solana_mainnet_network
from app.database.enums import CheckStatus, TxStatus, UserStatus
from app.database.models import (
    FinancialOperation,
    PaymentCheck,
    PaymentCheckClaim,
    Transaction,
    TransferQuote,
    User,
    Wallet,
    WithdrawalReviewDecision,
)
from app.database.repositories import NetworkRepository
from app.services.balance_service import BalanceService
from app.services.check_password import hash_check_password, verify_check_password
from app.services.customer_asset_policy import is_supported_customer_usdt
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService
from app.services.transaction_service import TransactionService
from app.services.transfer_quote_service import TransferQuoteService
from app.services.wallet_service import WalletService

logger = get_logger(__name__)


@dataclass(frozen=True)
class PaymentCheckClaimSubmission:
    claim: PaymentCheckClaim
    check: PaymentCheck
    quote: TransferQuote
    operation: FinancialOperation
    status: str


def payment_check_claim_status(
    operation: FinancialOperation,
    transaction: Transaction | None,
    terminal_reason: str | None = None,
) -> str:
    if terminal_reason is not None:
        return terminal_reason
    if operation.review_status == "rejected":
        return "rejected"
    if operation.review_status == "pending_review":
        return "pending_review"
    if operation.status == "uncertain":
        return "uncertain"
    if operation.status == "succeeded":
        return "completed"
    if operation.status == "failed":
        return "failed"
    if operation.status == "cancelled":
        return "cancelled"
    if transaction is not None:
        if transaction.status == TxStatus.CONFIRMED:
            return "completed"
        if transaction.status in {TxStatus.FAILED, TxStatus.CANCELLED}:
            return "failed"
        if transaction.status in {
            TxStatus.CREATED,
            TxStatus.PENDING,
            TxStatus.SIGNED,
            TxStatus.BROADCASTED,
            TxStatus.CONFIRMING,
        }:
            return "processing"
    if operation.review_status == "approved":
        return "approved"
    return operation.status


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

    async def _active_claim_count(self, check_id: int) -> int:
        count = await self.session.scalar(
            select(func.count(PaymentCheckClaim.id))
            .join(TransferQuote, TransferQuote.id == PaymentCheckClaim.quote_id)
            .join(
                FinancialOperation,
                FinancialOperation.quote_id == TransferQuote.id,
            )
            .where(
                PaymentCheckClaim.payment_check_id == check_id,
                PaymentCheckClaim.completed_at.is_(None),
                PaymentCheckClaim.terminal_reason.is_(None),
                FinancialOperation.status.in_(("reserved", "uncertain")),
                FinancialOperation.review_status.in_(("pending_review", "approved")),
            )
        )
        return int(count or 0)

    async def _open_claim_for_user(
        self,
        *,
        check_id: int,
        claimant_user_id: int,
    ) -> PaymentCheckClaimSubmission | None:
        row = (
            await self.session.execute(
                select(PaymentCheckClaim, FinancialOperation, TransferQuote)
                .join(TransferQuote, TransferQuote.id == PaymentCheckClaim.quote_id)
                .join(
                    FinancialOperation,
                    FinancialOperation.quote_id == TransferQuote.id,
                )
                .where(
                    PaymentCheckClaim.payment_check_id == check_id,
                    PaymentCheckClaim.claimant_user_id == claimant_user_id,
                    PaymentCheckClaim.completed_at.is_(None),
                    PaymentCheckClaim.terminal_reason.is_(None),
                    FinancialOperation.status.in_(("reserved", "uncertain")),
                    FinancialOperation.review_status.in_(("pending_review", "approved")),
                )
                .order_by(PaymentCheckClaim.created_at.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return None
        claim, operation, quote = row
        check = await self.session.get(PaymentCheck, check_id)
        if check is None:
            raise FinancialLedgerConflict("Payment check for claim was not found")
        transaction = await self.session.scalar(
            select(Transaction).where(Transaction.transfer_quote_id == quote.id)
        )
        return PaymentCheckClaimSubmission(
            claim=claim,
            check=check,
            quote=quote,
            operation=operation,
            status=payment_check_claim_status(operation, transaction),
        )

    async def _terminate_pending_claims(
        self,
        check: PaymentCheck,
        *,
        reason: str,
        terminal_reason: str,
    ) -> None:
        rows = await self.session.execute(
            select(PaymentCheckClaim, FinancialOperation, TransferQuote)
            .join(TransferQuote, TransferQuote.id == PaymentCheckClaim.quote_id)
            .join(
                FinancialOperation,
                FinancialOperation.quote_id == TransferQuote.id,
            )
            .where(
                PaymentCheckClaim.payment_check_id == check.id,
                PaymentCheckClaim.completed_at.is_(None),
                PaymentCheckClaim.terminal_reason.is_(None),
                FinancialOperation.status.in_(("reserved", "uncertain")),
            )
            .with_for_update()
        )
        ledger = FinancialLedgerService(self.session)
        now = datetime.now(UTC)
        for claim, operation, quote in rows:
            transaction = await self.session.scalar(
                select(Transaction)
                .where(Transaction.transfer_quote_id == quote.id)
                .with_for_update()
            )
            if transaction is not None and transaction.status == TxStatus.CONFIRMED:
                await ledger.settle_reviewed_withdrawal(
                    quote_id=quote.id,
                    succeeded=True,
                )
                continue
            if transaction is not None and transaction.status in {
                TxStatus.FAILED,
                TxStatus.CANCELLED,
            }:
                await ledger.settle_reviewed_withdrawal(
                    quote_id=quote.id,
                    succeeded=False,
                )
                continue
            if (
                transaction is not None
                or operation.status != "reserved"
                or operation.review_status != "pending_review"
            ):
                raise FinancialLedgerConflict(
                    "Payment check has an approved or uncertain payout that cannot be released"
                )
            operation.review_status = "rejected"
            self.session.add(
                WithdrawalReviewDecision(
                    operation_id=operation.id,
                    action="rejected",
                    actor=f"system:payment-check-{terminal_reason}",
                    idempotency_key=f"payment-check-{terminal_reason}:{claim.id}",
                    reason=reason,
                )
            )
            await ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=False,
            )
            claim.terminal_reason = terminal_reason
            claim.terminal_at = now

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
        now = datetime.now(UTC)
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
        financial_execution.assert_financial_execution_allowed("payment check creation")
        if not amount.is_finite() or amount <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        max_activations = max(1, min(int(max_activations), 1000))
        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Сеть не найдена")
        token = await self.networks.get_token(network.id, symbol)
        if token is None:
            raise ValueError("Актив не найден")
        if is_solana_mainnet_network(network) and not is_supported_customer_usdt(
            network,
            token,
            self.settings,
        ):
            raise ValueError("Доступны только настроенные маршруты USDT")
        try:
            self.wallets.validate_financial_wallet(wallet, user_id=user.id)
            self.wallets.validate_wallet_route(
                wallet,
                network_id=network.id,
                asset_token_id=token.id,
            )
        except PermissionError as exc:
            raise ValueError(str(exc)) from exc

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
            password=hash_check_password(pwd) if pwd else None,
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
        locked = await self.session.scalar(
            select(PaymentCheck)
            .where(PaymentCheck.id == check.id)
            .with_for_update()
        )
        if locked is None:
            raise ValueError("Чек не найден")
        check = locked
        if check.creator_user_id != user_id:
            raise ValueError("Это не ваш чек")
        if check.status != CheckStatus.ACTIVE:
            raise ValueError("Чек уже нельзя отменить")
        try:
            await self._terminate_pending_claims(
                check,
                reason="Payment check was cancelled by its creator",
                terminal_reason="cancelled",
            )
        except FinancialLedgerConflict as exc:
            raise ValueError(str(exc)) from exc
        if check.status == CheckStatus.CLAIMED:
            await self.session.commit()
            return check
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
        financial_execution.assert_financial_execution_allowed("payment check amount update")
        locked = await self.session.scalar(
            select(PaymentCheck)
            .where(PaymentCheck.id == check.id)
            .with_for_update()
        )
        if locked is None:
            raise ValueError("Чек не найден")
        check = locked
        if check.creator_user_id != user.id:
            raise ValueError("Это не ваш чек")
        if check.status != CheckStatus.ACTIVE:
            raise ValueError("Чек уже нельзя изменить")
        if await self._active_claim_count(check.id):
            raise ValueError("Нельзя изменить сумму, пока заявка на выплату не завершена")
        if wallet.id != check.creator_wallet_id:
            raise ValueError("Нужно выбрать кошелёк, с которого создан чек")
        if amount <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        rem = self._remaining(check)
        if rem <= 0:
            raise ValueError("Чек уже полностью использован")

        network = await self.networks.get_by_id(check.network_id)
        if network is None:
            raise ValueError("Сеть недоступна")
        token = await self.networks.get_token(network.id, check.asset_symbol)
        if token is None or (
            check.token_id is not None and token.id != check.token_id
        ):
            raise ValueError("Актив чека недоступен в этой сети")
        try:
            self.wallets.validate_financial_wallet(wallet, user_id=user.id)
            self.wallets.validate_wallet_route(
                wallet,
                network_id=network.id,
                asset_token_id=token.id,
            )
        except PermissionError as exc:
            raise ValueError(str(exc)) from exc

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
        financial_execution.assert_financial_execution_allowed(
            "payment check restriction update"
        )
        locked = await self.session.scalar(
            select(PaymentCheck)
            .where(PaymentCheck.id == check.id)
            .with_for_update()
        )
        if locked is None:
            raise ValueError("Чек не найден")
        check = locked
        if check.creator_user_id != user_id:
            raise ValueError("Это не ваш чек")
        if check.status != CheckStatus.ACTIVE:
            raise ValueError("Чек уже нельзя изменить")

        if set_password:
            pwd = (password or "").strip() or None
            if pwd and len(pwd) > 64:
                raise ValueError("Пароль слишком длинный")
            check.password = hash_check_password(pwd) if pwd else None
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
            active_claims = await self._active_claim_count(check.id)
            if max_a < used + active_claims:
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
        now = datetime.now(UTC)
        rows = await self.session.scalars(
            select(PaymentCheck)
            .where(
                PaymentCheck.status == CheckStatus.ACTIVE,
                PaymentCheck.expires_at.is_not(None),
                PaymentCheck.expires_at <= now,
            )
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        n = 0
        for check in rows:
            try:
                await self._terminate_pending_claims(
                    check,
                    reason="Payment check expired before the claim was reviewed",
                    terminal_reason="expired",
                )
            except FinancialLedgerConflict:
                logger.info(
                    "payment_check_expiration_deferred",
                    check_id=check.id,
                )
                continue
            if check.status == CheckStatus.ACTIVE:
                check.status = CheckStatus.EXPIRED
                n += 1
        await self.session.commit()
        return n

    def assert_claim_gates(
        self,
        *,
        check: PaymentCheck,
        claimer: User,
        password: str | None = None,
    ) -> None:
        now = datetime.now(UTC)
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
            if not password or not verify_check_password(
                password.strip(),
                check.password,
            ):
                raise ValueError("Неверный пароль")

    async def claim(
        self,
        *,
        check: PaymentCheck,
        claimer: User,
        password: str | None = None,
        skip_channel_check: bool = False,
    ) -> PaymentCheckClaimSubmission:
        financial_execution.assert_financial_execution_allowed("payment check claim")
        self.assert_claim_gates(check=check, claimer=claimer, password=password)
        if check.required_chat_id and not skip_channel_check:
            # Caller must verify membership via bot API before claim, or pass skip after verify
            raise ValueError("Нужна подписка на канал")

        locked = await self.session.scalar(
            select(PaymentCheck)
            .where(
                PaymentCheck.id == check.id,
                PaymentCheck.status == CheckStatus.ACTIVE,
            )
            .with_for_update()
        )
        if locked is None:
            raise ValueError("Чек уже использован или отменён")
        check = locked
        self.assert_claim_gates(check=check, claimer=claimer, password=password)

        existing = await self._open_claim_for_user(
            check_id=check.id,
            claimant_user_id=claimer.id,
        )
        if existing is not None:
            return existing
        active_claims = await self._active_claim_count(check.id)
        if self._remaining(check) <= active_claims:
            raise ValueError("Для этого чека уже ожидают рассмотрения все активации")
        if claimer.status != UserStatus.ACTIVE:
            raise ValueError("Учетная запись не может активировать чек")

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
        try:
            self.wallets.validate_financial_wallet(
                creator_wallet,
                user_id=check.creator_user_id,
            )
        except PermissionError as exc:
            raise ValueError(str(exc)) from exc
        token = await self.networks.get_token(network.id, check.asset_symbol)
        if token is None or (
            check.token_id is not None and token.id != check.token_id
        ):
            raise ValueError("Актив чека недоступен в этой сети")
        self.wallets.validate_wallet_route(
            creator_wallet,
            network_id=network.id,
            asset_token_id=token.id,
        )

        claimer_wallet = await self.wallets.require_wallet_for_route(
            claimer.id,
            network_id=network.id,
            asset_token_id=token.id,
        )
        to_address = self.wallets.address_for_network(claimer_wallet, network.id)
        if not to_address:
            raise ValueError("Нет адреса получателя в этой сети")

        creator = await self.session.get(User, check.creator_user_id)
        if creator is None:
            raise ValueError("Создатель чека недоступен")
        idempotency_key = f"payment-check:{check.code}:{uuid4().hex}"
        quote_service = TransferQuoteService(
            self.session,
            self.settings,
            self.txs.adapters,
            self.txs.prices,
        )
        reviewed = ReviewedWithdrawalService(
            self.session,
            self.settings,
            self.txs.adapters,
            self.txs.prices,
        )
        async with self.session.begin_nested():
            quote = await quote_service.create_payment_check_quote(
                user=creator,
                wallet_id=creator_wallet.id,
                network_key=network.key,
                symbol=token.symbol,
                amount=Decimal(str(check.amount)),
                recipient_address=to_address,
                idempotency_key=idempotency_key,
            )
            operation, quote = await reviewed.request_review(
                quote_id=quote.id,
                user_id=creator.id,
                idempotency_key=idempotency_key,
                commit=False,
            )
            claim = PaymentCheckClaim(
                payment_check_id=check.id,
                claimant_user_id=claimer.id,
                quote_id=quote.id,
                idempotency_key=idempotency_key,
            )
            self.session.add(claim)
            await self.session.flush()
        await self.session.commit()
        await self.session.refresh(claim)
        return PaymentCheckClaimSubmission(
            claim=claim,
            check=check,
            quote=quote,
            operation=operation,
            status="pending_review",
        )

    async def claim_after_channel_ok(
        self,
        *,
        check: PaymentCheck,
        claimer: User,
        password: str | None = None,
    ) -> PaymentCheckClaimSubmission:
        """Claim when channel gate already verified by handler."""
        return await self.claim(
            check=check,
            claimer=claimer,
            password=password,
            skip_channel_check=True,
        )

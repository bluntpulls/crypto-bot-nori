from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database.enums import UserStatus
from app.database.models import (
    AddressDenylist,
    AuditLog,
    Deposit,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    User,
    Wallet,
    WalletAddress,
    Withdrawal,
    WithdrawalRequest,
)


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_telegram_id(self, telegram_id: int) -> User | None:
        return await self.session.scalar(select(User).where(User.telegram_id == telegram_id))

    async def get_by_username(self, username: str) -> User | None:
        clean = username.lstrip("@").strip().lower()
        if not clean:
            return None
        return await self.session.scalar(
            select(User).where(func.lower(User.username) == clean)
        )

    async def create(self, telegram_id: int, username: str | None, language: str) -> User:
        user = User(
            telegram_id=telegram_id,
            username=username,
            language=language or "ru",
            status=UserStatus.ACTIVE,
            last_activity=datetime.now(timezone.utc),
        )
        self.session.add(user)
        await self.session.flush()
        return user

    async def touch(self, user: User, *, username: str | None = None) -> None:
        user.last_activity = datetime.now(timezone.utc)
        if username:
            user.username = username


class WalletRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_active_for_user(self, user_id: int) -> Wallet | None:
        return await self.session.scalar(
            select(Wallet)
            .where(Wallet.user_id == user_id, Wallet.is_active.is_(True))
            .options(selectinload(Wallet.addresses))
            .order_by(Wallet.id.asc())
        )

    async def create(self, wallet: Wallet) -> Wallet:
        self.session.add(wallet)
        await self.session.flush()
        return wallet

    async def add_address(self, address: WalletAddress) -> WalletAddress:
        self.session.add(address)
        await self.session.flush()
        return address

    async def list_watch_addresses(self) -> list[WalletAddress]:
        result = await self.session.scalars(
            select(WalletAddress).options(
                selectinload(WalletAddress.network),
                selectinload(WalletAddress.wallet),
            )
        )
        return list(result)


class NetworkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_active(self, testnet: bool) -> list[SupportedNetwork]:
        result = await self.session.scalars(
            select(SupportedNetwork)
            .where(
                SupportedNetwork.is_active.is_(True),
                SupportedNetwork.is_testnet.is_(testnet),
            )
            .options(selectinload(SupportedNetwork.tokens))
            .order_by(SupportedNetwork.id)
        )
        return list(result)

    async def get_by_key(self, key: str) -> SupportedNetwork | None:
        return await self.session.scalar(
            select(SupportedNetwork)
            .where(SupportedNetwork.key == key)
            .options(selectinload(SupportedNetwork.tokens))
        )

    async def get_by_id(self, network_id: int) -> SupportedNetwork | None:
        return await self.session.scalar(
            select(SupportedNetwork)
            .where(SupportedNetwork.id == network_id)
            .options(selectinload(SupportedNetwork.tokens))
        )

    async def get_token(self, network_id: int, symbol: str) -> SupportedToken | None:
        return await self.session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network_id,
                SupportedToken.symbol == symbol,
                SupportedToken.is_active.is_(True),
            )
        )


class TransactionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_idempotency(self, key: str) -> Transaction | None:
        return await self.session.scalar(
            select(Transaction).where(Transaction.idempotency_key == key)
        )

    async def get_by_hash(self, network_id: int, tx_hash: str) -> Transaction | None:
        return await self.session.scalar(
            select(Transaction).where(
                Transaction.network_id == network_id,
                Transaction.tx_hash == tx_hash,
            )
        )

    async def list_for_user(self, user_id: int, limit: int = 10, offset: int = 0) -> list[Transaction]:
        result = await self.session.scalars(
            select(Transaction)
            .where(Transaction.user_id == user_id)
            .order_by(Transaction.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return list(result)

    async def count_open(self, user_id: int) -> int:
        from sqlalchemy import func

        from app.database.enums import TxStatus

        value = await self.session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.status.in_([TxStatus.PENDING, TxStatus.CONFIRMING]),
            )
        )
        return int(value or 0)

    async def list_deposits(self, user_id: int, limit: int = 5) -> list[Transaction]:
        from app.database.enums import TxDirection

        result = await self.session.scalars(
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.direction == TxDirection.DEPOSIT,
            )
            .order_by(Transaction.id.desc())
            .limit(limit)
        )
        return list(result)

    async def add(self, tx: Transaction) -> Transaction:
        self.session.add(tx)
        await self.session.flush()
        return tx


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, user_id: int | None, action: str, details: str | None = None) -> None:
        self.session.add(
            AuditLog(user_id=user_id, action=action, details=details, ip_or_source="telegram")
        )


class DenylistRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def is_blocked(self, address: str) -> bool:
        row = await self.session.scalar(
            select(AddressDenylist).where(AddressDenylist.address == address.lower())
        )
        return row is not None

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database.enums import TxDirection, TxStatus, UserStatus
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
        selected = await self.session.scalar(
            select(Wallet)
            .where(
                Wallet.user_id == user_id,
                Wallet.is_active.is_(True),
                Wallet.status == "active",
                Wallet.is_selected.is_(True),
            )
            .options(selectinload(Wallet.addresses))
        )
        if selected:
            return selected
        active = list(
            await self.session.scalars(
                select(Wallet)
                .where(
                    Wallet.user_id == user_id,
                    Wallet.is_active.is_(True),
                    Wallet.status == "active",
                )
                .options(selectinload(Wallet.addresses))
                .order_by(Wallet.id.asc())
            )
        )
        if len(active) == 1:
            active[0].is_selected = True
            await self.session.flush()
            return active[0]
        if len(active) > 1:
            return None
        return None

    async def list_for_user(self, user_id: int, include_archived: bool = False) -> list[Wallet]:
        stmt = (
            select(Wallet)
            .where(Wallet.user_id == user_id)
            .options(
                selectinload(Wallet.addresses).selectinload(WalletAddress.network)
            )
            .order_by(Wallet.id.asc())
        )
        if not include_archived:
            stmt = stmt.where(Wallet.status == "active", Wallet.is_active.is_(True))
        return list(await self.session.scalars(stmt))

    async def get_owned(self, wallet_id: int, user_id: int) -> Wallet | None:
        return await self.session.scalar(
            select(Wallet)
            .where(Wallet.id == wallet_id, Wallet.user_id == user_id)
            .options(
                selectinload(Wallet.addresses).selectinload(WalletAddress.network)
            )
        )

    async def get_owned_for_update(
        self,
        wallet_id: int,
        user_id: int,
    ) -> Wallet | None:
        return await self.session.scalar(
            select(Wallet)
            .where(Wallet.id == wallet_id, Wallet.user_id == user_id)
            .options(
                selectinload(Wallet.addresses).selectinload(WalletAddress.network)
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def get_by_idempotency(self, key: str) -> Wallet | None:
        return await self.session.scalar(
            select(Wallet)
            .where(Wallet.creation_idempotency_key == key)
            .options(selectinload(Wallet.addresses))
        )

    async def count_active_for_user(self, user_id: int) -> int:
        value = await self.session.scalar(
            select(func.count())
            .select_from(Wallet)
            .where(
                Wallet.user_id == user_id,
                Wallet.status == "active",
                Wallet.is_active.is_(True),
            )
        )
        return int(value or 0)

    async def count_created_since(self, user_id: int, since: datetime) -> int:
        value = await self.session.scalar(
            select(func.count())
            .select_from(Wallet)
            .where(Wallet.user_id == user_id, Wallet.created_at >= since)
        )
        return int(value or 0)

    async def latest_created_at(self, user_id: int) -> datetime | None:
        return await self.session.scalar(
            select(Wallet.created_at)
            .where(Wallet.user_id == user_id)
            .order_by(Wallet.created_at.desc())
            .limit(1)
        )

    async def count_addresses_created_since(
        self,
        user_id: int,
        network_id: int,
        since: datetime,
    ) -> int:
        value = await self.session.scalar(
            select(func.count())
            .select_from(WalletAddress)
            .join(Wallet, Wallet.id == WalletAddress.wallet_id)
            .where(
                Wallet.user_id == user_id,
                WalletAddress.network_id == network_id,
                WalletAddress.created_at >= since,
            )
        )
        return int(value or 0)

    async def latest_address_created_at(
        self,
        user_id: int,
        network_id: int,
    ) -> datetime | None:
        return await self.session.scalar(
            select(func.max(WalletAddress.created_at))
            .select_from(WalletAddress)
            .join(Wallet, Wallet.id == WalletAddress.wallet_id)
            .where(
                Wallet.user_id == user_id,
                WalletAddress.network_id == network_id,
            )
        )

    async def get_active_for_user_unselected(self, user_id: int) -> Wallet | None:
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

    async def get_unresolved_withdrawal(
        self,
        *,
        user_id: int,
        wallet_id: int,
        network_id: int,
        token_id: int | None,
        to_address: str,
        amount: Decimal,
    ) -> Transaction | None:
        token_filter = (
            Transaction.token_id.is_(None)
            if token_id is None
            else Transaction.token_id == token_id
        )
        return await self.session.scalar(
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.wallet_id == wallet_id,
                Transaction.network_id == network_id,
                token_filter,
                Transaction.to_address == to_address,
                Transaction.amount == amount,
                Transaction.direction == TxDirection.WITHDRAWAL,
                Transaction.status.in_([TxStatus.PENDING, TxStatus.CONFIRMING]),
            )
            .order_by(Transaction.id.asc())
            .limit(1)
        )

    async def get_unresolved_withdrawal_for_user(
        self,
        *,
        user_id: int,
        exclude_idempotency_key: str,
    ) -> Transaction | None:
        return await self.session.scalar(
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.direction == TxDirection.WITHDRAWAL,
                Transaction.status.in_([TxStatus.PENDING, TxStatus.CONFIRMING]),
                Transaction.idempotency_key != exclude_idempotency_key,
            )
            .order_by(Transaction.id.asc())
            .limit(1)
        )

    async def get_by_hash(self, network_id: int, tx_hash: str) -> Transaction | None:
        return await self.session.scalar(
            select(Transaction).where(
                Transaction.network_id == network_id,
                Transaction.tx_hash == tx_hash,
            )
        )

    async def get_by_event_identity(
        self,
        network_id: int,
        tx_hash: str,
        event_index: int,
        block_hash: str | None,
    ) -> Transaction | None:
        return await self.session.scalar(
            select(Transaction).where(
                Transaction.network_id == network_id,
                Transaction.tx_hash == tx_hash,
                Transaction.event_index == event_index,
                Transaction.block_hash == block_hash,
            )
        )

    async def list_for_user(
        self,
        user_id: int,
        limit: int = 10,
        offset: int = 0,
        wallet_id: int | None = None,
    ) -> list[Transaction]:
        stmt = (
            select(Transaction)
            .where(Transaction.user_id == user_id)
            .options(
                selectinload(Transaction.wallet),
                selectinload(Transaction.network),
            )
            .order_by(Transaction.id.desc())
            .offset(offset)
            .limit(limit)
        )
        if wallet_id is not None:
            stmt = stmt.where(Transaction.wallet_id == wallet_id)
        result = await self.session.scalars(stmt)
        return list(result)

    async def list_deposits_for_wallet(
        self,
        user_id: int,
        wallet_id: int,
        limit: int = 5,
    ) -> list[Transaction]:
        from app.database.enums import TxDirection

        result = await self.session.scalars(
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.wallet_id == wallet_id,
                Transaction.direction == TxDirection.DEPOSIT,
            )
            .options(
                selectinload(Transaction.wallet),
                selectinload(Transaction.network),
            )
            .order_by(Transaction.id.desc())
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

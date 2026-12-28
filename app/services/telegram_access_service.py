from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.enums import UserStatus
from app.database.models import TelegramUserAccess, TelegramUserAccessEvent, User
from app.database.repositories import UserRepository

PENDING = "pending"
APPROVED = "approved"
BLOCKED = "blocked"


async def is_telegram_user_approved(
    session: AsyncSession,
    telegram_id: int,
    admin_ids: set[int],
    *,
    access: TelegramUserAccess | None = None,
    user: User | None = None,
) -> bool:
    if telegram_id in admin_ids:
        return True

    if access is None:
        access = await session.get(TelegramUserAccess, telegram_id)
    if access is None or access.status != APPROVED:
        return False

    if user is None:
        user = await UserRepository(session).get_by_telegram_id(telegram_id)
    return user is not None and user.status == UserStatus.ACTIVE


async def get_approved_telegram_user(
    session: AsyncSession,
    telegram_id: int,
    admin_ids: set[int],
) -> User | None:
    if telegram_id not in admin_ids:
        access = await session.get(TelegramUserAccess, telegram_id)
        if access is None or access.status != APPROVED:
            return None

    user = await UserRepository(session).get_by_telegram_id(telegram_id)
    if user is None:
        return None
    if telegram_id not in admin_ids and user.status != UserStatus.ACTIVE:
        return None
    return user


class TelegramAccessService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def request_access(
        self,
        telegram_id: int,
        username: str | None,
        language: str | None,
    ) -> str:
        now = datetime.now(UTC)
        statement = (
            pg_insert(TelegramUserAccess)
            .values(
                telegram_id=telegram_id,
                username=username,
                language=language or "ru",
                status=PENDING,
                requested_at=now,
            )
            .on_conflict_do_update(
                index_elements=[TelegramUserAccess.telegram_id],
                set_={
                    "username": username,
                    "language": language or "ru",
                    "updated_at": now,
                },
                where=TelegramUserAccess.status == PENDING,
            )
        )
        await self.session.execute(statement)
        access = await self.session.scalar(
            select(TelegramUserAccess)
            .where(TelegramUserAccess.telegram_id == telegram_id)
            .execution_options(populate_existing=True)
        )
        if access is None:
            raise RuntimeError("Telegram access request was not persisted")
        return access.status

    async def approve(
        self,
        telegram_id: int,
        admin_id: int,
        username: str | None,
        language: str | None,
    ) -> User:
        now = datetime.now(UTC)
        language_value = language or "ru"
        access_statement = pg_insert(TelegramUserAccess).values(
            telegram_id=telegram_id,
            username=username,
            language=language_value,
            status=APPROVED,
            requested_at=now,
            reviewed_at=now,
            reviewed_by=admin_id,
        )
        await self.session.execute(
            access_statement.on_conflict_do_update(
                index_elements=[TelegramUserAccess.telegram_id],
                set_={
                    "username": (username if username is not None else TelegramUserAccess.username),
                    "language": (
                        language_value if language is not None else TelegramUserAccess.language
                    ),
                    "status": APPROVED,
                    "reviewed_at": now,
                    "reviewed_by": admin_id,
                    "updated_at": now,
                },
            )
        )

        user_statement = pg_insert(User).values(
            telegram_id=telegram_id,
            username=username,
            language=language_value,
            status=UserStatus.ACTIVE,
            last_activity=now,
        )
        user = await self.session.scalar(
            user_statement.on_conflict_do_update(
                index_elements=[User.telegram_id],
                set_={
                    "username": username if username is not None else User.username,
                    "language": (language_value if language is not None else User.language),
                    "status": UserStatus.ACTIVE,
                    "last_activity": now,
                    "updated_at": now,
                },
            ).returning(User)
        )
        if user is None:
            raise RuntimeError("Approved Telegram user was not persisted")
        self.session.add(
            TelegramUserAccessEvent(
                telegram_id=telegram_id,
                event_type=APPROVED,
                admin_telegram_id=admin_id,
            )
        )
        return user

    async def block(self, telegram_id: int, admin_id: int) -> None:
        now = datetime.now(UTC)
        access_statement = pg_insert(TelegramUserAccess).values(
            telegram_id=telegram_id,
            status=BLOCKED,
            requested_at=now,
            reviewed_at=now,
            reviewed_by=admin_id,
        )
        await self.session.execute(
            access_statement.on_conflict_do_update(
                index_elements=[TelegramUserAccess.telegram_id],
                set_={
                    "status": BLOCKED,
                    "reviewed_at": now,
                    "reviewed_by": admin_id,
                    "updated_at": now,
                },
            )
        )
        user = await UserRepository(self.session).get_by_telegram_id(telegram_id)
        if user is not None:
            user.status = UserStatus.BLOCKED
            await self.session.flush()
        self.session.add(
            TelegramUserAccessEvent(
                telegram_id=telegram_id,
                event_type=BLOCKED,
                admin_telegram_id=admin_id,
            )
        )

    async def revoke(self, telegram_id: int, admin_id: int) -> None:
        now = datetime.now(UTC)
        access_statement = pg_insert(TelegramUserAccess).values(
            telegram_id=telegram_id,
            status=PENDING,
            requested_at=now,
            reviewed_at=now,
            reviewed_by=admin_id,
        )
        await self.session.execute(
            access_statement.on_conflict_do_update(
                index_elements=[TelegramUserAccess.telegram_id],
                set_={
                    "status": PENDING,
                    "reviewed_at": now,
                    "reviewed_by": admin_id,
                    "updated_at": now,
                },
            )
        )
        user = await UserRepository(self.session).get_by_telegram_id(telegram_id)
        if user is not None:
            user.status = UserStatus.BLOCKED
            await self.session.flush()
        self.session.add(
            TelegramUserAccessEvent(
                telegram_id=telegram_id,
                event_type=BLOCKED,
                admin_telegram_id=admin_id,
            )
        )

    async def list_pending(self, limit: int = 20) -> list[TelegramUserAccess]:
        rows = await self.session.scalars(
            select(TelegramUserAccess)
            .where(TelegramUserAccess.status == PENDING)
            .order_by(
                TelegramUserAccess.requested_at.asc(),
                TelegramUserAccess.telegram_id.asc(),
            )
            .limit(limit)
        )
        return list(rows)

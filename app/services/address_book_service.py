from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.enums import AssetKind
from app.database.models import (
    SavedRecipient,
    SupportedNetwork,
    SupportedToken,
    User,
)


class AddressBookService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    async def list_for_user(
        self,
        user_id: int,
        *,
        network_id: int | None = None,
        token_id: int | None = None,
        search: str | None = None,
        limit: int = 50,
    ) -> list[tuple[SavedRecipient, SupportedNetwork, SupportedToken]]:
        stmt = (
            select(SavedRecipient, SupportedNetwork, SupportedToken)
            .join(SupportedNetwork, SupportedNetwork.id == SavedRecipient.network_id)
            .join(
                SupportedToken,
                (SupportedToken.id == SavedRecipient.token_id)
                & (SupportedToken.network_id == SavedRecipient.network_id),
            )
            .where(SavedRecipient.user_id == user_id)
            .order_by(func.lower(SavedRecipient.name), SavedRecipient.id)
            .limit(max(1, min(limit, 100)))
        )
        if network_id is not None:
            stmt = stmt.where(SavedRecipient.network_id == network_id)
        if token_id is not None:
            stmt = stmt.where(SavedRecipient.token_id == token_id)
        if search:
            stmt = stmt.where(SavedRecipient.name.ilike(f"%{search.strip()}%"))
        result = await self.session.execute(stmt)
        return list(result.tuples())

    async def get_owned(
        self, user_id: int, recipient_id: int
    ) -> SavedRecipient | None:
        return await self.session.scalar(
            select(SavedRecipient).where(
                SavedRecipient.id == recipient_id,
                SavedRecipient.user_id == user_id,
            )
        )

    async def add(
        self,
        *,
        user_id: int,
        network_key: str,
        symbol: str,
        name: str,
        address: str,
    ) -> SavedRecipient:
        network, token = await self._supported_asset(network_key, symbol)
        clean_name = self._clean_name(name)
        canonical_address = self.validate_address(network, address)
        await self._lock_owner(user_id)
        if await self._name_exists(
            user_id, network.id, token.id, clean_name
        ):
            raise ValueError(
                "A recipient with this name already exists for this asset and network."
            )
        recipient = SavedRecipient(
            user_id=user_id,
            network_id=network.id,
            token_id=token.id,
            name=clean_name,
            address=canonical_address,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(recipient)
                await self.session.flush()
            await self.session.commit()
        except IntegrityError as exc:
            raise ValueError(
                "A recipient with this name already exists for this asset and network."
            ) from exc
        return recipient

    async def rename(
        self, *, user_id: int, recipient_id: int, name: str
    ) -> SavedRecipient:
        recipient = await self._get_owned_for_update(user_id, recipient_id)
        if recipient is None:
            raise LookupError("Recipient not found.")
        clean_name = self._clean_name(name)
        await self._lock_owner(user_id)
        if await self._name_exists(
            user_id,
            recipient.network_id,
            recipient.token_id,
            clean_name,
            exclude_id=recipient.id,
        ):
            raise ValueError(
                "A recipient with this name already exists for this asset and network."
            )
        try:
            async with self.session.begin_nested():
                recipient.name = clean_name
                await self.session.flush()
            await self.session.commit()
        except IntegrityError as exc:
            raise ValueError(
                "A recipient with this name already exists for this asset and network."
            ) from exc
        return recipient

    async def update_address(
        self, *, user_id: int, recipient_id: int, address: str
    ) -> SavedRecipient:
        recipient = await self._get_owned_for_update(user_id, recipient_id)
        if recipient is None:
            raise LookupError("Recipient not found.")
        network = await self.session.get(SupportedNetwork, recipient.network_id)
        if network is None:
            raise LookupError("Recipient network not found.")
        recipient.address = self.validate_address(network, address)
        await self.session.flush()
        await self.session.commit()
        return recipient

    async def delete(self, *, user_id: int, recipient_id: int) -> bool:
        recipient = await self._get_owned_for_update(user_id, recipient_id)
        if recipient is None:
            return False
        await self.session.delete(recipient)
        await self.session.flush()
        await self.session.commit()
        return True

    async def _supported_asset(
        self, network_key: str, symbol: str
    ) -> tuple[SupportedNetwork, SupportedToken]:
        network = await self.session.scalar(
            select(SupportedNetwork).where(
                SupportedNetwork.key == network_key,
                SupportedNetwork.is_active.is_(True),
                SupportedNetwork.is_testnet.is_(self.settings.is_testnet),
            )
        )
        if network is None:
            raise ValueError("Network is unavailable.")
        if network.network_family == "tron":
            raise ValueError("TRON recipients are not available for transfer operations.")
        token = await self.session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                func.upper(SupportedToken.symbol) == symbol.upper(),
                SupportedToken.is_active.is_(True),
            )
        )
        if token is None:
            raise ValueError("Asset is unavailable on this network.")
        if token.kind != AssetKind.NATIVE and not token.contract_address:
            raise ValueError("This asset is not configured for this network.")
        return network, token

    async def _lock_owner(self, user_id: int) -> None:
        owner_id = await self.session.scalar(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        if owner_id is None:
            raise LookupError("User not found.")

    async def _get_owned_for_update(
        self, user_id: int, recipient_id: int
    ) -> SavedRecipient | None:
        return await self.session.scalar(
            select(SavedRecipient)
            .where(
                SavedRecipient.id == recipient_id,
                SavedRecipient.user_id == user_id,
            )
            .with_for_update()
        )

    async def _name_exists(
        self,
        user_id: int,
        network_id: int,
        token_id: int,
        name: str,
        *,
        exclude_id: int | None = None,
    ) -> bool:
        stmt = select(SavedRecipient.id).where(
            SavedRecipient.user_id == user_id,
            SavedRecipient.network_id == network_id,
            SavedRecipient.token_id == token_id,
            func.lower(SavedRecipient.name) == name.lower(),
        )
        if exclude_id is not None:
            stmt = stmt.where(SavedRecipient.id != exclude_id)
        return await self.session.scalar(stmt) is not None

    @staticmethod
    def _clean_name(name: str) -> str:
        clean = name.strip()
        if not clean or len(clean) > 64 or any(ord(char) < 32 for char in clean):
            raise ValueError("Name must contain 1 to 64 printable characters.")
        return clean

    def validate_address(self, network: SupportedNetwork, address: str) -> str:
        clean = address.strip()
        if not clean or len(clean) > 255:
            raise ValueError("Address is empty or too long.")
        if network.network_family == "tron":
            from app.services.tron_wallet import validate_tron_address

            return validate_tron_address(clean)
        from app.blockchain.services.registry import AdapterRegistry

        adapter = AdapterRegistry(self.settings).get(
            network.key, network.chain_id, network.native_symbol
        )
        return adapter.validate_address(clean)

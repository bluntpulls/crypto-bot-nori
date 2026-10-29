"""Wallet creation and encrypted key handling (EVM + Solana)."""

from __future__ import annotations

import base58
from eth_account import Account
from solders.keypair import Keypair
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.security import KeyVault
from app.database.enums import WalletMode
from app.database.models import User, Wallet, WalletAddress
from app.database.repositories import AuditRepository, NetworkRepository, WalletRepository

logger = get_logger(__name__)
Account.enable_unaudited_hdwallet_features()


class WalletService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        adapters: AdapterRegistry,
    ) -> None:
        self.session = session
        self.settings = settings
        self.adapters = adapters
        self.wallets = WalletRepository(session)
        self.networks = NetworkRepository(session)
        self.audit = AuditRepository(session)

    async def ensure_user_wallet(self, user: User) -> Wallet:
        existing = await self.wallets.get_active_for_user(user.id)
        if existing:
            await self._ensure_network_addresses(existing)
            refreshed = await self.wallets.get_active_for_user(user.id)
            assert refreshed is not None
            return refreshed
        if self.settings.custodial_enabled:
            return await self._create_custodial(user)
        raise RuntimeError(
            "Custodial mode is disabled. Enable CUSTODIAL_ENABLED=true to create spendable wallets, "
            "or import a watch-only address."
        )

    async def _ensure_network_addresses(self, wallet: Wallet) -> None:
        """Backfill Solana (and any new networks) for wallets created earlier."""
        networks = await self.networks.list_active(self.settings.is_testnet)
        have = {item.network_id for item in wallet.addresses}
        vault = KeyVault(self.settings) if self.settings.custodial_enabled else None
        changed = False

        for network in networks:
            if network.id in have:
                continue
            if network.key == "solana":
                if wallet.mode != WalletMode.CUSTODIAL or vault is None:
                    continue
                if not wallet.encrypted_solana_key:
                    sol = Keypair()
                    wallet.encrypted_solana_key = vault.encrypt(base58.b58encode(bytes(sol)).decode())
                sol_secret = vault.decrypt(wallet.encrypted_solana_key)
                address = str(Keypair.from_bytes(base58.b58decode(sol_secret)).pubkey())
            else:
                if not wallet.encrypted_private_key:
                    continue
                # Same EVM address for all EVM networks
                evm_address = None
                for item in wallet.addresses:
                    if item.address.startswith("0x"):
                        evm_address = item.address
                        break
                if not evm_address:
                    continue
                address = evm_address
            await self.wallets.add_address(
                WalletAddress(
                    wallet_id=wallet.id,
                    network_id=network.id,
                    address=address,
                    last_scanned_block=0,
                )
            )
            changed = True
        if changed:
            await self.session.commit()

    async def _create_custodial(self, user: User) -> Wallet:
        vault = KeyVault(self.settings)
        account = Account.create()
        sol = Keypair()
        encrypted = vault.encrypt(account.key.hex())
        encrypted_sol = vault.encrypt(base58.b58encode(bytes(sol)).decode())
        wallet = Wallet(
            user_id=user.id,
            mode=WalletMode.CUSTODIAL,
            encrypted_private_key=encrypted,
            encrypted_solana_key=encrypted_sol,
            label="primary",
            is_active=True,
        )
        await self.wallets.create(wallet)

        networks = await self.networks.list_active(self.settings.is_testnet)
        evm_address = account.address
        sol_address = str(sol.pubkey())
        for network in networks:
            address = sol_address if network.key == "solana" else evm_address
            await self.wallets.add_address(
                WalletAddress(
                    wallet_id=wallet.id,
                    network_id=network.id,
                    address=address,
                    last_scanned_block=0,
                )
            )
        await self.audit.add(user.id, "wallet_created", f"mode=custodial wallet_id={wallet.id}")
        await self.session.commit()
        logger.info("wallet_created", user_id=user.id, wallet_id=wallet.id, mode="custodial")
        created = await self.wallets.get_active_for_user(user.id)
        assert created is not None
        return created

    async def import_watch_only(self, user: User, address: str, network_key: str) -> Wallet:
        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Unknown network")
        adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
        checksum = adapter.validate_address(address)

        wallet = Wallet(
            user_id=user.id,
            mode=WalletMode.WATCH_ONLY,
            encrypted_private_key=None,
            encrypted_solana_key=None,
            label="watch",
            is_active=True,
        )
        await self.wallets.create(wallet)
        await self.wallets.add_address(
            WalletAddress(
                wallet_id=wallet.id,
                network_id=network.id,
                address=checksum,
                last_scanned_block=0,
            )
        )
        await self.audit.add(user.id, "wallet_imported", f"mode=watch_only network={network_key}")
        await self.session.commit()
        created = await self.wallets.get_active_for_user(user.id)
        assert created is not None
        return created

    def unlock_private_key(self, wallet: Wallet) -> str:
        if wallet.mode != WalletMode.CUSTODIAL or not wallet.encrypted_private_key:
            raise PermissionError("Wallet cannot sign transactions")
        if not self.settings.custodial_enabled:
            raise PermissionError("Custodial withdrawals are disabled")
        return KeyVault(self.settings).decrypt(wallet.encrypted_private_key)

    def unlock_solana_key(self, wallet: Wallet) -> str:
        if wallet.mode != WalletMode.CUSTODIAL or not wallet.encrypted_solana_key:
            raise PermissionError("Solana wallet cannot sign transactions")
        if not self.settings.custodial_enabled:
            raise PermissionError("Custodial withdrawals are disabled")
        return KeyVault(self.settings).decrypt(wallet.encrypted_solana_key)

    def address_for_network(self, wallet: Wallet, network_id: int) -> str | None:
        for item in wallet.addresses:
            if item.network_id == network_id:
                return item.address
        return None

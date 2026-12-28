"""Wallet creation and encrypted key handling (EVM, Solana, and TRON provisioning)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import base58
from eth_account import Account
from solders.keypair import Keypair
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.mainnet_networks import (
    evm_mainnet_identity,
    is_evm_mainnet_network,
    is_solana_mainnet_network,
)
from app.core.security import KeyVault
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    is_tron_mainnet_network,
)
from app.database.enums import AssetKind, UserStatus, WalletMode
from app.database.models import SupportedNetwork, SupportedToken, User, Wallet, WalletAddress
from app.database.repositories import AuditRepository, NetworkRepository, WalletRepository
from app.services.customer_asset_policy import is_supported_customer_usdt
from app.services.mainnet_asset_registry import (
    asset_route_for,
    asset_route_identity_matches,
    asset_route_matches,
)
from app.services.tron_wallet import (
    generate_tron_keypair,
    tron_address_from_private_key,
    validate_tron_address,
)

logger = get_logger(__name__)
Account.enable_unaudited_hdwallet_features()


def available_wallet_routes(
    networks: list[SupportedNetwork],
    settings: Settings,
    adapters: AdapterRegistry,
) -> list[tuple[SupportedNetwork, SupportedToken]]:
    routes = []
    for network in networks:
        tron_mainnet = network.key == TRON_MAINNET_NETWORK_KEY
        solana_mainnet = is_solana_mainnet_network(network)
        if (
            not network.is_active
            or network.is_testnet != settings.is_testnet
            or network.network_family not in {"evm", "solana", "tron"}
            or (
                network.network_family == "tron"
                and (
                    network.key not in {"tron_shasta", TRON_MAINNET_NETWORK_KEY}
                    or network.chain_id is not None
                )
            )
            or (
                network.network_family != "tron"
                and network.chain_id is None
            )
        ):
            continue
        if tron_mainnet and (
            settings.is_testnet or not is_tron_mainnet_network(network)
        ):
            continue
        try:
            mainnet_identity = evm_mainnet_identity(network.key)
            rpc_url = ""
            if mainnet_identity is not None:
                if not is_evm_mainnet_network(network):
                    continue
                rpc_urls = settings.mainnet_rpc_urls_for(mainnet_identity[0])
                if not rpc_urls:
                    continue
                adapter = adapters.get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                )
            elif solana_mainnet:
                if not settings.mainnet_rpc_urls_for("solana"):
                    continue
                adapter = adapters.get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                )
            elif tron_mainnet:
                if not settings.tron_mainnet_rpc_url or not settings.tron_mainnet_secondary_rpc_url:
                    continue
                adapter = adapters.get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                )
            else:
                rpc_url = settings.rpc_for(network.key)
                adapter = adapters.get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                )
        except (KeyError, ValueError):
            continue
        if tron_mainnet:
            if not callable(getattr(adapter, "get_balance", None)) or not callable(
                getattr(adapter, "get_token_balance", None)
            ):
                continue
        elif (
            (
                mainnet_identity is None
                and not solana_mainnet
                and not rpc_url
            )
            or not callable(getattr(adapter, "get_balance", None))
            or not callable(getattr(adapter, "estimate_fee", None))
            or not callable(getattr(adapter, "send_transaction", None))
        ):
            continue
        for token in network.tokens:
            if not token.is_active or token.decimals <= 0:
                continue
            if solana_mainnet and not is_supported_customer_usdt(
                network,
                token,
                settings,
            ):
                continue
            if token.kind == AssetKind.NATIVE:
                if (
                    token.symbol.upper() != network.native_symbol.upper()
                    or token.contract_address is not None
                ):
                    continue
            elif token.kind == AssetKind.ERC20:
                if (
                    network.network_family != "evm"
                    or not token.contract_address
                    or not callable(getattr(adapter, "get_token_balance", None))
                ):
                    continue
                try:
                    adapter.validate_address(token.contract_address)
                except ValueError:
                    continue
            elif token.kind == AssetKind.TRC20:
                if (
                    network.network_family != "tron"
                    or network.key not in {"tron_shasta", TRON_MAINNET_NETWORK_KEY}
                    or not token.contract_address
                    or not callable(getattr(adapter, "get_token_balance", None))
                ):
                    continue
                try:
                    adapter.validate_address(token.contract_address)
                except ValueError:
                    continue
            elif token.kind == AssetKind.SPL:
                if (
                    not solana_mainnet
                    or not token.contract_address
                    or not callable(getattr(adapter, "get_token_balance", None))
                ):
                    continue
                try:
                    adapter.validate_address(token.contract_address)
                except ValueError:
                    continue
            else:
                continue
            if mainnet_identity is not None:
                asset_route = asset_route_for(
                    mainnet_identity[0],
                    token.symbol,
                    settings,
                )
                route_matches = (
                    asset_route_matches
                    if mainnet_identity[0] == "ethereum"
                    else asset_route_identity_matches
                )
                if not route_matches(
                    asset_route,
                    kind=token.kind,
                    contract_address=token.contract_address,
                    decimals=token.decimals,
                ):
                    continue
            elif tron_mainnet:
                asset_route = asset_route_for(
                    network.key,
                    token.symbol,
                    settings,
                )
                if not asset_route_matches(
                    asset_route,
                    kind=token.kind,
                    contract_address=token.contract_address,
                    decimals=token.decimals,
                ):
                    continue
            elif solana_mainnet:
                asset_route = asset_route_for(
                    network.key,
                    token.symbol,
                    settings,
                )
                if not asset_route_matches(
                    asset_route,
                    kind=token.kind,
                    contract_address=token.contract_address,
                    decimals=token.decimals,
                ):
                    continue
            routes.append((network, token))
    return routes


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

    def validate_financial_wallet(
        self,
        wallet: Wallet | None,
        *,
        user_id: int,
    ) -> Wallet:
        if wallet is None:
            raise PermissionError("Wallet not found")
        if wallet.user_id != user_id:
            raise PermissionError("Wallet does not belong to the authenticated user")
        if not wallet.is_active or wallet.status != "active":
            raise PermissionError("Archived wallets cannot execute financial operations")
        if wallet.mode != WalletMode.CUSTODIAL:
            raise PermissionError("Watch-only wallets cannot send")
        if not self.settings.custodial_enabled:
            raise PermissionError("Custodial withdrawals are disabled")
        return wallet

    @staticmethod
    def validate_wallet_route(
        wallet: Wallet,
        *,
        network_id: int,
        asset_token_id: int,
    ) -> None:
        wallet_network_id = getattr(wallet, "network_id", None)
        if wallet_network_id is not None and (
            wallet_network_id != network_id
            or getattr(wallet, "asset_token_id", None) != asset_token_id
        ):
            raise ValueError("Selected wallet is scoped to another asset or network")

    async def provision_tron_address(self, wallet_id: int, user_id: int) -> str:
        private_key = ""
        try:
            user = await self.session.scalar(
                select(User)
                .where(User.id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if user is None:
                raise LookupError("User not found")
            if user.status != UserStatus.ACTIVE:
                raise PermissionError("Account is blocked")

            wallet = await self.wallets.get_owned_for_update(wallet_id, user_id)
            if wallet is None:
                raise LookupError("Wallet not found")
            self.validate_financial_wallet(wallet, user_id=user_id)
            if wallet.wallet_type != "custodial":
                raise PermissionError("TRON provisioning requires a custodial wallet")
            if not self.settings.is_testnet:
                raise PermissionError("TRON provisioning is testnet-only")
            self.settings.rpc_for("tron_shasta")

            network = await self.networks.get_by_key("tron_shasta")
            if (
                network is None
                or network.network_family != "tron"
                or not network.is_testnet
            ):
                raise RuntimeError("TRON Shasta network is not configured")
            native_token = await self.networks.get_token(network.id, "TRX")
            if (
                native_token is None
                or not native_token.is_active
                or native_token.kind != AssetKind.NATIVE
            ):
                raise RuntimeError("TRON Shasta native asset is not configured")
            if wallet.network_id is not None:
                self.validate_wallet_route(
                    wallet,
                    network_id=network.id,
                    asset_token_id=native_token.id,
                )

            tron_addresses = [
                address
                for address in wallet.addresses
                if address.network_id == network.id
            ]
            if wallet.encrypted_tron_key or tron_addresses:
                if not wallet.encrypted_tron_key or len(tron_addresses) != 1:
                    raise RuntimeError("Stored TRON wallet material is inconsistent")
                private_key = KeyVault(self.settings).decrypt(
                    wallet.encrypted_tron_key
                )
                canonical_address = validate_tron_address(tron_addresses[0].address)
                if tron_address_from_private_key(private_key) != canonical_address:
                    raise RuntimeError("Stored TRON wallet material is inconsistent")
                await self.session.commit()
                return canonical_address

            now = datetime.now(UTC)
            latest = await self.wallets.latest_address_created_at(user_id, network.id)
            if latest is not None:
                latest_aware = (
                    latest if latest.tzinfo else latest.replace(tzinfo=UTC)
                )
                if now - latest_aware < timedelta(
                    seconds=self.settings.wallet_create_cooldown_seconds
                ):
                    raise ValueError("TRON provisioning cooldown is active")

            since = now - timedelta(days=1)
            provisioned_today = await self.wallets.count_addresses_created_since(
                user_id,
                network.id,
                since,
            )
            if provisioned_today >= self.settings.max_wallet_creations_per_day:
                raise ValueError("Maximum daily TRON provisioning limit reached")
            if provisioned_today >= self.settings.wallet_create_rate_limit:
                raise ValueError("TRON provisioning rate limit reached")

            private_key, address = generate_tron_keypair()
            address = validate_tron_address(address)
            if tron_address_from_private_key(private_key) != address:
                raise RuntimeError("Generated TRON wallet material is inconsistent")

            wallet.encrypted_tron_key = KeyVault(self.settings).encrypt(private_key)
            await self.session.flush()
            await self.wallets.add_address(
                WalletAddress(
                    wallet_id=wallet.id,
                    network_id=network.id,
                    address=address,
                    last_scanned_block=0,
                    deposit_scan_state="backfill_required",
                )
            )
            await self.audit.add(
                user.id,
                "tron_address_provisioned",
                f"wallet_id={wallet.id} network=tron_shasta",
            )
            await self.session.commit()
            return address
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.error(
                "tron_address_provisioning_database_error",
                user_id=user_id,
                wallet_id=wallet_id,
                error_type=type(exc).__name__,
            )
            raise RuntimeError("TRON address provisioning failed") from None
        except Exception:
            await self.session.rollback()
            raise
        finally:
            private_key = ""

    async def ensure_user_wallet(self, user: User) -> Wallet:
        existing = await self.wallets.get_active_for_user(user.id)
        if existing:
            return existing
        raise LookupError("Create and select a wallet before continuing")

    async def ensure_default_tron_mainnet_wallet(self, user: User) -> Wallet:
        existing = await self.wallets.get_active_for_user(user.id)
        if existing is not None:
            addresses = await self.wallets.list_for_user(user.id)
            if any(
                address.network_id == wallet.network_id
                and getattr(address.network, "key", None) == TRON_MAINNET_NETWORK_KEY
                for wallet in addresses
                for address in wallet.addresses
            ):
                return existing

        if self.settings.is_testnet:
            raise LookupError("TRON Mainnet default wallet is only available in Mainnet mode")

        network = await self.networks.get_by_key(TRON_MAINNET_NETWORK_KEY)
        if network is None or not network.is_active or network.is_testnet:
            raise LookupError("TRON Mainnet customer route is not activated")
        token = await self.networks.get_token(network.id, "USDT")
        if token is None or not token.is_active:
            raise LookupError("TRON Mainnet USDT customer route is not activated")

        return await self.create_wallet(
            user,
            name="Main",
            idempotency_key=f"tron-mainnet-default:{user.telegram_id}",
            network_key=TRON_MAINNET_NETWORK_KEY,
            asset_token_id=token.id,
            select_new=True,
        )

    async def get_selected_wallet(self, user_id: int) -> Wallet | None:
        return await self.wallets.get_active_for_user(user_id)

    async def require_wallet_for_route(
        self,
        user_id: int,
        *,
        network_id: int,
        asset_token_id: int,
    ) -> Wallet:
        selected = await self.wallets.get_active_for_user(user_id)
        candidates = await self.wallets.list_for_user(user_id)
        matching = [
            wallet
            for wallet in candidates
            if (
                wallet.network_id == network_id
                and wallet.asset_token_id == asset_token_id
            )
            or (
                wallet.network_id is None
                and any(
                    address.network_id == network_id
                    for address in wallet.addresses
                )
            )
        ]
        if not matching:
            raise LookupError(
                "No wallet is available for this asset and network. Create one first."
            )
        if selected is not None and any(wallet.id == selected.id for wallet in matching):
            return selected
        raise LookupError(
            "Select a wallet for this asset and network before continuing."
        )

    async def create_wallet(
        self,
        user: User,
        *,
        name: str | None = None,
        idempotency_key: str | None = None,
        network_key: str | None = None,
        asset_token_id: int | None = None,
        select_new: bool = False,
    ) -> Wallet:
        if not self.settings.custodial_enabled:
            raise PermissionError("Custodial wallet creation is disabled")

        locked_user = await self.session.scalar(
            select(User)
            .where(User.id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_user is None:
            raise LookupError("User not found")
        if locked_user.status != UserStatus.ACTIVE:
            raise PermissionError("Account is blocked")

        if idempotency_key:
            existing = await self.wallets.get_by_idempotency(idempotency_key)
            if existing and existing.user_id == user.id:
                if name is not None and existing.label != name.strip():
                    raise ValueError(
                        "Idempotency key was already used for another wallet"
                    )
                if network_key is not None and asset_token_id is not None:
                    networks = await self.networks.list_active(self.settings.is_testnet)
                    requested_network = next(
                        (network for network in networks if network.key == network_key),
                        None,
                    )
                    if (
                        requested_network is None
                        or existing.network_id != requested_network.id
                        or existing.asset_token_id != asset_token_id
                    ):
                        raise ValueError(
                            "Idempotency key was already used for another wallet"
                        )
                return existing
            if existing:
                raise PermissionError("Idempotency key belongs to another user")

        active_count = await self.wallets.count_active_for_user(user.id)
        if active_count >= self.settings.max_wallets_per_user:
            raise ValueError("Maximum wallet count reached")

        now = datetime.now(UTC)
        latest = await self.wallets.latest_created_at(user.id)
        if latest is not None:
            latest_aware = (
                latest if latest.tzinfo else latest.replace(tzinfo=UTC)
            )
            if now - latest_aware < timedelta(
                seconds=self.settings.wallet_create_cooldown_seconds
            ):
                raise ValueError("Wallet creation cooldown is active")

        since = now - timedelta(days=1)
        created_today = await self.wallets.count_created_since(user.id, since)
        if created_today >= self.settings.max_wallet_creations_per_day:
            raise ValueError("Maximum daily wallet creations reached")
        if created_today >= self.settings.wallet_create_rate_limit:
            raise ValueError("Wallet creation rate limit reached")

        existing_wallets = await self.wallets.list_for_user(user.id)
        existing_names = {wallet.label.casefold() for wallet in existing_wallets}
        if name is None:
            generated_number = active_count + 1
            clean_name = f"Wallet {generated_number}"
            while clean_name.casefold() in existing_names:
                generated_number += 1
                clean_name = f"Wallet {generated_number}"
        else:
            clean_name = name.strip()
        if not 1 <= len(clean_name) <= 64 or any(
            ord(character) < 32 or ord(character) == 127
            for character in clean_name
        ):
            raise ValueError("Wallet name must contain 1 to 64 printable characters")
        if clean_name.casefold() in existing_names:
            raise ValueError("A wallet with this name already exists")

        try:
            networks = await self.networks.list_active(self.settings.is_testnet)
            available_routes = available_wallet_routes(
                networks,
                self.settings,
                self.adapters,
            )
            selected_network = next(
                (
                    network
                    for network, _token in available_routes
                    if network.key == network_key
                ),
                None,
            )
            if network_key is None:
                default_route = next(
                    (
                        (network, token)
                        for network, token in available_routes
                        if token.kind == AssetKind.NATIVE
                    ),
                    None,
                )
                if default_route is None:
                    raise ValueError("No supported wallet routes are configured")
                selected_network, selected_token = default_route
            else:
                if selected_network is None:
                    raise ValueError("Selected network is not available for wallets")
                selected_token = next(
                    (
                        token
                        for network, token in available_routes
                        if network.id == selected_network.id
                        and (
                            token.id == asset_token_id
                            if asset_token_id is not None
                            else token.kind == AssetKind.NATIVE
                        )
                    ),
                    None,
                )
                if selected_token is None:
                    raise ValueError("Selected asset is not available on this network")
            if asset_token_id is not None and selected_token.id != asset_token_id:
                raise ValueError("Selected asset is not available on this network")

            if select_new and active_count:
                for existing_wallet in existing_wallets:
                    existing_wallet.is_selected = False
                await self.session.flush()

            vault = KeyVault(self.settings)
            encrypted_private_key = None
            encrypted_solana_key = None
            encrypted_tron_key = None
            if selected_network.network_family == "evm":
                account = Account.create()
                address = account.address
                encrypted_private_key = vault.encrypt(account.key.hex())
            elif selected_network.network_family == "solana":
                sol = Keypair()
                address = str(sol.pubkey())
                encrypted_solana_key = vault.encrypt(
                    base58.b58encode(bytes(sol)).decode()
                )
            elif selected_network.network_family == "tron":
                if (
                    selected_token.symbol.upper() != "TRX"
                    and not (
                        selected_token.symbol.upper() == "USDT"
                        and selected_token.kind == AssetKind.TRC20
                    )
                ):
                    raise ValueError("Unsupported TRON wallet asset")
                private_key, address = generate_tron_keypair()
                address = validate_tron_address(address)
                if tron_address_from_private_key(private_key) != address:
                    raise RuntimeError("Generated TRON wallet material is inconsistent")
                encrypted_tron_key = vault.encrypt(private_key)
            else:
                raise ValueError("Selected network is not available for wallets")

            wallet = Wallet(
                user_id=user.id,
                network_id=selected_network.id,
                asset_token_id=selected_token.id,
                mode=WalletMode.CUSTODIAL,
                encrypted_private_key=encrypted_private_key,
                encrypted_solana_key=encrypted_solana_key,
                encrypted_tron_key=encrypted_tron_key,
                label=clean_name,
                status="active",
                wallet_type="custodial",
                is_selected=select_new or active_count == 0,
                creation_idempotency_key=idempotency_key,
                is_active=True,
            )
            await self.wallets.create(wallet)
            await self.wallets.add_address(
                WalletAddress(
                    wallet_id=wallet.id,
                    network_id=selected_network.id,
                    address=address,
                    last_scanned_block=0,
                    deposit_scan_state=(
                        "pending_bootstrap"
                        if selected_network.network_family == "evm"
                        else "backfill_required"
                    ),
                )
            )

            await self.audit.add(
                user.id,
                "wallet_created",
                f"mode=custodial wallet_id={wallet.id}",
            )
            await self.session.commit()
            wallet = await self.wallets.get_owned(wallet.id, user.id)
            if wallet is None:
                raise RuntimeError("Created wallet could not be reloaded")
            logger.info(
                "wallet_created",
                user_id=user.id,
                wallet_id=wallet.id,
                mode="custodial",
            )
            return wallet
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.error(
                "wallet_creation_database_error",
                user_id=user.id,
                error_type=type(exc).__name__,
            )
            raise RuntimeError("Wallet creation database operation failed") from None
        except Exception:
            await self.session.rollback()
            raise

    async def list_wallets(self, user_id: int, include_archived: bool = False) -> list[Wallet]:
        return await self.wallets.list_for_user(user_id, include_archived)

    async def get_wallet(self, wallet_id: int, user_id: int) -> Wallet | None:
        return await self.wallets.get_owned(wallet_id, user_id)

    async def select_wallet(self, wallet_id: int, user_id: int) -> Wallet:
        await self.session.execute(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        wallet = await self.wallets.get_owned(wallet_id, user_id)
        if wallet is None:
            raise LookupError("Wallet not found")
        if wallet.status != "active" or not wallet.is_active:
            raise ValueError("Archived wallets cannot be selected")
        rows = await self.wallets.list_for_user(user_id)
        for row in rows:
            if row.id != wallet_id:
                row.is_selected = False
        await self.session.flush()
        wallet.is_selected = True
        await self.session.commit()
        await self.session.refresh(wallet)
        return wallet

    async def rename_wallet(self, wallet_id: int, user_id: int, name: str) -> Wallet:
        await self.session.execute(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        wallet = await self.wallets.get_owned(wallet_id, user_id)
        if wallet is None:
            raise LookupError("Wallet not found")
        clean_name = name.strip()
        if not 1 <= len(clean_name) <= 64 or any(
            ord(character) < 32 or ord(character) == 127
            for character in clean_name
        ):
            raise ValueError("Wallet name must contain 1 to 64 printable characters")
        existing_wallets = await self.wallets.list_for_user(user_id)
        if any(
            item.id != wallet_id and item.label.casefold() == clean_name.casefold()
            for item in existing_wallets
        ):
            raise ValueError("A wallet with this name already exists")
        wallet.label = clean_name
        await self.session.commit()
        await self.session.refresh(wallet)
        return wallet

    async def archive_wallet(self, wallet_id: int, user_id: int) -> Wallet:
        await self.session.execute(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        wallet = await self.wallets.get_owned(wallet_id, user_id)
        if wallet is None:
            raise LookupError("Wallet not found")
        if wallet.status == "archived" or not wallet.is_active:
            return wallet
        was_selected = wallet.is_selected
        wallet.status = "archived"
        wallet.is_active = False
        wallet.is_selected = False
        if was_selected:
            await self.session.flush()
            remaining = await self.wallets.list_for_user(user_id)
            if remaining:
                remaining[0].is_selected = True
        await self.session.commit()
        await self.session.refresh(wallet)
        return wallet

    async def unarchive_wallet(self, wallet_id: int, user_id: int) -> Wallet:
        await self.session.execute(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        wallet = await self.wallets.get_owned(wallet_id, user_id)
        if wallet is None:
            raise LookupError("Wallet not found")
        if wallet.status == "active" and wallet.is_active:
            return wallet
        active_count = await self.wallets.count_active_for_user(user_id)
        if active_count >= self.settings.max_wallets_per_user:
            raise ValueError("Wallet limit reached")
        wallet.status = "active"
        wallet.is_active = True
        if active_count == 0:
            wallet.is_selected = True
        await self.audit.add(user_id, "wallet_unarchived", f"wallet_id={wallet_id}")
        await self.session.commit()
        await self.session.refresh(wallet)
        return wallet

    async def import_custodial_wallet(
        self,
        user: User,
        *,
        network_key: str,
        asset_token_id: int,
        private_key: str,
        name: str | None = None,
    ) -> Wallet:
        if not self.settings.custodial_enabled:
            raise PermissionError("Custodial wallet import is disabled")
        locked_user = await self.session.scalar(
            select(User)
            .where(User.id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_user is None:
            raise LookupError("User not found")
        if locked_user.status != UserStatus.ACTIVE:
            raise PermissionError("Account is blocked")

        network = await self.networks.get_by_key(network_key)
        if network is None or not network.is_active:
            raise ValueError("Network is unavailable")
        token = next((item for item in network.tokens if item.id == asset_token_id), None)
        if token is None or not token.is_active:
            raise ValueError("Selected asset is not available on this network")

        secret = private_key.strip()
        vault = KeyVault(self.settings)
        encrypted_private_key = None
        encrypted_solana_key = None
        encrypted_tron_key = None
        if network.network_family == "evm":
            account = Account.from_key(secret)
            address = account.address
            encrypted_private_key = vault.encrypt(account.key.hex())
        elif network.network_family == "solana":
            raw = base58.b58decode(secret)
            sol = Keypair.from_bytes(raw)
            address = str(sol.pubkey())
            encrypted_solana_key = vault.encrypt(base58.b58encode(bytes(sol)).decode())
        elif network.network_family == "tron":
            address = tron_address_from_private_key(secret)
            encrypted_tron_key = vault.encrypt(secret)
        else:
            raise ValueError("Selected network is not available for wallets")

        existing = await self.session.scalar(
            select(WalletAddress).where(
                WalletAddress.network_id == network.id,
                WalletAddress.address == address,
            )
        )
        if existing is not None:
            raise ValueError("This address is already imported")

        active_count = await self.wallets.count_active_for_user(user.id)
        if active_count >= self.settings.max_wallets_per_user:
            raise ValueError("Wallet limit reached")
        clean_name = (name or f"{token.symbol} wallet").strip()[:64]
        wallet = Wallet(
            user_id=user.id,
            network_id=network.id,
            asset_token_id=token.id,
            mode=WalletMode.CUSTODIAL,
            encrypted_private_key=encrypted_private_key,
            encrypted_solana_key=encrypted_solana_key,
            encrypted_tron_key=encrypted_tron_key,
            label=clean_name,
            status="active",
            wallet_type="custodial",
            is_selected=active_count == 0,
            is_active=True,
        )
        await self.wallets.create(wallet)
        await self.wallets.add_address(
            WalletAddress(
                wallet_id=wallet.id,
                network_id=network.id,
                address=address,
                last_scanned_block=0,
                deposit_scan_state="backfill_required",
            )
        )
        await self.audit.add(
            user.id,
            "wallet_imported",
            f"mode=custodial network={network_key}",
        )
        await self.session.commit()
        imported = await self.wallets.get_owned(wallet.id, user.id)
        if imported is None:
            raise RuntimeError("Imported wallet could not be reloaded")
        return imported

    async def import_watch_only(self, user: User, address: str, network_key: str) -> Wallet:
        if not self.settings.is_testnet:
            raise PermissionError("Watch-only imports are testnet-only")
        locked_user = await self.session.scalar(
            select(User)
            .where(User.id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_user is None:
            raise LookupError("User not found")
        if locked_user.status != UserStatus.ACTIVE:
            raise PermissionError("Account is blocked")

        network = await self.networks.get_by_key(network_key)
        if (
            network is None
            or not network.is_active
            or not network.is_testnet
        ):
            raise ValueError("Network is unavailable")
        adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
        checksum = adapter.validate_address(address)
        active_count = await self.wallets.count_active_for_user(user.id)

        wallet = Wallet(
            user_id=user.id,
            mode=WalletMode.WATCH_ONLY,
            encrypted_private_key=None,
            encrypted_solana_key=None,
            label="watch",
            status="active",
            wallet_type="watch_only",
            is_selected=active_count == 0,
            is_active=True,
        )
        await self.wallets.create(wallet)
        await self.wallets.add_address(
            WalletAddress(
                wallet_id=wallet.id,
                network_id=network.id,
                address=checksum,
                last_scanned_block=0,
                deposit_scan_state="backfill_required",
            )
        )
        await self.audit.add(user.id, "wallet_imported", f"mode=watch_only network={network_key}")
        await self.session.commit()
        imported = await self.wallets.get_owned(wallet.id, user.id)
        if imported is None:
            raise RuntimeError("Imported wallet could not be reloaded")
        return imported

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

    def unlock_tron_key(self, wallet: Wallet) -> str:
        if wallet.mode != WalletMode.CUSTODIAL or not wallet.encrypted_tron_key:
            raise PermissionError("TRON wallet cannot sign transactions")
        if not self.settings.custodial_enabled:
            raise PermissionError("Custodial withdrawals are disabled")
        if not self.settings.is_testnet:
            raise PermissionError(
                "TRON Mainnet private-key signing is disabled; use the external signer"
            )
        return KeyVault(self.settings).decrypt(wallet.encrypted_tron_key)

    def address_for_network(self, wallet: Wallet, network_id: int) -> str | None:
        for item in wallet.addresses:
            if item.network_id == network_id:
                return item.address
        return None

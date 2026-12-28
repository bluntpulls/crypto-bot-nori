"""Background deposit and confirmation watcher."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from aiogram import Bot
from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.blockchain.adapters.ethereum_mainnet import EthereumMainnetProvider
from app.blockchain.adapters.solana import TOKEN_PROGRAM
from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.financial_execution import FinancialExecutionDisabledError
from app.core.logging import get_logger
from app.core.mainnet_networks import (
    EVM_MAINNET_NETWORKS,
    evm_mainnet_identity,
    is_evm_mainnet_network,
    is_solana_mainnet_network,
)
from app.core.redis import get_redis
from app.database.enums import AssetKind, TxDirection, TxStatus
from app.database.models import (
    AuditLog,
    Deposit,
    EthereumWithdrawalExecution,
    FinancialOperation,
    SolanaTokenAccountObservation,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    User,
    WalletAddress,
    Withdrawal,
    WithdrawalRequest,
)
from app.database.repositories import TransactionRepository
from app.database.session import SessionLocal
from app.services.customer_asset_policy import is_customer_usdt_identity
from app.services.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalRecoveryService,
)
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.notification_service import NotificationService
from app.services.price_service import PriceService

logger = get_logger(__name__)

_UNSIGNED_REVIEWED_WITHDRAWAL_TIMEOUT = timedelta(minutes=5)
_SIGNED_REVIEWED_WITHDRAWAL_TIMEOUT = timedelta(minutes=5)
_DEPOSIT_BOOTSTRAP_LOOKBACK = timedelta(minutes=15)
_MAX_NEW_SCAN_BLOCKS_PER_RUN = 40
_SOLANA_TOKEN_PROGRAM_ID = str(TOKEN_PROGRAM)


class WatcherService:
    def __init__(self, settings: Settings, adapters: AdapterRegistry, bot: Bot) -> None:
        self.settings = settings
        self.adapters = adapters
        self.notify = NotificationService(bot, settings)
        self._verified_evm_networks: set[
            tuple[str, int | None, str | None]
        ] = set()
        self._ethereum_mainnet_provider: EthereumMainnetProvider | None = None
        self._evm_mainnet_providers: dict[str, EthereumMainnetProvider] = {}

    async def run_once(self) -> None:
        self._verified_evm_networks = set()
        notification_ids: list[int] = []
        async with SessionLocal() as session:
            addresses = list(
                await session.scalars(
                    select(WalletAddress).options(
                        selectinload(WalletAddress.network),
                        selectinload(WalletAddress.wallet),
                    )
                )
            )
            for address in addresses:
                try:
                    async with session.begin_nested():
                        await self._scan_address(session, address)
                except Exception as exc:
                    logger.warning("scan_failed", address_id=address.id, error=str(exc))
            await self._update_pending(session)
            await self._check_deposit_reorgs(session)
            await self._credit_confirmed_deposits(session)
            notification_ids = await self._pending_deposit_notifications(session)
            await session.commit()
        for deposit_id in notification_ids:
            await self._notify_credited_deposit(deposit_id)

    async def _verify_network_identity(
        self,
        network: SupportedNetwork,
        adapter: object,
    ) -> None:
        if is_solana_mainnet_network(network):
            verify_network_identity = getattr(adapter, "verify_network_identity", None)
            if not callable(verify_network_identity):
                raise RuntimeError("Solana Mainnet adapter cannot verify network identity")
            await verify_network_identity()
            return
        if network.network_family != "evm":
            return
        rpc_url = getattr(adapter, "rpc_url", None)
        if not isinstance(rpc_url, str):
            rpc_url = None
        identity = (network.key, network.chain_id, rpc_url)
        verified_networks = getattr(self, "_verified_evm_networks", None)
        if verified_networks is None:
            verified_networks = set()
            self._verified_evm_networks = verified_networks
        if identity in verified_networks:
            return
        verify_network_identity = getattr(adapter, "verify_network_identity", None)
        if not callable(verify_network_identity):
            raise RuntimeError("EVM adapter cannot verify its RPC chain identity")
        await verify_network_identity()
        verified_networks.add(identity)

    def _adapter_for_network(self, network: SupportedNetwork) -> object:
        identity = evm_mainnet_identity(network.key)
        if identity is None:
            return self.adapters.get(
                network.key,
                network.chain_id,
                network.native_symbol,
            )
        if not is_evm_mainnet_network(network):
            raise RuntimeError(f"{network.key} identity is invalid")
        if network.key == "ethereum_mainnet":
            provider = getattr(self, "_ethereum_mainnet_provider", None)
            if provider is None:
                provider = EthereumMainnetProvider.from_settings(self.settings)
                self._ethereum_mainnet_provider = provider
            return provider
        providers = getattr(self, "_evm_mainnet_providers", None)
        if providers is None:
            providers = {}
            self._evm_mainnet_providers = providers
        provider = providers.get(identity[0])
        if provider is None:
            provider = EthereumMainnetProvider.from_settings(
                self.settings,
                network_key=identity[0],
            )
            providers[identity[0]] = provider
        return provider

    async def _credit_confirmed_deposits(self, session: AsyncSession) -> None:
        deposits = list(
            await session.scalars(
                select(Deposit)
                .join(Transaction, Deposit.transaction_id == Transaction.id)
                .join(
                    SupportedNetwork,
                    Transaction.network_id == SupportedNetwork.id,
                )
                .where(
                    or_(
                        SupportedNetwork.is_testnet.is_(True),
                        and_(
                            SupportedNetwork.key.in_(tuple(EVM_MAINNET_NETWORKS.keys())),
                            SupportedNetwork.network_family == "evm",
                            SupportedNetwork.is_testnet.is_(False),
                        ),
                        and_(
                            SupportedNetwork.key == "solana_mainnet",
                            SupportedNetwork.network_family == "solana",
                            SupportedNetwork.is_testnet.is_(False),
                        ),
                    ),
                    Transaction.direction == TxDirection.DEPOSIT,
                    Transaction.status == TxStatus.CONFIRMED,
                    Deposit.ledger_state == "pending",
                )
                .order_by(Deposit.id)
                .with_for_update(skip_locked=True)
            )
        )
        ledger = FinancialLedgerService(session)
        for deposit in deposits:
            try:
                transaction = await session.get(Transaction, deposit.transaction_id)
                network = (
                    await session.get(SupportedNetwork, transaction.network_id)
                    if transaction is not None
                    else None
                )
                if network is not None and is_evm_mainnet_network(network):
                    await ledger.credit_evm_mainnet_deposit(
                        deposit.id,
                        settings=self.settings,
                        network_key=network.key,
                    )
                elif network is not None and is_solana_mainnet_network(network):
                    await ledger.credit_solana_mainnet_deposit(
                        deposit.id,
                        settings=self.settings,
                    )
                else:
                    await ledger.credit_testnet_deposit(
                        deposit.id,
                        settings=self.settings,
                    )
            except FinancialExecutionDisabledError:
                logger.info(
                    "deposit_credit_disabled",
                    deposit_id=deposit.id,
                )
            except FinancialLedgerConflict as exc:
                deposit.ledger_state = "review_required"
                deposit.credit_error_code = "ledger_invariant_conflict"
                logger.error(
                    "deposit_requires_review",
                    deposit_id=deposit.id,
                    reason=str(exc),
                )
            except LookupError as exc:
                deposit.ledger_state = "review_required"
                deposit.credit_error_code = "ledger_source_missing"
                logger.error(
                    "deposit_source_missing",
                    deposit_id=deposit.id,
                    reason=str(exc),
                )
            else:
                logger.info(
                    "deposit_credited",
                    deposit_id=deposit.id,
                )

    async def _pending_deposit_notifications(
        self,
        session: AsyncSession,
    ) -> list[int]:
        return list(
            await session.scalars(
                select(Deposit.id)
                .join(Transaction, Deposit.transaction_id == Transaction.id)
                .where(
                    Deposit.ledger_state == "credited",
                    Deposit.notified.is_(False),
                    Transaction.direction == TxDirection.DEPOSIT,
                    Transaction.status == TxStatus.CONFIRMED,
                )
                .order_by(Deposit.id)
            )
        )

    async def _notify_credited_deposit(self, deposit_id: int) -> None:
        async with SessionLocal() as session:
            row = await session.execute(
                select(Deposit, Transaction, SupportedNetwork, User)
                .join(Transaction, Deposit.transaction_id == Transaction.id)
                .join(SupportedNetwork, Transaction.network_id == SupportedNetwork.id)
                .join(User, Transaction.user_id == User.id)
                .where(
                    Deposit.id == deposit_id,
                    Deposit.ledger_state == "credited",
                    Deposit.notified.is_(False),
                    Transaction.direction == TxDirection.DEPOSIT,
                    Transaction.status == TxStatus.CONFIRMED,
                )
            )
            result = row.one_or_none()
            if result is None:
                return
            deposit, transaction, network, user = result
            if not transaction.tx_hash:
                return
            fiat_usd, fiat_uah = await self._fiat_values(session, transaction)
            payload = {
                "telegram_id": user.telegram_id,
                "amount": Decimal(transaction.amount),
                "symbol": transaction.asset_symbol,
                "network_name": network.name,
                "tx_hash": transaction.tx_hash,
                "explorer_base": network.explorer_url,
                "fiat_usd": fiat_usd,
                "fiat_uah": fiat_uah,
            }
        sent = await self.notify.notify_deposit(**payload)
        if not sent:
            return
        async with SessionLocal() as session:
            deposit = await session.scalar(
                select(Deposit)
                .where(Deposit.id == deposit_id)
                .with_for_update()
            )
            if deposit is None or deposit.ledger_state != "credited":
                return
            transaction = await session.get(Transaction, deposit.transaction_id)
            if transaction is None or transaction.status != TxStatus.CONFIRMED:
                return
            deposit.notified = True
            await session.commit()

    async def _scan_address(self, session: AsyncSession, wa: WalletAddress) -> None:
        network = wa.network
        is_evm_mainnet = is_evm_mainnet_network(network)
        is_solana_mainnet = is_solana_mainnet_network(network)
        if not network.is_active or (
            not network.is_testnet and not is_evm_mainnet and not is_solana_mainnet
        ):
            return
        scan_state = getattr(wa, "deposit_scan_state", "legacy")
        checkpoint = wa.last_scanned_block
        if scan_state == "backfill_required":
            if (
                is_solana_mainnet
                and type(checkpoint) is int
                and checkpoint <= 0
            ):
                # Newly created or imported Solana Mainnet addresses start as
                # backfill_required. Start watching them from the current
                # finalized slot instead of leaving USDT deposits undetected.
                adapter = self._adapter_for_network(network)
                await self._verify_network_identity(network, adapter)
                latest = await adapter.get_latest_block()
                if isinstance(latest, bool) or not isinstance(latest, int) or latest < 0:
                    raise RuntimeError(
                        "Blockchain adapter returned an invalid latest block"
                    )
                wa.last_scanned_block = latest
                wa.deposit_scan_state = "active"
                logger.info(
                    "solana_mainnet_deposit_scan_started_from_head",
                    address_id=wa.id,
                    network=network.key,
                    checkpoint=latest,
                )
                return
            logger.warning(
                "deposit_scan_backfill_requires_operator",
                address_id=wa.id,
                network=network.key,
                checkpoint=checkpoint,
            )
            return
        if scan_state == "legacy":
            if type(checkpoint) is not int or checkpoint <= 0:
                wa.deposit_scan_state = "backfill_required"
                logger.warning(
                    "deposit_scan_backfill_required",
                    address_id=wa.id,
                    network=network.key,
                    reason="legacy_checkpoint_missing",
                )
                return
        elif scan_state == "pending_bootstrap":
            if network.network_family != "evm":
                wa.deposit_scan_state = "backfill_required"
                logger.warning(
                    "deposit_scan_backfill_required",
                    address_id=wa.id,
                    network=network.key,
                    reason="timestamp_bootstrap_unsupported",
                )
                return
            created_at = getattr(wa, "created_at", None)
            if not isinstance(created_at, datetime):
                wa.deposit_scan_state = "backfill_required"
                logger.warning(
                    "deposit_scan_backfill_required",
                    address_id=wa.id,
                    network=network.key,
                    reason="bootstrap_metadata_missing",
                )
                return
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
        elif scan_state not in {"bootstrapping", "active"}:
            raise RuntimeError(f"Unknown deposit scan state: {scan_state}")

        adapter = self._adapter_for_network(network)
        await self._verify_network_identity(network, adapter)
        latest = await adapter.get_latest_block()
        if isinstance(latest, bool) or not isinstance(latest, int) or latest < 0:
            raise RuntimeError("Blockchain adapter returned an invalid latest block")
        if scan_state == "pending_bootstrap":
            if network.network_family == "evm":
                get_block_number_at_or_before = getattr(
                    adapter, "get_block_number_at_or_before", None
                )
                if not callable(get_block_number_at_or_before):
                    wa.deposit_scan_state = "backfill_required"
                    logger.warning(
                        "deposit_scan_backfill_required",
                        address_id=wa.id,
                        network=network.key,
                        reason="timestamp_bootstrap_unsupported",
                    )
                    return
                cutoff = int((created_at - _DEPOSIT_BOOTSTRAP_LOOKBACK).timestamp())
                bootstrap_block = await get_block_number_at_or_before(
                    cutoff,
                    latest_block=latest,
                )
            if (
                isinstance(bootstrap_block, bool)
                or not isinstance(bootstrap_block, int)
                or bootstrap_block < 0
                or bootstrap_block > latest
            ):
                raise RuntimeError("Blockchain adapter returned an invalid bootstrap block")
            wa.last_scanned_block = bootstrap_block
            wa.deposit_scan_state = "bootstrapping"
            checkpoint = bootstrap_block

        reorg_window = max(network.confirmations * 2, 30)
        from_block = max(checkpoint - reorg_window, 0)
        scan_end = min(latest, checkpoint + _MAX_NEW_SCAN_BLOCKS_PER_RUN)
        if from_block >= latest:
            if (
                scan_state in {"pending_bootstrap", "bootstrapping"}
                and checkpoint >= latest
            ):
                wa.deposit_scan_state = "active"
                logger.info(
                    "deposit_scan_bootstrap_complete",
                    address_id=wa.id,
                    network=network.key,
                    checkpoint=checkpoint,
                )
            return

        native_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.kind == AssetKind.NATIVE,
                SupportedToken.is_active.is_(True),
            )
        )
        if native_token is None:
            raise RuntimeError(f"Active native asset is not configured for network {network.key}")
        if not 0 <= native_token.decimals <= 18:
            raise RuntimeError("Native asset has invalid decimal precision")
        tokens = list(
            await session.scalars(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.kind.in_((AssetKind.ERC20, AssetKind.TRC20, AssetKind.SPL)),
                    SupportedToken.is_active.is_(True),
                )
            )
        )
        if is_solana_mainnet:
            tokens = [
                token
                for token in tokens
                if is_customer_usdt_identity(network, token, self.settings)
            ]
        solana_block_hashes: dict[int, str] = {}

        async def set_event_block_hash(item: dict) -> None:
            if network.network_family != "solana" or item.get("block_hash"):
                return
            block_number = item.get("block_number")
            get_block_hash = getattr(adapter, "get_block_hash", None)
            if type(block_number) is not int or not callable(get_block_hash):
                raise RuntimeError("Solana deposit event has no canonical block identity")
            if block_number not in solana_block_hashes:
                solana_block_hashes[block_number] = await get_block_hash(block_number)
            item["block_hash"] = solana_block_hashes[block_number]

        for batch_start in range(from_block + 1, scan_end + 1, 40):
            batch_end = min(batch_start + 39, scan_end)
            for token in tokens:
                if not token.contract_address:
                    continue
                if not 0 <= token.decimals <= 18:
                    raise RuntimeError(f"Active token {token.symbol} has invalid decimal precision")
                if token.kind == AssetKind.SPL and is_solana_mainnet:
                    validate_token_mint = getattr(
                        adapter,
                        "validate_token_mint",
                        None,
                    )
                    if not callable(validate_token_mint):
                        raise RuntimeError(
                            "Solana Mainnet adapter cannot validate SPL mint metadata"
                        )
                    await validate_token_mint(
                        token.contract_address,
                        token.decimals,
                    )
                    transfers = await self._solana_spl_transfers(
                        session,
                        adapter,
                        wa,
                        token,
                        batch_start=batch_start,
                        batch_end=batch_end,
                    )
                else:
                    transfers = await adapter.get_token_transfers(
                        wa.address, token.contract_address, batch_start, batch_end
                    )
                for item in transfers:
                    value = item.get("value")
                    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                        raise RuntimeError("Deposit scanner returned an invalid token amount")
                    reported_contract = item.get("contract_address")
                    if reported_contract is not None and (
                        not isinstance(reported_contract, str)
                        or (
                            reported_contract != token.contract_address
                            if token.kind == AssetKind.SPL
                            else reported_contract.lower() != token.contract_address.lower()
                        )
                    ):
                        raise RuntimeError("Deposit scanner returned a mismatched token contract")
                    await set_event_block_hash(item)
                    self._validate_scan_event(
                        adapter,
                        wa,
                        item,
                        batch_start=batch_start,
                        batch_end=batch_end,
                    )
                    await self._record_deposit(
                        session,
                        wa,
                        tx_hash=item["tx_hash"],
                        amount=Decimal(value).scaleb(-token.decimals),
                        symbol=token.symbol,
                        token_id=token.id,
                        from_address=item.get("from"),
                        block_number=item["block_number"],
                        block_hash=item.get("block_hash"),
                        event_index=item.get("event_index", -1),
                        contract_address=token.contract_address,
                        token_account_address=item.get("token_account_address"),
                    )
            scan_solana_testnet_native = (
                network.network_family == "solana"
                and
                network.is_testnet
                and getattr(getattr(wa, "wallet", None), "asset_token_id", None)
                == native_token.id
            )
            if network.network_family != "solana" or scan_solana_testnet_native:
                natives = await adapter.get_native_incoming(
                    wa.address,
                    batch_start,
                    batch_end,
                )
                for item in natives:
                    amount_base_units = item.get("value_wei")
                    if (
                        isinstance(amount_base_units, bool)
                        or not isinstance(amount_base_units, int)
                        or amount_base_units <= 0
                    ):
                        raise RuntimeError(
                            "Deposit scanner returned an invalid native amount"
                        )
                    await set_event_block_hash(item)
                    self._validate_scan_event(
                        adapter,
                        wa,
                        item,
                        batch_start=batch_start,
                        batch_end=batch_end,
                    )
                    await self._record_deposit(
                        session,
                        wa,
                        tx_hash=item["tx_hash"],
                        amount=Decimal(amount_base_units).scaleb(
                            -native_token.decimals
                        ),
                        symbol=network.native_symbol,
                        token_id=native_token.id,
                        from_address=item.get("from"),
                        block_number=item["block_number"],
                        block_hash=item.get("block_hash"),
                        event_index=item.get("event_index", -1),
                        contract_address=None,
                    )
            wa.last_scanned_block = batch_end
        if (
            getattr(wa, "deposit_scan_state", "legacy") == "bootstrapping"
            and wa.last_scanned_block >= latest
        ):
            wa.deposit_scan_state = "active"
            logger.info(
                "deposit_scan_bootstrap_complete",
                address_id=wa.id,
                network=network.key,
                checkpoint=wa.last_scanned_block,
            )
        elif getattr(wa, "deposit_scan_state", "legacy") == "bootstrapping":
            logger.info(
                "deposit_scan_bootstrap_progress",
                address_id=wa.id,
                network=network.key,
                checkpoint=wa.last_scanned_block,
                latest_block=latest,
            )

    async def _solana_spl_transfers(
        self,
        session: AsyncSession,
        adapter: object,
        wa: WalletAddress,
        token: SupportedToken,
        *,
        batch_start: int,
        batch_end: int,
    ) -> list[dict]:
        mint = token.contract_address
        if not isinstance(mint, str) or not mint:
            raise RuntimeError("Configured Solana SPL token has no mint identity")
        validate_address = getattr(adapter, "validate_address", None)
        if not callable(validate_address):
            raise RuntimeError("Solana Mainnet adapter cannot validate token accounts")
        discover_accounts = getattr(adapter, "get_token_accounts_by_owner", None)
        lifecycle_events = getattr(
            adapter,
            "get_token_account_lifecycle_events",
            None,
        )
        transfers_for_account = getattr(
            adapter,
            "get_token_account_transfers",
            None,
        )
        if not all(
            callable(method)
            for method in (discover_accounts, lifecycle_events, transfers_for_account)
        ):
            raise RuntimeError("Solana Mainnet adapter cannot discover SPL token accounts")

        discovered = await discover_accounts(
            wa.address,
            mint,
            token.decimals,
        )
        if not isinstance(discovered, list):
            raise RuntimeError("Solana token-account discovery response is invalid")
        current_accounts: set[str] = set()
        for item in discovered:
            if not isinstance(item, dict):
                raise RuntimeError("Solana token-account identity is invalid")
            token_account = item.get("token_account")
            if (
                item.get("owner") != wa.address
                or item.get("mint") != mint
                or not isinstance(token_account, str)
                or item.get("program_id") != _SOLANA_TOKEN_PROGRAM_ID
                or validate_address(token_account) != token_account
            ):
                raise RuntimeError("Solana token-account ownership validation failed")
            current_accounts.add(token_account)
            await self._upsert_solana_token_account(
                session,
                wa,
                token,
                token_account=token_account,
                owner=wa.address,
                mint=mint,
                token_program_id=item["program_id"],
                slot=batch_start,
                action=None,
            )

        events = await lifecycle_events(
            wa.address,
            mint,
            batch_start,
            batch_end,
        )
        if not isinstance(events, list):
            raise RuntimeError("Solana token-account lifecycle response is invalid")
        events.sort(
            key=lambda item: (
                item.get("block_number", -1) if isinstance(item, dict) else -1,
                item.get("event_index", -1) if isinstance(item, dict) else -1,
            )
        )
        for event in events:
            if not isinstance(event, dict):
                raise RuntimeError("Solana token-account lifecycle event is invalid")
            slot = event.get("block_number")
            token_account = event.get("token_account")
            action = event.get("action")
            if (
                event.get("owner") != wa.address
                or event.get("mint") != mint
                or event.get("program_id") != _SOLANA_TOKEN_PROGRAM_ID
                or type(slot) is not int
                or not batch_start <= slot <= batch_end
                or not isinstance(token_account, str)
                or validate_address(token_account) != token_account
                or action not in {"open", "close"}
            ):
                raise RuntimeError("Solana token-account lifecycle identity is invalid")
            await self._upsert_solana_token_account(
                session,
                wa,
                token,
                token_account=token_account,
                owner=wa.address,
                mint=mint,
                token_program_id=event["program_id"],
                slot=slot,
                action=action,
            )

        account_query = select(SolanaTokenAccountObservation).where(
            SolanaTokenAccountObservation.wallet_address_id == wa.id,
            SolanaTokenAccountObservation.token_id == token.id,
            or_(
                SolanaTokenAccountObservation.closed_slot.is_(None),
                SolanaTokenAccountObservation.closed_slot >= batch_start,
                SolanaTokenAccountObservation.token_account_address.in_(current_accounts),
            ),
        )
        observations = list(await session.scalars(account_query))
        transfers: list[dict] = []
        for observation in observations:
            if (
                observation.owner_address != wa.address
                or observation.mint_address != mint
                or observation.token_program_id != _SOLANA_TOKEN_PROGRAM_ID
            ):
                raise RuntimeError("Persisted Solana token-account ownership is inconsistent")
            transfers.extend(
                await transfers_for_account(
                    wa.address,
                    mint,
                    observation.token_account_address,
                    batch_start,
                    batch_end,
                )
            )
        return transfers

    @staticmethod
    async def _upsert_solana_token_account(
        session: AsyncSession,
        wa: WalletAddress,
        token: SupportedToken,
        *,
        token_account: str,
        owner: str,
        mint: str,
        token_program_id: str,
        slot: int,
        action: str | None,
    ) -> None:
        if (
            owner != wa.address
            or mint != token.contract_address
            or type(slot) is not int
            or slot < 0
        ):
            raise RuntimeError("Solana token-account observation is invalid")
        await session.execute(
            postgresql_insert(SolanaTokenAccountObservation)
            .values(
                network_id=wa.network_id,
                token_id=token.id,
                wallet_address_id=wa.id,
                token_account_address=token_account,
                owner_address=owner,
                mint_address=mint,
                token_program_id=token_program_id,
                first_observed_slot=slot,
                last_observed_slot=slot,
                closed_slot=slot if action == "close" else None,
            )
            .on_conflict_do_nothing(constraint="uq_solana_token_observation_network_account")
        )
        observation = await session.scalar(
            select(SolanaTokenAccountObservation)
            .where(
                SolanaTokenAccountObservation.network_id == wa.network_id,
                SolanaTokenAccountObservation.token_account_address == token_account,
            )
            .with_for_update()
        )
        if observation is None:
            raise RuntimeError("Solana token-account observation was not persisted")
        if (
            observation.wallet_address_id != wa.id
            or observation.token_id != token.id
            or observation.owner_address != owner
            or observation.mint_address != mint
            or observation.token_program_id != token_program_id
        ):
            raise RuntimeError("Solana token account is already bound to another wallet or asset")
        observation.last_observed_slot = max(observation.last_observed_slot, slot)
        if action == "open" and (
            observation.closed_slot is None or slot >= observation.closed_slot
        ):
            observation.closed_slot = None
        elif action == "close":
            observation.closed_slot = max(observation.closed_slot or slot, slot)

    @staticmethod
    def _validate_scan_event(
        adapter: object,
        wa: WalletAddress,
        item: dict,
        *,
        batch_start: int,
        batch_end: int,
    ) -> None:
        tx_hash = item.get("tx_hash")
        block_number = item.get("block_number")
        event_index = item.get("event_index", -1)
        recipient = item.get("to")
        if (
            not isinstance(tx_hash, str)
            or not tx_hash
            or type(block_number) is not int
            or not batch_start <= block_number <= batch_end
            or type(event_index) is not int
            or event_index < -1
            or not isinstance(recipient, str)
        ):
            raise RuntimeError("Deposit scanner returned an invalid event identity")
        validate_address = getattr(adapter, "validate_address", None)
        if not callable(validate_address):
            raise RuntimeError("Blockchain adapter cannot validate deposit recipients")
        if validate_address(recipient) != validate_address(wa.address):
            raise RuntimeError("Deposit scanner returned a different recipient")
        block_hash = item.get("block_hash")
        if block_hash is not None and (
            not isinstance(block_hash, str)
            or not block_hash
            or len(block_hash) > 128
        ):
            raise RuntimeError("Deposit scanner returned an invalid block hash")
        if wa.network.network_family in {"evm", "tron", "solana"} and (
            not isinstance(block_hash, str)
            or len(block_hash) != 64
            or any(character not in "0123456789abcdef" for character in block_hash.lower())
        ):
            raise RuntimeError("Deposit scanner omitted a valid canonical block hash")

    @staticmethod
    async def _record_deposit(
        session: AsyncSession,
        wa: WalletAddress,
        *,
        tx_hash: str,
        amount: Decimal,
        symbol: str,
        token_id: int | None,
        from_address: str | None,
        block_number: int,
        block_hash: str | None,
        event_index: int,
        contract_address: str | None,
        token_account_address: str | None = None,
        ledger_state: str = "pending",
        credit_error_code: str | None = None,
    ) -> None:
        repository = TransactionRepository(session)
        if block_hash is None:
            existing = await repository.get_by_hash(wa.network_id, tx_hash)
        else:
            existing = await repository.get_by_event_identity(
                wa.network_id,
                tx_hash,
                event_index,
                block_hash,
            )
        if existing is not None:
            return
        wallet = wa.wallet
        tx = Transaction(
            user_id=wallet.user_id,
            wallet_id=wallet.id,
            network_id=wa.network_id,
            token_id=token_id,
            direction=TxDirection.DEPOSIT,
            status=TxStatus.CONFIRMING,
            amount=amount,
            asset_symbol=symbol,
            from_address=from_address,
            to_address=wa.address,
            tx_hash=tx_hash,
            block_number=block_number,
            block_hash=block_hash,
            event_index=event_index,
            confirmations=0,
        )
        session.add(tx)
        await session.flush()
        session.add(
            Deposit(
                transaction_id=tx.id,
                notified=False,
                contract_address=contract_address,
                token_account_address=token_account_address,
                ledger_state=ledger_state,
                credit_error_code=credit_error_code,
            )
        )
        logger.info("deposit_detected", tx_hash=tx_hash, symbol=symbol, amount=str(amount))

    async def _update_pending(self, session: AsyncSession) -> None:
        pending = list(
            await session.scalars(
                select(Transaction)
                .join(
                    SupportedNetwork,
                    Transaction.network_id == SupportedNetwork.id,
                )
                .where(
                    or_(
                        SupportedNetwork.is_testnet.is_(True),
                        and_(
                            SupportedNetwork.key.in_(
                                tuple(EVM_MAINNET_NETWORKS.keys())
                            ),
                            Transaction.direction.in_(
                                (
                                    TxDirection.DEPOSIT,
                                    TxDirection.WITHDRAWAL,
                                )
                            ),
                        ),
                        and_(
                            SupportedNetwork.key == "solana_mainnet",
                            SupportedNetwork.network_family == "solana",
                            SupportedNetwork.is_testnet.is_(False),
                            Transaction.direction.in_(
                                (TxDirection.DEPOSIT, TxDirection.WITHDRAWAL)
                            ),
                        ),
                    ),
                    Transaction.status.in_(
                        [
                            TxStatus.CREATED,
                            TxStatus.PENDING,
                            TxStatus.SIGNED,
                            TxStatus.BROADCASTED,
                            TxStatus.CONFIRMING,
                        ]
                    ),
                    Transaction.tx_hash.is_not(None),
                )
                .with_for_update(skip_locked=True)
            )
        )
        for tx in pending:
            network = await session.get(SupportedNetwork, tx.network_id)
            if network is None or not tx.tx_hash:
                continue
            adapter = self._adapter_for_network(network)
            if (
                is_evm_mainnet_network(network)
                and tx.direction == TxDirection.WITHDRAWAL
                and tx.transfer_quote_id is not None
            ):
                recovery_adapter = self.adapters.get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                )
                terminal = await EthereumMainnetWithdrawalRecoveryService(
                    session,
                    self.settings,
                ).reconcile(
                    transaction=tx,
                    adapter=recovery_adapter,
                )
                if terminal:
                    continue
                if tx.status in {TxStatus.FAILED, TxStatus.CANCELLED}:
                    continue
            await self._verify_network_identity(network, adapter)
            if is_evm_mainnet_network(network):
                info = await adapter.get_transaction_info(tx.tx_hash)
            elif network.network_family == "tron" and tx.tx_expiration_ms is not None:
                info = await adapter.reconcile_transaction(
                    tx.tx_hash,
                    tx.tx_expiration_ms,
                )
            else:
                info = await adapter.get_transaction(tx.tx_hash)
            if info is None:
                if (
                    tx.direction == TxDirection.WITHDRAWAL
                    and tx.transfer_quote_id is not None
                    and tx.created_at <= (
                        datetime.now(UTC) - _SIGNED_REVIEWED_WITHDRAWAL_TIMEOUT
                    )
                ):
                    operation = await session.scalar(
                        select(FinancialOperation)
                        .where(
                            FinancialOperation.quote_id == tx.transfer_quote_id,
                            FinancialOperation.operation_type == "withdrawal",
                        )
                        .with_for_update()
                    )
                    if operation is not None and operation.status == "reserved":
                        await FinancialLedgerService(
                            session
                        ).mark_reviewed_withdrawal_uncertain(
                            tx.transfer_quote_id,
                            commit=False,
                        )
                        tx.error_message = (
                            "Broadcast status could not be verified; do not resubmit"
                        )
                        session.add(
                            AuditLog(
                                user_id=tx.user_id,
                                action="withdrawal_reconciliation_uncertain",
                                details=f"tx_id={tx.id}",
                            )
                        )
                        logger.warning(
                            "reviewed_withdrawal_reconciliation_uncertain",
                            tx_id=tx.id,
                            quote_id=str(tx.transfer_quote_id),
                        )
                continue
            if (
                is_evm_mainnet_network(network)
                and tx.direction == TxDirection.DEPOSIT
                and info.status == "success"
            ):
                deposit = await session.scalar(
                    select(Deposit).where(Deposit.transaction_id == tx.id)
                )
                token = (
                    await session.get(SupportedToken, tx.token_id)
                    if tx.token_id is not None
                    else None
                )
                if deposit is None or token is None:
                    raise RuntimeError(
                        "EVM Mainnet deposit is missing its persisted asset identity"
                    )
                if not await self._verify_evm_mainnet_deposit(
                    adapter,
                    tx,
                    deposit,
                    token,
                ):
                    tx.confirmations = 0
                    tx.status = TxStatus.CONFIRMING
                    tx.error_message = "EVM Mainnet deposit did not pass receipt verification"
                    continue
                tx.error_message = None
            elif (
                is_solana_mainnet_network(network)
                and tx.direction == TxDirection.DEPOSIT
                and info.status == "success"
            ):
                deposit = await session.scalar(
                    select(Deposit).where(Deposit.transaction_id == tx.id)
                )
                token = (
                    await session.get(SupportedToken, tx.token_id)
                    if tx.token_id is not None
                    else None
                )
                if deposit is None or token is None:
                    raise RuntimeError(
                        "Solana Mainnet deposit is missing its persisted asset identity"
                    )
                if not await self._verify_solana_mainnet_deposit(
                    adapter,
                    tx,
                    deposit,
                    token,
                ):
                    tx.confirmations = 0
                    tx.status = TxStatus.CONFIRMING
                    tx.error_message = (
                        "Solana Mainnet deposit did not pass finalized event verification"
                    )
                    continue
                tx.error_message = None
            tx.confirmations = info.confirmations
            if info.block_number is not None:
                tx.block_number = info.block_number
            if info.block_hash and tx.block_hash is None:
                tx.block_hash = info.block_hash.removeprefix("0x").lower()
            if info.network_fee is not None:
                if not info.network_fee.is_finite() or info.network_fee < 0:
                    raise ValueError("Provider returned an invalid actual network fee")
                tx.fee_amount = info.network_fee
                tx.network_fee_is_actual = True
                if tx.transfer_quote_id is not None:
                    quote = await session.get(TransferQuote, tx.transfer_quote_id)
                    if quote is None:
                        raise ValueError(
                            "Reviewed withdrawal transaction references a missing quote"
                        )
                    prices = quote.price_provenance.get("prices")
                    network_price = (
                        prices.get("network_fee")
                        if isinstance(prices, dict)
                        else None
                    )
                    if not isinstance(network_price, dict):
                        raise ValueError(
                            "Reviewed withdrawal quote has no network-fee price snapshot"
                        )
                    price_usd = Decimal(str(network_price["price_usd"]))
                    tx.network_fee_usd = info.network_fee * price_usd
            if info.status in {"failed", "expired"}:
                tx.status = TxStatus.FAILED
                if info.status == "expired":
                    tx.error_message = "Transaction expired without solidified inclusion"
            elif info.status == "success" and (
                info.finalized
                if network.network_family == "solana"
                else network.confirmations > 0
                and info.confirmations >= network.confirmations
            ):
                tx.status = TxStatus.CONFIRMED
            elif info.status == "success":
                tx.status = TxStatus.CONFIRMING
            else:
                tx.status = TxStatus.PENDING

            if tx.direction == TxDirection.WITHDRAWAL:
                withdrawal = await session.scalar(
                    select(Withdrawal).where(Withdrawal.transaction_id == tx.id)
                )
                if withdrawal and withdrawal.request_id:
                    request = await session.get(
                        WithdrawalRequest,
                        withdrawal.request_id,
                    )
                    if request:
                        if tx.status == TxStatus.FAILED:
                            request.status = TxStatus.FAILED
                        elif tx.status == TxStatus.CONFIRMED:
                            request.status = TxStatus.CONFIRMED
                        elif tx.status == TxStatus.CONFIRMING:
                            request.status = TxStatus.CONFIRMING
                if tx.transfer_quote_id is not None and tx.status in {
                    TxStatus.FAILED,
                    TxStatus.CONFIRMED,
                }:
                    await FinancialLedgerService(session).settle_reviewed_withdrawal(
                        quote_id=tx.transfer_quote_id,
                        succeeded=tx.status == TxStatus.CONFIRMED,
                    )
                    execution = await session.scalar(
                        select(EthereumWithdrawalExecution)
                        .join(
                            SupportedNetwork,
                            SupportedNetwork.id
                            == EthereumWithdrawalExecution.network_id,
                        )
                        .where(
                            EthereumWithdrawalExecution.transaction_id == tx.id,
                            SupportedNetwork.key.in_(
                                tuple(EVM_MAINNET_NETWORKS.keys())
                            ),
                        )
                        .with_for_update()
                    )
                    if execution is not None:
                        execution.recovery_status = (
                            "confirmed"
                            if tx.status == TxStatus.CONFIRMED
                            else "failed"
                        )
                        execution.recovery_error = None
                        execution.recovery_last_checked_at = datetime.now(UTC)

        unsigned_cutoff = datetime.now(UTC) - _UNSIGNED_REVIEWED_WITHDRAWAL_TIMEOUT
        unsigned_reviewed = list(
            await session.scalars(
                    select(Transaction)
                    .where(
                        Transaction.direction == TxDirection.WITHDRAWAL,
                        Transaction.status.in_((TxStatus.CREATED, TxStatus.PENDING)),
                        Transaction.tx_hash.is_(None),
                        Transaction.transfer_quote_id.is_not(None),
                        Transaction.created_at <= unsigned_cutoff,
                    )
                    .with_for_update(skip_locked=True)
            )
        )
        for tx in unsigned_reviewed:
            execution = await session.scalar(
                select(EthereumWithdrawalExecution)
                .where(EthereumWithdrawalExecution.transaction_id == tx.id)
                .with_for_update()
            )
            if execution is not None and execution.broadcast_attempt_count == 1:
                execution.recovery_status = "manual_review"
                execution.recovery_error = (
                    "Broadcast attempt exists without a persisted transaction hash"
                )
                execution.recovery_last_checked_at = datetime.now(UTC)
                tx.error_message = (
                    "EVM broadcast identity is inconsistent; reservation retained"
                )
                continue
            tx.status = TxStatus.FAILED
            tx.error_message = (
                    "Withdrawal stopped before its signed transaction identity was persisted"
            )
            if execution is not None:
                execution.recovery_status = "failed"
                execution.recovery_error = None
                execution.recovery_last_checked_at = datetime.now(UTC)
            withdrawal = await session.scalar(
                    select(Withdrawal).where(Withdrawal.transaction_id == tx.id)
            )
            if withdrawal and withdrawal.request_id:
                    request = await session.get(
                        WithdrawalRequest,
                        withdrawal.request_id,
                    )
                    if request:
                        request.status = TxStatus.FAILED
            await FinancialLedgerService(session).settle_reviewed_withdrawal(
                    quote_id=tx.transfer_quote_id,
                    succeeded=False,
            )
            logger.warning(
                    "reviewed_withdrawal_recovered_before_signing",
                    tx_id=tx.id,
                    quote_id=str(tx.transfer_quote_id),
            )

    @staticmethod
    async def _verify_evm_mainnet_deposit(
        adapter: object,
        transaction: Transaction,
        deposit: Deposit,
        token: SupportedToken,
    ) -> bool:
        amount = Decimal(transaction.amount)
        if (
            not transaction.tx_hash
            or not transaction.to_address
            or not amount.is_finite()
            or amount <= 0
            or not 0 <= token.decimals <= 18
        ):
            raise ValueError("Persisted EVM Mainnet deposit amount is invalid")
        amount_base_units = amount.scaleb(token.decimals)
        if amount_base_units != amount_base_units.to_integral_value():
            raise ValueError(
                "Persisted EVM Mainnet deposit exceeds asset precision"
            )
        if transaction.event_index == -1:
            if token.kind != AssetKind.NATIVE or deposit.contract_address is not None:
                return False
            verify_event = getattr(adapter, "verify_native_transfer_event", None)
            if not callable(verify_event):
                raise RuntimeError("EVM Mainnet adapter cannot verify native deposits")
            return await verify_event(
                transaction_hash=transaction.tx_hash,
                recipient=transaction.to_address,
                amount_wei=int(amount_base_units),
                expected_block_hash=transaction.block_hash,
            )
        if (
            transaction.event_index < 0
            or token.kind != AssetKind.ERC20
            or not token.contract_address
            or deposit.contract_address is None
            or deposit.contract_address.lower() != token.contract_address.lower()
        ):
            return False
        verify_event = getattr(adapter, "verify_token_transfer_event", None)
        if not callable(verify_event):
            raise RuntimeError("EVM Mainnet adapter cannot verify token deposits")
        return await verify_event(
            transaction_hash=transaction.tx_hash,
            event_index=transaction.event_index,
            recipient=transaction.to_address,
            contract=token.contract_address,
            amount_base_units=int(amount_base_units),
            expected_block_hash=transaction.block_hash,
        )

    @staticmethod
    async def _verify_ethereum_mainnet_deposit(
        adapter: object,
        transaction: Transaction,
        deposit: Deposit,
        token: SupportedToken,
    ) -> bool:
        return await WatcherService._verify_evm_mainnet_deposit(
            adapter,
            transaction,
            deposit,
            token,
        )

    @staticmethod
    async def _verify_solana_mainnet_deposit(
        adapter: object,
        transaction: Transaction,
        deposit: Deposit,
        token: SupportedToken,
    ) -> bool:
        amount = Decimal(transaction.amount)
        if (
            not transaction.tx_hash
            or not transaction.to_address
            or transaction.block_number is None
            or transaction.block_hash is None
            or transaction.event_index < 0
            or not amount.is_finite()
            or amount <= 0
            or not 0 <= token.decimals <= 18
        ):
            raise ValueError("Persisted Solana Mainnet deposit identity is invalid")
        amount_base_units = amount.scaleb(token.decimals)
        if amount_base_units != amount_base_units.to_integral_value():
            raise ValueError("Persisted Solana Mainnet deposit exceeds asset precision")
        if token.kind == AssetKind.NATIVE:
            if deposit.contract_address is not None or token.symbol.upper() != "SOL":
                return False
            verify_event = getattr(adapter, "verify_native_transfer_event", None)
            if not callable(verify_event):
                raise RuntimeError("Solana Mainnet adapter cannot verify native deposits")
            return await verify_event(
                transaction_hash=transaction.tx_hash,
                recipient=transaction.to_address,
                amount_base_units=int(amount_base_units),
                event_index=transaction.event_index,
                block_number=transaction.block_number,
                expected_block_hash=transaction.block_hash,
            )
        if (
            token.kind != AssetKind.SPL
            or not token.contract_address
            or deposit.contract_address != token.contract_address
        ):
            return False
        verify_event = getattr(adapter, "verify_spl_transfer_event", None)
        if not callable(verify_event):
            raise RuntimeError("Solana Mainnet adapter cannot verify SPL deposits")
        return await verify_event(
            transaction_hash=transaction.tx_hash,
            recipient=transaction.to_address,
            mint=token.contract_address,
            decimals=token.decimals,
            amount_base_units=int(amount_base_units),
            event_index=transaction.event_index,
            block_number=transaction.block_number,
            expected_block_hash=transaction.block_hash,
            token_account_address=deposit.token_account_address,
        )

    async def _check_deposit_reorgs(self, session: AsyncSession) -> None:
        rows = await session.execute(
            select(Deposit, Transaction)
            .join(Transaction, Deposit.transaction_id == Transaction.id)
            .join(SupportedNetwork, Transaction.network_id == SupportedNetwork.id)
            .where(
                or_(
                    SupportedNetwork.is_testnet.is_(True),
                    and_(
                        SupportedNetwork.key.in_(tuple(EVM_MAINNET_NETWORKS.keys())),
                        Deposit.ledger_state.in_(("pending", "credited", "review_required")),
                    ),
                    and_(
                        SupportedNetwork.key == "solana_mainnet",
                        SupportedNetwork.network_family == "solana",
                        SupportedNetwork.is_testnet.is_(False),
                        Deposit.ledger_state.in_(("pending", "credited", "review_required")),
                    ),
                ),
                Transaction.direction == TxDirection.DEPOSIT,
                Transaction.block_number.is_not(None),
                Transaction.block_hash.is_not(None),
                Deposit.ledger_state.in_(("pending", "credited", "review_required")),
            )
            .order_by(Deposit.id)
            .with_for_update(skip_locked=True)
        )
        for deposit, transaction in rows:
            if transaction.block_number is None or transaction.block_hash is None:
                continue
            network = await session.get(SupportedNetwork, transaction.network_id)
            if network is None:
                continue
            adapter = self._adapter_for_network(network)
            await self._verify_network_identity(network, adapter)
            get_block_hash = getattr(adapter, "get_block_hash", None)
            if not callable(get_block_hash):
                continue
            canonical_hash = await get_block_hash(transaction.block_number)
            old_hash = transaction.block_hash.lower()
            if (
                len(canonical_hash) != 64
                or any(
                    character not in "0123456789abcdef"
                    for character in canonical_hash.lower()
                )
            ):
                raise RuntimeError("Adapter returned an invalid canonical block hash")
            canonical_hash = canonical_hash.lower()
            if old_hash == canonical_hash:
                continue
            if (
                is_evm_mainnet_network(network)
                and deposit.ledger_state in {"credited", "review_required"}
            ):
                ledger = FinancialLedgerService(session)
                try:
                    await ledger.reverse_evm_mainnet_deposit(
                        deposit.id,
                        old_block_hash=old_hash,
                        canonical_block_hash=canonical_hash,
                        network_key=network.key,
                    )
                except FinancialLedgerConflict as exc:
                    deposit.ledger_state = "review_required"
                    deposit.credit_error_code = "reorg_reversal_requires_review"
                    transaction.error_message = "EVM Mainnet deposit reorg requires ledger review"
                    logger.warning(
                        "evm_mainnet_deposit_reversal_requires_review",
                        deposit_id=deposit.id,
                        error=str(exc),
                    )
                    continue
            elif is_solana_mainnet_network(network) and deposit.ledger_state in {
                "credited",
                "review_required",
            }:
                ledger = FinancialLedgerService(session)
                try:
                    await ledger.reverse_solana_mainnet_deposit(
                        deposit.id,
                        old_block_hash=old_hash,
                        canonical_block_hash=canonical_hash,
                    )
                except FinancialLedgerConflict as exc:
                    deposit.ledger_state = "review_required"
                    deposit.credit_error_code = "reorg_reversal_requires_review"
                    transaction.error_message = (
                        "Solana Mainnet deposit reorg requires ledger review"
                    )
                    logger.warning(
                        "solana_mainnet_deposit_reversal_requires_review",
                        deposit_id=deposit.id,
                        error=str(exc),
                    )
                    continue
            elif deposit.ledger_state == "credited":
                ledger = FinancialLedgerService(session)
                try:
                    await ledger.reverse_testnet_deposit(
                        deposit.id,
                        settings=self.settings,
                        old_block_hash=old_hash,
                        canonical_block_hash=canonical_hash,
                    )
                except FinancialExecutionDisabledError:
                    logger.warning(
                        "deposit_reorg_reversal_disabled",
                        deposit_id=deposit.id,
                        network=network.key,
                    )
                    continue
            else:
                deposit.ledger_state = "reorged"
                deposit.credit_error_code = "reorg_detected"
                transaction.status = TxStatus.FAILED
                transaction.confirmations = 0
                transaction.error_message = (
                    f"Deposit block was removed by a {network.key} reorganization"
                )
            logger.warning(
                "deposit_reorg_detected",
                deposit_id=deposit.id,
                network=network.key,
                tx_hash=transaction.tx_hash,
                old_block_hash=old_hash,
                canonical_block_hash=canonical_hash,
            )

    async def _fiat_values(
        self, session: AsyncSession, tx: Transaction
    ) -> tuple[Decimal | None, Decimal | None]:
        token = await session.get(SupportedToken, tx.token_id) if tx.token_id else None
        cg_id = token.coingecko_id if token else None
        if not cg_id:
            # native fallback by symbol
            native_map = {
                "ETH": "ethereum",
                "BNB": "binancecoin",
                "POL": "matic-network",
                "USDT": "tether",
                "USDC": "usd-coin",
            }
            cg_id = native_map.get(tx.asset_symbol.upper())
        if not cg_id:
            return None, None
        try:
            redis = await get_redis()
            prices = PriceService(self.settings, redis)
            # extend price service for multi-currency via direct fetch
            usd_map = await prices.get_usd_prices([cg_id])
            usd_price = usd_map.get(cg_id)
            uah_price = await self._uah_price(prices, cg_id)
            amount = Decimal(tx.amount)
            fiat_usd = (amount * usd_price).quantize(Decimal("0.01")) if usd_price else None
            fiat_uah = (amount * uah_price).quantize(Decimal("0.01")) if uah_price else None
            return fiat_usd, fiat_uah
        except Exception:
            return None, None

    async def _uah_price(self, prices: PriceService, cg_id: str) -> Decimal | None:
        cached = await prices.redis.get(f"price_uah:{cg_id}")
        if cached is not None:
            return Decimal(cached)
        import httpx

        url = f"{self.settings.price_api_url.rstrip('/')}/simple/price"
        params = {"ids": cg_id, "vs_currencies": "uah"}
        headers = {}
        if self.settings.price_api_key:
            headers["x-cg-pro-api-key"] = self.settings.price_api_key
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.get(url, params=params, headers=headers)
                response.raise_for_status()
                payload = response.json()
            value = payload.get(cg_id, {}).get("uah")
            if value is None:
                return None
            decimal_value = Decimal(str(value))
            await prices.redis.setex(f"price_uah:{cg_id}", 60, str(decimal_value))
            return decimal_value
        except Exception:
            return None

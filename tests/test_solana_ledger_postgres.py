from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import base58
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.services.financial_ledger_service as financial_ledger_module
from app.core.config import Settings
from app.core.mainnet_asset_identity import SOLANA_MAINNET_USDT_MINT
from app.core.mainnet_networks import SOLANA_MAINNET_CHAIN_ID
from app.database.enums import AssetKind, TxDirection, TxStatus, UserStatus, WalletMode
from app.database.models import (
    Deposit,
    FeeAssessment,
    FinancialJournal,
    FinancialOperation,
    SolanaTokenAccountObservation,
    SolanaWithdrawalAuditEvent,
    SolanaWithdrawalIntent,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    User,
    Wallet,
    WalletAddress,
)
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.mainnet_asset_registry import MainnetAssetRoute
from app.services.transfer_quote_service import TransferQuoteService
from app.services.watcher_service import WatcherService

pytestmark = pytest.mark.usefixtures("allow_financial_execution")

_TEST_USDT_MINT = SOLANA_MAINNET_USDT_MINT
_TEST_SOL_GAS_FEE_AMOUNT = Decimal("0.01")


@pytest.fixture
async def solana_sessions() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    database_url = os.environ.get("SOLANA_LEDGER_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set SOLANA_LEDGER_TEST_DATABASE_URL to an isolated PostgreSQL 17 database")
    parsed = make_url(database_url)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or parsed.database != "solana_ledger_test"
    ):
        pytest.fail("Refusing to use a non-local or non-Solana PostgreSQL database")

    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != "0073_ethereum_mainnet_usdt_identity":
            pytest.fail(
                f"Expected schema 0073_ethereum_mainnet_usdt_identity, found {revision!r}"
            )
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with sessions() as session:
        await session.execute(text("TRUNCATE TABLE users CASCADE"))
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        if network is None:
            network = SupportedNetwork(
                key="solana_mainnet",
                name="Solana Mainnet",
                network_family="solana",
                chain_id=SOLANA_MAINNET_CHAIN_ID,
                is_testnet=False,
                native_symbol="SOL",
                explorer_url="https://solscan.io",
                is_active=False,
                confirmations=1,
            )
            session.add(network)
            await session.flush()
        native_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "SOL",
            )
        )
        if native_token is None:
            native_token = SupportedToken(
                network_id=network.id,
                symbol="SOL",
                name="Solana",
                kind=AssetKind.NATIVE,
                decimals=9,
                coingecko_id="solana",
                is_active=True,
            )
            session.add(native_token)
            await session.flush()
        usdt_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        if usdt_token is None:
            usdt_token = SupportedToken(
                network_id=network.id,
                symbol="USDT",
                name="Solana test USDT",
                kind=AssetKind.SPL,
                contract_address=_TEST_USDT_MINT,
                decimals=6,
                is_active=True,
            )
            session.add(usdt_token)
            await session.flush()
        previous_network_state = (network.is_active, network.confirmations)
        previous_token_states = (
            native_token.is_active,
            usdt_token.is_active,
        )
        previous_mint = usdt_token.contract_address
        network.is_active = True
        network.confirmations = 1
        native_token.is_active = True
        usdt_token.is_active = True
        usdt_token.contract_address = _TEST_USDT_MINT
        await session.commit()

    yield sessions

    async with sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        if network is not None:
            native_token = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "SOL",
                )
            )
            usdt_token = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "USDT",
                )
            )
            network.is_active, network.confirmations = previous_network_state
            if native_token is not None:
                native_token.is_active = previous_token_states[0]
            if usdt_token is not None:
                usdt_token.is_active = previous_token_states[1]
                usdt_token.contract_address = previous_mint
            await session.commit()
    await engine.dispose()


def _solana_address() -> str:
    return base58.b58encode(uuid4().bytes * 2).decode()


def _solana_signature() -> str:
    return base58.b58encode(uuid4().bytes * 4).decode()


async def _create_deposit(
    session: AsyncSession,
    *,
    network: SupportedNetwork,
    token: SupportedToken,
    amount: Decimal,
) -> tuple[int, int]:
    user = User(
        telegram_id=50_000_000_000 + int(uuid4().hex[:8], 16),
        username=f"solana_{uuid4().hex[:12]}",
        language="en",
        status=UserStatus.ACTIVE,
    )
    wallet = Wallet(
        user=user,
        network_id=network.id,
        asset_token_id=token.id,
        mode=WalletMode.CUSTODIAL,
        label=f"solana-{uuid4().hex[:8]}",
        status="active",
        wallet_type="custodial",
        is_selected=False,
        is_active=True,
    )
    address = WalletAddress(
        wallet=wallet,
        network_id=network.id,
        address=_solana_address(),
        last_scanned_block=100,
        deposit_scan_state="active",
    )
    session.add_all((user, wallet, address))
    await session.flush()
    transaction = Transaction(
        user_id=user.id,
        wallet_id=wallet.id,
        network_id=network.id,
        token_id=token.id,
        direction=TxDirection.DEPOSIT,
        status=TxStatus.CONFIRMED,
        amount=amount,
        asset_symbol=token.symbol,
        from_address=_solana_address(),
        to_address=address.address,
        tx_hash=_solana_signature(),
        block_number=100,
        block_hash=hashlib.sha256(uuid4().bytes).hexdigest(),
        event_index=0,
        confirmations=1,
    )
    session.add(transaction)
    await session.flush()
    deposit = Deposit(
        transaction_id=transaction.id,
        notified=False,
        contract_address=token.contract_address if token.kind == AssetKind.SPL else None,
        token_account_address=_solana_address() if token.kind == AssetKind.SPL else None,
    )
    session.add(deposit)
    await session.flush()
    return deposit.id, wallet.id


def _enable_test_asset_route(
    monkeypatch: pytest.MonkeyPatch,
    token: SupportedToken,
) -> None:
    route = MainnetAssetRoute(
        network_key="solana_mainnet",
        symbol=token.symbol,
        kind="native" if token.kind == AssetKind.NATIVE else "token",
        contract_or_mint=token.contract_address,
        decimals=token.decimals,
        minimum_withdrawal_base_units=1,
        minimum_deposit_base_units=1,
        fee_policy="mocked-postgresql-test",
        confirmation_threshold=1,
        operational_status="enabled",
    )
    monkeypatch.setattr(
        financial_ledger_module,
        "asset_route_for",
        lambda *_args, **_kwargs: route,
    )
    monkeypatch.setattr(
        financial_ledger_module,
        "assets_for_network",
        lambda *_args, **_kwargs: (route,),
    )


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        NETWORK_MODE="mainnet",
        SOLANA_MAINNET_USDT_MINT=_TEST_USDT_MINT,
        SOLANA_MAINNET_USDT_DECIMALS=6,
    )


def _enable_solana_routes(
    monkeypatch: pytest.MonkeyPatch,
    tokens: list[SupportedToken],
) -> None:
    routes = {
        token.symbol.upper(): MainnetAssetRoute(
            network_key="solana_mainnet",
            symbol=token.symbol.upper(),
            kind="native" if token.kind == AssetKind.NATIVE else "token",
            contract_or_mint=token.contract_address,
            decimals=token.decimals,
            minimum_withdrawal_base_units=1,
            minimum_deposit_base_units=1,
            fee_policy="mocked-postgresql-test",
            confirmation_threshold=1,
            operational_status="enabled",
        )
        for token in tokens
    }

    def route_for(
        network_key: str,
        symbol: str,
        settings: Settings | None = None,
    ) -> MainnetAssetRoute | None:
        return (
            routes.get(symbol.upper())
            if network_key == "solana_mainnet"
            and (settings is None or not settings.is_testnet)
            else None
        )

    def validate_quote_snapshot(*args: object, **kwargs: object) -> None:
        if not args or not kwargs:
            raise AssertionError("Quote integrity validation requires full identities")

    monkeypatch.setattr(financial_ledger_module, "asset_route_for", route_for)
    monkeypatch.setattr(
        financial_ledger_module,
        "assets_for_network",
        lambda network_key, _settings=None: (
            tuple(routes.values()) if network_key == "solana_mainnet" else ()
        ),
    )
    import app.services.reviewed_withdrawal_service as reviewed_withdrawal_module

    monkeypatch.setattr(reviewed_withdrawal_module, "asset_route_for", route_for)
    monkeypatch.setattr(
        TransferQuoteService,
        "validate_quote_snapshot",
        staticmethod(validate_quote_snapshot),
    )


async def _seed_internal_sol_fee_balance(
    session: AsyncSession,
    *,
    user_id: int,
    wallet_id: int,
    network: SupportedNetwork,
    sol_token: SupportedToken,
) -> None:
    now = datetime.now(UTC)
    recipient = User(
        telegram_id=60_000_000_000 + int(uuid4().hex[:8], 16),
        username=f"gas_reserve_{uuid4().hex[:12]}",
        language="en",
        status=UserStatus.ACTIVE,
    )
    recipient_wallet = Wallet(
        user=recipient,
        network_id=network.id,
        asset_token_id=sol_token.id,
        mode=WalletMode.CUSTODIAL,
        label=f"gas-reserve-{uuid4().hex[:8]}",
        status="active",
        wallet_type="custodial",
        is_selected=False,
        is_active=True,
    )
    amount = Decimal("2")
    fee_amount = _TEST_SOL_GAS_FEE_AMOUNT
    quote_id = uuid4()
    quote = TransferQuote(
        id=quote_id,
        user_id=user_id,
        wallet_id=wallet_id,
        operation_type="ledger_transfer",
        network_id=network.id,
        asset_token_id=sol_token.id,
        recipient_address=None,
        recipient_user_id=recipient.id,
        recipient_wallet_id=None,
        amount=amount,
        recipient_amount=amount,
        amount_usd=Decimal("300"),
        idempotency_key=f"test-sol-gas:{quote_id}",
        fee_token_id=sol_token.id,
        platform_fee_amount=fee_amount,
        platform_fee_usd=fee_amount,
        network_fee_token_id=None,
        estimated_network_fee=Decimal("0"),
        estimated_network_fee_usd=Decimal("0"),
        maximum_network_fee=None,
        maximum_network_fee_usd=None,
        price_provenance={},
        policy_version="test-sol-gas",
        request_fingerprint=hashlib.sha256(uuid4().bytes).hexdigest(),
        status="confirmed",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        confirmed_at=now,
    )
    session.add_all((recipient, recipient_wallet))
    await session.flush()
    quote.recipient_user_id = recipient.id
    quote.recipient_wallet_id = recipient_wallet.id
    session.add(quote)
    await session.flush()
    operation = FinancialOperation(
        quote_id=quote.id,
        operation_type="ledger_transfer",
        recipient_user_id=recipient.id,
        recipient_wallet_id=recipient_wallet.id,
        idempotency_key=f"test-sol-gas-operation:{quote.id}",
        status="reserved",
    )
    session.add(operation)
    await session.flush()

    ledger = FinancialLedgerService(session)
    session.add(
        FeeAssessment(
            operation_id=operation.id,
            network_id=network.id,
            fee_token_id=sol_token.id,
            fee_amount=fee_amount,
            fee_usd_amount=fee_amount,
            status="reserved",
        )
    )
    await session.flush()
    wallet_account = await ledger._get_or_create_account(
        account_type="customer_wallet",
        wallet_id=wallet_id,
        network_id=network.id,
        asset_token_id=sol_token.id,
    )
    reserved_account = await ledger._get_or_create_account(
        account_type="customer_reserved",
        wallet_id=wallet_id,
        network_id=network.id,
        asset_token_id=sol_token.id,
    )
    await ledger._post_journal(
        operation_id=operation.id,
        journal_type="reservation",
        idempotency_key=f"test-sol-gas-fee:{quote.id}",
        postings=(
            (wallet_account.id, "debit", fee_amount),
            (reserved_account.id, "credit", fee_amount),
        ),
    )
    expense_account = await ledger._get_or_create_account(
        account_type="treasury_network_expense",
        wallet_id=None,
        network_id=network.id,
        asset_token_id=sol_token.id,
    )
    await ledger._post_journal(
        operation_id=operation.id,
        journal_type="internal_transfer",
        idempotency_key=f"test-sol-gas-journal:{quote.id}",
        postings=(
            (expense_account.id, "debit", amount + fee_amount),
            (wallet_account.id, "credit", amount + fee_amount),
        ),
    )


async def _create_and_fund_withdrawal_wallet(
    sessions: async_sessionmaker[AsyncSession],
    *,
    network_id: int,
    asset_token_id: int,
    sol_token_id: int,
    settings: Settings,
) -> tuple[int, int, str]:
    async with sessions() as session:
        user = User(
            telegram_id=50_000_000_000 + int(uuid4().hex[:8], 16),
            username=f"solana_withdrawal_{uuid4().hex[:12]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        wallet = Wallet(
            user=user,
            network_id=network_id,
            asset_token_id=asset_token_id,
            mode=WalletMode.CUSTODIAL,
            label=f"solana-withdrawal-{uuid4().hex[:8]}",
            status="active",
            wallet_type="custodial",
            is_selected=False,
            is_active=True,
        )
        address = WalletAddress(
            wallet=wallet,
            network_id=network_id,
            address=_solana_address(),
            last_scanned_block=200,
            deposit_scan_state="active",
        )
        session.add_all((user, wallet, address))
        await session.flush()
        user_id, wallet_id, wallet_address = user.id, wallet.id, address.address
        await session.commit()

    funding_assets = [(asset_token_id, Decimal("20"))]
    for token_id, balance in funding_assets:
        async with sessions() as session:
            token = await session.get(SupportedToken, token_id)
            user = await session.get(User, user_id)
            wallet = await session.get(Wallet, wallet_id)
            assert token is not None and user is not None and wallet is not None
            transaction = Transaction(
                user_id=user.id,
                wallet_id=wallet.id,
                network_id=network_id,
                token_id=token.id,
                direction=TxDirection.DEPOSIT,
                status=TxStatus.CONFIRMED,
                amount=balance,
                asset_symbol=token.symbol,
                from_address=_solana_address(),
                to_address=wallet_address,
                tx_hash=_solana_signature(),
                block_number=200,
                block_hash=hashlib.sha256(uuid4().bytes).hexdigest(),
                event_index=0,
                confirmations=1,
            )
            session.add(transaction)
            await session.flush()
            deposit = Deposit(
                transaction_id=transaction.id,
                notified=False,
                contract_address=(
                    token.contract_address
                    if token.kind == AssetKind.SPL
                    else None
                ),
                token_account_address=(
                    _solana_address() if token.kind == AssetKind.SPL else None
                ),
            )
            session.add(deposit)
            await session.flush()
            deposit_id = deposit.id
            await session.commit()
        async with sessions() as session:
            await FinancialLedgerService(session).credit_solana_mainnet_deposit(
                deposit_id,
                settings=settings,
            )
            await session.commit()

    async with sessions() as session:
        network = await session.get(SupportedNetwork, network_id)
        sol_token = await session.get(SupportedToken, sol_token_id)
        assert network is not None and sol_token is not None
        await _seed_internal_sol_fee_balance(
            session,
            user_id=user_id,
            wallet_id=wallet_id,
            network=network,
            sol_token=sol_token,
        )
        await session.commit()
    return user_id, wallet_id, wallet_address


async def _create_solana_withdrawal_quote(
    session: AsyncSession,
    *,
    user_id: int,
    wallet_id: int,
    network: SupportedNetwork,
    asset: SupportedToken,
    sol_token: SupportedToken,
    usdt_token: SupportedToken,
    amount: Decimal,
    expires_at: datetime | None = None,
    created_at: datetime | None = None,
) -> tuple[TransferQuote, SolanaWithdrawalIntent]:
    from app.blockchain.adapters.solana import TOKEN_PROGRAM

    now = datetime.now(UTC)
    quote_created_at = created_at or now
    valid_until = expires_at or now + timedelta(minutes=5)
    base_fee_lamports = 5_000
    priority_fee_lamports = 1_000
    rent_reserve_lamports = 1_000_000 if asset.kind == AssetKind.SPL else 0
    amount_base_units = int(amount.scaleb(asset.decimals))
    quote_id = uuid4()
    quote = TransferQuote(
        id=quote_id,
        user_id=user_id,
        wallet_id=wallet_id,
        operation_type="withdrawal",
        network_id=network.id,
        asset_token_id=asset.id,
        recipient_address=_solana_address(),
        amount=amount,
        recipient_amount=amount,
        amount_usd=Decimal("10"),
        idempotency_key=f"solana-test:{quote_id}",
        fee_token_id=usdt_token.id,
        platform_fee_amount=Decimal("0"),
        platform_fee_usd=Decimal("0"),
        network_fee_token_id=sol_token.id,
        estimated_network_fee=Decimal("0.000006"),
        estimated_network_fee_usd=Decimal("0.001"),
        maximum_network_fee=Decimal("0.000006"),
        maximum_network_fee_usd=Decimal("0.001"),
        price_provenance={
            "solana_fee_estimate": {
                "base_fee_lamports": base_fee_lamports,
                "priority_fee_lamports": priority_fee_lamports,
                "rent_reserve_lamports": rent_reserve_lamports,
                "compute_unit_limit": 200_000,
                "priority_fee_micro_lamports_per_compute_unit": 5,
            }
        },
        policy_version="test-policy",
        request_fingerprint=hashlib.sha256(uuid4().bytes).hexdigest(),
        status="quoted",
        expires_at=valid_until,
        created_at=quote_created_at,
    )
    intent = SolanaWithdrawalIntent(
        quote_id=quote_id,
        user_id=user_id,
        wallet_id=wallet_id,
        network_id=network.id,
        network_key=network.key,
        chain_id=network.chain_id,
        asset_token_id=asset.id,
        asset_symbol=asset.symbol,
        asset_kind=asset.kind.value,
        mint_address=asset.contract_address if asset.kind == AssetKind.SPL else None,
        token_program_id=str(TOKEN_PROGRAM) if asset.kind == AssetKind.SPL else None,
        destination_address=quote.recipient_address,
        destination_token_account=(
            _solana_address() if asset.kind == AssetKind.SPL else None
        ),
        amount_base_units=amount_base_units,
        base_fee_lamports=base_fee_lamports,
        priority_fee_lamports=priority_fee_lamports,
        compute_unit_limit=200_000,
        compute_unit_price_micro_lamports=5,
        rent_reserve_lamports=rent_reserve_lamports,
        required_sol_reserve_lamports=(
            base_fee_lamports + priority_fee_lamports + rent_reserve_lamports
        ),
        quote_expires_at=valid_until,
        status="quoted",
    )
    evidence_hash = hashlib.sha256(
        f"{quote_id}:{asset.id}:{quote.recipient_address}:{amount_base_units}".encode()
    ).hexdigest()
    session.add(quote)
    await session.flush()
    session.add(intent)
    await session.flush()
    session.add_all(
        (
            SolanaWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state=None,
                to_state="requested",
                actor="postgres-test",
                event_key="request-created",
                evidence_hash=evidence_hash,
                details={"quote_id": str(quote_id)},
            ),
            SolanaWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state="requested",
                to_state="quoted",
                actor="postgres-test",
                event_key="quote-created",
                evidence_hash=evidence_hash,
                details={"expires_at": valid_until.isoformat()},
            ),
        )
    )
    await session.flush()
    return quote, intent


@pytest.mark.asyncio
async def test_solana_deposit_credit_is_concurrent_idempotent_and_reversible(
    solana_sessions: async_sessionmaker[AsyncSession],
    allow_financial_execution: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None
        _enable_test_asset_route(monkeypatch, token)
        deposit_id, wallet_id = await _create_deposit(
            session,
            network=network,
            token=token,
            amount=Decimal("0.25"),
        )
        await session.commit()

    async def credit() -> str:
        async with solana_sessions() as session:
            journal = await FinancialLedgerService(session).credit_solana_mainnet_deposit(
                deposit_id,
                settings=_settings(),
            )
            await session.commit()
            return str(journal.id)

    journal_ids = await asyncio.gather(credit(), credit())
    assert journal_ids[0] == journal_ids[1]

    async with solana_sessions() as session:
        ledger = FinancialLedgerService(session)
        assert await ledger.wallet_account_balances(wallet_id) == [
            ("solana_mainnet", "USDT", Decimal("0.250000000000000000"))
        ]
        original_count = await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_id == deposit_id,
                FinancialJournal.journal_type == "deposit",
            )
        )
        assert original_count == 1
        deposit = await session.get(Deposit, deposit_id)
        transaction = await session.get(Transaction, deposit.transaction_id)
        assert deposit is not None and transaction is not None
        old_block_hash = transaction.block_hash
        assert old_block_hash is not None
        canonical_block_hash = hashlib.sha256(uuid4().bytes).hexdigest()
        reversal = await ledger.reverse_solana_mainnet_deposit(
            deposit_id,
            old_block_hash=old_block_hash,
            canonical_block_hash=canonical_block_hash,
        )
        duplicate_reversal = await ledger.reverse_solana_mainnet_deposit(
            deposit_id,
            old_block_hash=old_block_hash,
            canonical_block_hash=canonical_block_hash,
        )
        assert duplicate_reversal.id == reversal.id
        await session.commit()

    async with solana_sessions() as session:
        ledger = FinancialLedgerService(session)
        deposit = await session.get(Deposit, deposit_id)
        transaction = await session.get(Transaction, deposit.transaction_id)
        assert deposit is not None and deposit.ledger_state == "reversed"
        assert transaction is not None and transaction.status == TxStatus.FAILED
        assert await ledger.wallet_account_balances(wallet_id) == [
            ("solana_mainnet", "USDT", Decimal("0E-18"))
        ]


@pytest.mark.asyncio
async def test_solana_deposit_rollback_restart_and_independent_credits(
    solana_sessions: async_sessionmaker[AsyncSession],
    allow_financial_execution: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None
        _enable_test_asset_route(monkeypatch, token)
        first_deposit_id, wallet_id = await _create_deposit(
            session,
            network=network,
            token=token,
            amount=Decimal("0.25"),
        )
        second_deposit_id, second_wallet_id = await _create_deposit(
            session,
            network=network,
            token=token,
            amount=Decimal("0.50"),
        )
        await session.commit()

    async with solana_sessions() as session:
        journal = await FinancialLedgerService(session).credit_solana_mainnet_deposit(
            first_deposit_id, settings=_settings()
        )
        assert journal is not None
        await session.rollback()

    async with solana_sessions() as session:
        deposit = await session.get(Deposit, first_deposit_id)
        assert deposit is not None and deposit.ledger_state == "pending"
        count = await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.deposit_id == first_deposit_id
            )
        )
        assert count == 0

    async def credit(deposit_id: int) -> str:
        async with solana_sessions() as session:
            journal = await FinancialLedgerService(session).credit_solana_mainnet_deposit(
                deposit_id,
                settings=_settings(),
            )
            await session.commit()
            return str(journal.id)

    first_journal, second_journal = await asyncio.gather(
        credit(first_deposit_id),
        credit(second_deposit_id),
    )
    assert first_journal != second_journal
    async with solana_sessions() as session:
        ledger = FinancialLedgerService(session)
        assert await ledger.wallet_account_balances(wallet_id) == [
            ("solana_mainnet", "USDT", Decimal("0.250000000000000000"))
        ]
        assert await ledger.wallet_account_balances(second_wallet_id) == [
            ("solana_mainnet", "USDT", Decimal("0.500000000000000000"))
        ]
        duplicate = await ledger.credit_solana_mainnet_deposit(
            first_deposit_id,
            settings=_settings(),
        )
        assert str(duplicate.id) == first_journal
        await session.commit()


@pytest.mark.asyncio
async def test_solana_token_account_observations_survive_restart_and_close_events(
    solana_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None
        user = User(
            telegram_id=50_000_000_000 + int(uuid4().hex[:8], 16),
            username=f"solana_account_{uuid4().hex[:12]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        wallet = Wallet(
            user=user,
            network_id=network.id,
            asset_token_id=token.id,
            mode=WalletMode.CUSTODIAL,
            label=f"solana-account-{uuid4().hex[:8]}",
            status="active",
            wallet_type="custodial",
            is_selected=False,
            is_active=True,
        )
        address = WalletAddress(
            wallet=wallet,
            network_id=network.id,
            address=_solana_address(),
            last_scanned_block=100,
            deposit_scan_state="active",
        )
        session.add_all((user, wallet, address))
        await session.flush()
        token_account = _solana_address()
        await WatcherService._upsert_solana_token_account(
            session,
            address,
            token,
            token_account=token_account,
            owner=address.address,
            mint=token.contract_address,
            token_program_id="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
            slot=100,
            action="open",
        )
        await session.commit()
        wallet_address_id = address.id

    async with solana_sessions() as session:
        address = await session.get(WalletAddress, wallet_address_id)
        assert address is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == address.network_id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None
        existing_observation = await session.scalar(
            select(SolanaTokenAccountObservation).where(
                SolanaTokenAccountObservation.network_id == address.network_id,
                SolanaTokenAccountObservation.token_account_address == token_account,
            )
        )
        assert existing_observation is not None
        assert existing_observation.wallet_address_id == address.id
        assert existing_observation.token_id == token.id
        assert existing_observation.owner_address == address.address
        assert existing_observation.mint_address == token.contract_address
        assert existing_observation.token_program_id == (
            "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
        )
        await WatcherService._upsert_solana_token_account(
            session,
            address,
            token,
            token_account=token_account,
            owner=address.address,
            mint=token.contract_address,
            token_program_id="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
            slot=103,
            action="close",
        )
        await session.commit()

    async with solana_sessions() as session:
        observation = await session.scalar(
            select(SolanaTokenAccountObservation).where(
                SolanaTokenAccountObservation.token_account_address == token_account
            )
        )
        assert observation is not None
        assert observation.owner_address
        assert observation.mint_address == _TEST_USDT_MINT
        assert observation.first_observed_slot == 100
        assert observation.last_observed_slot == 103
        assert observation.closed_slot == 103


@pytest.mark.asyncio
async def test_duplicate_solana_deposit_event_delivery_persists_one_transaction(
    solana_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None
        user = User(
            telegram_id=50_000_000_000 + int(uuid4().hex[:8], 16),
            username=f"solana_duplicate_{uuid4().hex[:12]}",
            language="en",
            status=UserStatus.ACTIVE,
        )
        wallet = Wallet(
            user=user,
            network_id=network.id,
            asset_token_id=token.id,
            mode=WalletMode.CUSTODIAL,
            label=f"solana-duplicate-{uuid4().hex[:8]}",
            status="active",
            wallet_type="custodial",
            is_selected=False,
            is_active=True,
        )
        address = WalletAddress(
            wallet=wallet,
            network_id=network.id,
            address=_solana_address(),
            last_scanned_block=120,
            deposit_scan_state="active",
        )
        session.add_all((user, wallet, address))
        await session.flush()
        tx_hash = _solana_signature()
        block_hash = hashlib.sha256(uuid4().bytes).hexdigest()
        identity = {
            "tx_hash": tx_hash,
            "amount": Decimal("0.5"),
            "symbol": "USDT",
            "token_id": token.id,
            "from_address": _solana_address(),
            "block_number": 120,
            "block_hash": block_hash,
            "event_index": 1,
            "contract_address": _TEST_USDT_MINT,
            "token_account_address": _solana_address(),
        }
        await WatcherService._record_deposit(session, address, **identity)
        await WatcherService._record_deposit(session, address, **identity)
        await session.commit()

        transaction_count = await session.scalar(
            select(func.count(Transaction.id)).where(Transaction.tx_hash == tx_hash)
        )
        assert transaction_count == 1
        deposit_count = await session.scalar(
            select(func.count(Deposit.id)).join(Transaction).where(Transaction.tx_hash == tx_hash)
        )
        assert deposit_count == 1


@pytest.mark.asyncio
async def test_solana_withdrawal_reserves_assets_once_under_concurrent_confirmation(
    solana_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        sol_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "SOL",
            )
        )
        usdt_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None and sol_token is not None and usdt_token is not None
        _enable_solana_routes(monkeypatch, [token, sol_token, usdt_token])
        user_id, wallet_id, _ = await _create_and_fund_withdrawal_wallet(
            solana_sessions,
            network_id=network.id,
            asset_token_id=token.id,
            sol_token_id=sol_token.id,
            settings=settings,
        )
        quote, intent = await _create_solana_withdrawal_quote(
            session,
            user_id=user_id,
            wallet_id=wallet_id,
            network=network,
            asset=token,
            sol_token=sol_token,
            usdt_token=usdt_token,
            amount=Decimal("3.5"),
        )
        quote_id = quote.id
        intent_id = intent.id
        await session.commit()

    async def confirm() -> UUID:
        async with solana_sessions() as session:
            operation, _ = await FinancialLedgerService(
                session
            ).reserve_reviewed_withdrawal(
                quote_id=quote_id,
                user_id=user_id,
                idempotency_key=f"confirm:{quote_id}",
                expected_is_testnet=False,
                execution_settings=settings,
            )
            return operation.id

    operation_ids = await asyncio.gather(confirm(), confirm())
    assert operation_ids[0] == operation_ids[1]

    async with solana_sessions() as session:
        operation = await session.get(FinancialOperation, operation_ids[0])
        intent = await session.get(SolanaWithdrawalIntent, intent_id)
        assert operation is not None and intent is not None
        assert operation.status == "reserved"
        assert operation.review_status == "pending_review"
        assert intent.status == "pending_review"
        ledger = FinancialLedgerService(session)
        await ledger.assert_reviewed_withdrawal_reservation(
            operation_id=operation.id,
            quote_id=quote_id,
            allow_pending_review=True,
        )
        principal_reserved = await ledger._get_account(
            account_type="customer_reserved",
            wallet_id=wallet_id,
            network_id=network.id,
            asset_token_id=token.id,
        )
        sol_reserved = await ledger._get_account(
            account_type="customer_reserved",
            wallet_id=wallet_id,
            network_id=network.id,
            asset_token_id=sol_token.id,
        )
        assert principal_reserved is not None and sol_reserved is not None
        principal_balance = await ledger._account_balance(principal_reserved.id)
        sol_balance = await ledger._account_balance(sol_reserved.id)
        if token.id == sol_token.id:
            assert principal_balance == Decimal("0.250006")
            assert sol_balance == principal_balance
        else:
            assert principal_balance == Decimal("3.5")
            assert (
                sol_balance
                == _TEST_SOL_GAS_FEE_AMOUNT + Decimal("0.001006")
            )
        reservation_count = await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.operation_id == operation.id,
                FinancialJournal.journal_type == "withdrawal_reservation",
            )
        )
        audit_count = await session.scalar(
            select(func.count(SolanaWithdrawalAuditEvent.id)).where(
                SolanaWithdrawalAuditEvent.intent_id == intent_id
            )
        )
        assert reservation_count == 1
        assert audit_count == 4


@pytest.mark.asyncio
async def test_solana_withdrawal_rejection_releases_principal_and_sol_reserve(
    solana_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    from app.blockchain.services.registry import AdapterRegistry
    from app.services.price_service import PriceService
    from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService

    settings = _settings()
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        sol_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "SOL",
            )
        )
        usdt_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None and sol_token is not None and usdt_token is not None
        _enable_solana_routes(monkeypatch, [token, sol_token, usdt_token])
        user_id, wallet_id, _ = await _create_and_fund_withdrawal_wallet(
            solana_sessions,
            network_id=network.id,
            asset_token_id=token.id,
            sol_token_id=sol_token.id,
            settings=settings,
        )
        quote, intent = await _create_solana_withdrawal_quote(
            session,
            user_id=user_id,
            wallet_id=wallet_id,
            network=network,
            asset=token,
            sol_token=sol_token,
            usdt_token=usdt_token,
            amount=Decimal("3.5"),
        )
        quote_id = quote.id
        intent_id = intent.id
        await session.commit()

    async with solana_sessions() as session:
        operation, _ = await FinancialLedgerService(
            session
        ).reserve_reviewed_withdrawal(
            quote_id=quote_id,
            user_id=user_id,
            idempotency_key=f"confirm:{quote_id}",
            expected_is_testnet=False,
            execution_settings=settings,
        )
        operation_id = operation.id

    async with solana_sessions() as session:
        service = ReviewedWithdrawalService(
            session,
            settings,
            AdapterRegistry(settings),
            PriceService(settings, MagicMock()),
        )
        rejected = await service.reject(
            quote_id=quote_id,
            actor="operator:postgres-test",
            idempotency_key=f"reject:{quote_id}",
            reason="test rejection",
        )
        duplicate = await service.reject(
            quote_id=quote_id,
            actor="operator:postgres-test",
            idempotency_key=f"reject:{quote_id}",
            reason="test rejection",
        )
        assert rejected.id == operation_id
        assert duplicate.id == operation_id

    async with solana_sessions() as session:
        operation = await session.get(FinancialOperation, operation_id)
        intent = await session.get(SolanaWithdrawalIntent, intent_id)
        assert operation is not None and intent is not None
        assert operation.status == "failed"
        assert operation.review_status == "rejected"
        assert intent.status == "rejected"
        ledger = FinancialLedgerService(session)
        principal_reserved = await ledger._get_account(
            account_type="customer_reserved",
            wallet_id=wallet_id,
            network_id=network.id,
            asset_token_id=token.id,
        )
        sol_reserved = await ledger._get_account(
            account_type="customer_reserved",
            wallet_id=wallet_id,
            network_id=network.id,
            asset_token_id=sol_token.id,
        )
        assert principal_reserved is not None and sol_reserved is not None
        assert await ledger._account_balance(principal_reserved.id) == Decimal("0")
        assert (
            await ledger._account_balance(sol_reserved.id)
            == _TEST_SOL_GAS_FEE_AMOUNT
        )
        audit_count = await session.scalar(
            select(func.count(SolanaWithdrawalAuditEvent.id)).where(
                SolanaWithdrawalAuditEvent.intent_id == intent_id
            )
        )
        assert audit_count == 5


@pytest.mark.asyncio
async def test_solana_admin_approval_is_durable_and_never_creates_a_transaction(
    solana_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.blockchain.services.registry import AdapterRegistry
    from app.services.price_service import PriceService
    from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService
    from app.services.transaction_service import TransactionService

    settings = _settings()
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        sol_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "SOL",
            )
        )
        usdt_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None and sol_token is not None and usdt_token is not None
        _enable_solana_routes(monkeypatch, [token, sol_token, usdt_token])
        user_id, wallet_id, _ = await _create_and_fund_withdrawal_wallet(
            solana_sessions,
            network_id=network.id,
            asset_token_id=token.id,
            sol_token_id=sol_token.id,
            settings=settings,
        )
        quote, intent = await _create_solana_withdrawal_quote(
            session,
            user_id=user_id,
            wallet_id=wallet_id,
            network=network,
            asset=token,
            sol_token=sol_token,
            usdt_token=usdt_token,
            amount=Decimal("3.5"),
        )
        quote_id, intent_id = quote.id, intent.id
        await session.commit()

    async with solana_sessions() as session:
        operation, _ = await FinancialLedgerService(
            session
        ).reserve_reviewed_withdrawal(
            quote_id=quote_id,
            user_id=user_id,
            idempotency_key=f"confirm:{quote_id}",
            expected_is_testnet=False,
            execution_settings=settings,
        )
        operation_id = operation.id

    async def estimate_fee(
        service: TransactionService,
        wallet: Wallet,
        symbol: str,
        destination: str,
        amount: Decimal,
    ) -> tuple[
        SupportedNetwork,
        SupportedToken,
        str,
        str,
        SimpleNamespace,
    ]:
        assert isinstance(service, TransactionService)
        assert wallet.id == wallet_id
        assert symbol == token.symbol
        assert destination == quote.recipient_address
        assert amount == Decimal("3.5")
        return (
            network,
            token,
            _solana_address(),
            _solana_address(),
            SimpleNamespace(
                estimated_fee_native=Decimal("0.000006"),
                rent_reserve_lamports=1_000_000,
            ),
        )

    monkeypatch.setattr(
        TransactionService,
        "estimate_solana_mainnet_withdrawal",
        estimate_fee,
    )
    async with solana_sessions() as session:
        service = ReviewedWithdrawalService(
            session,
            settings,
            AdapterRegistry(settings),
            PriceService(settings, MagicMock()),
        )
        approved = await service.approve(
            quote_id=quote_id,
            actor="operator:postgres-test",
            idempotency_key=f"approve:{quote_id}",
        )
        duplicate = await service.approve(
            quote_id=quote_id,
            actor="operator:postgres-test",
            idempotency_key=f"approve:{quote_id}",
        )
        assert isinstance(approved, SolanaWithdrawalIntent)
        assert duplicate.id == approved.id
        assert approved.status == "approved"

    async with solana_sessions() as session:
        operation = await session.get(FinancialOperation, operation_id)
        intent = await session.get(SolanaWithdrawalIntent, intent_id)
        transaction_count = await session.scalar(
            select(func.count(Transaction.id)).where(
                Transaction.transfer_quote_id == quote_id
            )
        )
        assert operation is not None and operation.review_status == "approved"
        assert operation.status == "reserved"
        assert intent is not None and intent.status == "approved"
        assert intent.transaction_signature is None
        assert transaction_count == 0


@pytest.mark.asyncio
async def test_expired_solana_quote_is_persisted_without_creating_a_reservation(
    solana_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        sol_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "SOL",
            )
        )
        usdt_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None and sol_token is not None and usdt_token is not None
        _enable_solana_routes(monkeypatch, [token, sol_token, usdt_token])
        user_id, wallet_id, _ = await _create_and_fund_withdrawal_wallet(
            solana_sessions,
            network_id=network.id,
            asset_token_id=token.id,
            sol_token_id=sol_token.id,
            settings=settings,
        )
        now = datetime.now(UTC)
        quote, intent = await _create_solana_withdrawal_quote(
            session,
            user_id=user_id,
            wallet_id=wallet_id,
            network=network,
            asset=token,
            sol_token=sol_token,
            usdt_token=usdt_token,
            amount=Decimal("3.5"),
            expires_at=now - timedelta(minutes=5),
            created_at=now - timedelta(minutes=10),
        )
        quote_id, intent_id = quote.id, intent.id
        await session.commit()

    async with solana_sessions() as session:
        with pytest.raises(FinancialLedgerConflict, match="Withdrawal quote expired"):
            await FinancialLedgerService(session).reserve_reviewed_withdrawal(
                quote_id=quote_id,
                user_id=user_id,
                idempotency_key=f"confirm:{quote_id}",
                expected_is_testnet=False,
                execution_settings=settings,
            )
        await session.commit()

    async with solana_sessions() as session:
        quote = await session.get(TransferQuote, quote_id)
        intent = await session.get(SolanaWithdrawalIntent, intent_id)
        operation_count = await session.scalar(
            select(func.count(FinancialOperation.id)).where(
                FinancialOperation.quote_id == quote_id
            )
        )
        assert quote is not None and quote.status == "expired"
        assert intent is not None and intent.status == "expired"
        assert operation_count == 0


@pytest.mark.asyncio
async def test_solana_recovery_flags_inconsistent_reservation_without_releasing_funds(
    solana_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    async with solana_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "solana_mainnet")
        )
        assert network is not None
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        sol_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "SOL",
            )
        )
        usdt_token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        assert token is not None and sol_token is not None and usdt_token is not None
        _enable_solana_routes(monkeypatch, [token, sol_token, usdt_token])
        user_id, wallet_id, _ = await _create_and_fund_withdrawal_wallet(
            solana_sessions,
            network_id=network.id,
            asset_token_id=token.id,
            sol_token_id=sol_token.id,
            settings=settings,
        )
        quote, intent = await _create_solana_withdrawal_quote(
            session,
            user_id=user_id,
            wallet_id=wallet_id,
            network=network,
            asset=token,
            sol_token=sol_token,
            usdt_token=usdt_token,
            amount=Decimal("3.5"),
        )
        quote_id, intent_id = quote.id, intent.id
        await session.commit()

    async with solana_sessions() as session:
        operation, _ = await FinancialLedgerService(
            session
        ).reserve_reviewed_withdrawal(
            quote_id=quote_id,
            user_id=user_id,
            idempotency_key=f"confirm:{quote_id}",
            expected_is_testnet=False,
            execution_settings=settings,
        )
        operation_id = operation.id

    async with solana_sessions() as session:
        operation = await session.get(FinancialOperation, operation_id)
        assert operation is not None
        operation.status = "uncertain"
        await session.commit()

    async with solana_sessions() as session:
        counts = await FinancialLedgerService(session).recover_solana_withdrawals()
        assert counts == {"checked": 0, "expired": 0, "recovery_required": 1}
        await session.commit()

    async with solana_sessions() as session:
        intent = await session.get(SolanaWithdrawalIntent, intent_id)
        assert intent is not None and intent.status == "recovery_required"
        assert intent.recovery_status == "recovery_required"
        ledger = FinancialLedgerService(session)
        sol_reserved = await ledger._get_account(
            account_type="customer_reserved",
            wallet_id=wallet_id,
            network_id=network.id,
            asset_token_id=sol_token.id,
        )
        assert sol_reserved is not None
        assert (
            await ledger._account_balance(sol_reserved.id)
            == _TEST_SOL_GAS_FEE_AMOUNT + Decimal("0.001006")
        )

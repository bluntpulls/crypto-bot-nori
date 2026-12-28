from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import case, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.blockchain.adapters.tron_mainnet_readonly import (
    TronBlock,
    TronBlockTransaction,
    TronTransactionInfo,
)
from app.core.config import get_settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NATIVE_EVENT_MARKER,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.core.tron_trc20 import TRC20_TRANSFER_TOPIC, TronTransferEvent
from app.database.enums import WalletMode
from app.database.models import (
    FeeAssessment,
    FinancialAccount,
    FinancialJournal,
    FinancialOperation,
    FinancialPosting,
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TronDepositAuditEvent,
    TronDepositObservation,
    TronWithdrawalAuditEvent,
    TronWithdrawalBroadcastAttempt,
    TronWithdrawalIntent,
    TronWithdrawalSignedTransaction,
    User,
    Wallet,
    WalletAddress,
    WithdrawalReviewDecision,
)
from app.blockchain.services.registry import AdapterRegistry
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.price_service import PriceService
from app.services.reviewed_withdrawal_service import ReviewedWithdrawalService
from app.services.transfer_quote_service import POLICY_VERSION, TransferQuoteService
from app.services.tron_wallet import tron_address_from_private_key
from app.services.tron_withdrawal import (
    TronTrc20Call,
    TronTrc20TransactionBuilder,
    TronWithdrawalIntentService,
)
from app.services.tron_withdrawal_broadcaster import (
    TronBroadcastError,
    TronBroadcastUncertain,
    TronWithdrawalBroadcaster,
)
from app.services.tron_withdrawal_reconciliation import (
    TronWithdrawalReconciliationWorker,
)
from app.services.tron_withdrawal_signing import (
    TronSignedPayload,
    TronSignedTransactionStore,
    TronSignedTransactionVerifier,
    TronSigningAuthorization,
    TronSigningError,
    TronWithdrawalSigningService,
    VerifiedTronSignedTransaction,
)

DATABASE_URL = os.environ.get("STAGE_3_5_2_TEST_DATABASE_URL", "")


@pytest.fixture
async def withdrawal_sessions(
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    if not DATABASE_URL:
        pytest.skip(
            "Set STAGE_3_5_2_TEST_DATABASE_URL to an isolated local PostgreSQL database"
        )
    parsed = make_url(DATABASE_URL)
    if (
        parsed.drivername != "postgresql+asyncpg"
        or parsed.host not in {"127.0.0.1", "localhost"}
        or not parsed.database
        or not parsed.database.startswith("stage352_test_")
    ):
        pytest.fail("Refusing to use a non-local or non-Stage 3.5.2 PostgreSQL database")
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    async with engine.connect() as connection:
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != "0080_ledger_status_nonce_lock":
            pytest.fail(
                "Expected schema 0080_ledger_status_nonce_lock, "
                f"found {revision!r}"
            )
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    yield sessions
    await engine.dispose()


@pytest.fixture
async def mainnet_routes_remain_disabled(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[None, None]:
    async with withdrawal_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "tron_mainnet")
        )
        if network is None:
            raise AssertionError("Migration did not seed the TRON Mainnet identity")
        tokens = list(
            await session.scalars(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol.in_(("USDT", "TRX")),
                )
            )
        )
        if len(tokens) != 2:
            raise AssertionError("Migration did not seed Mainnet USDT and TRX")
        if network.is_active or any(token.is_active for token in tokens):
            raise AssertionError("TRON Mainnet execution must remain disabled in tests")
    try:
        yield
    finally:
        async with withdrawal_sessions() as session:
            network = await session.scalar(
                select(SupportedNetwork).where(SupportedNetwork.key == "tron_mainnet")
            )
            if network is not None:
                network.is_active = False
                tokens = list(
                    await session.scalars(
                        select(SupportedToken).where(
                            SupportedToken.network_id == network.id,
                            SupportedToken.symbol.in_(("USDT", "TRX")),
                        )
                    )
                )
                for token in tokens:
                    token.is_active = False
                await session.commit()


async def _activate_mock_mainnet_route(
    session: AsyncSession,
    quote_id: UUID,
) -> None:
    quote = await session.get(TransferQuote, quote_id)
    if quote is None:
        raise AssertionError("Mock withdrawal quote is missing")
    network = await session.get(SupportedNetwork, quote.network_id)
    if network is None or network.key != "tron_mainnet":
        raise AssertionError("Mock withdrawal has no Mainnet network")
    tokens = list(
        await session.scalars(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol.in_(("USDT", "TRX")),
            )
        )
    )
    if {token.symbol for token in tokens} != {"TRX", "USDT"}:
        raise AssertionError("Mock withdrawal Mainnet assets are incomplete")
    network.is_active = True
    for token in tokens:
        token.is_active = True
    await session.commit()


async def _create_race_withdrawals(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[UUID, UUID, int, int]:
    suffix = uuid4().hex
    now = datetime.now(UTC)
    async with sessions() as session:
        async with session.begin():
            network = await session.scalar(
                select(SupportedNetwork).where(SupportedNetwork.key == "tron_mainnet")
            )
            if network is None:
                raise AssertionError("Migration did not seed the TRON Mainnet identity")
            usdt = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "USDT",
                )
            )
            trx = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "TRX",
                )
            )
            if usdt is None or trx is None:
                raise AssertionError("Mainnet USDT/TRX identities are missing")
            network.is_active = False
            usdt.is_active = False
            trx.is_active = False
            await session.flush()
            user = User(
                telegram_id=900_000_000_000 + int(suffix[:10], 16),
                username=f"race_{suffix[:16]}",
                language="en",
            )
            wallet = Wallet(
                user=user,
                mode=WalletMode.CUSTODIAL,
                label=f"race-{suffix[:8]}",
                status="active",
                wallet_type="custodial",
                is_selected=True,
                is_active=True,
            )
            session.add_all([user, wallet])
            await session.flush()
            wallet_address_value = tron_address_from_private_key(
                suffix.rjust(64, "0")
            )
            wallet_address = WalletAddress(
                wallet_id=wallet.id,
                network_id=network.id,
                address=wallet_address_value,
                last_scanned_block=0,
            )
            session.add(wallet_address)
            await session.flush()
            observation = TronDepositObservation(
                network_id=network.id,
                token_id=usdt.id,
                wallet_address_id=wallet_address.id,
                transaction_hash=suffix.rjust(64, "0"),
                event_index=0,
                token_contract_address=TRON_MAINNET_USDT_CONTRACT,
                event_topic=TRC20_TRANSFER_TOPIC,
                block_number=100,
                block_id="c" * 64,
                sender_address=tron_address_from_private_key("04" * 32),
                recipient_address=wallet_address_value,
                amount_base_units=60_000_000,
                token_decimals=6,
                state="OBSERVED",
                confirmations=0,
            )
            session.add(observation)
            await session.flush()
            observation.state = "PENDING_CONFIRMATIONS"
            observation.confirmations = 20
            session.add(
                TronDepositAuditEvent(
                    observation_id=observation.id,
                    from_state="OBSERVED",
                    to_state="PENDING_CONFIRMATIONS",
                    actor="isolated-test",
                    evidence_hash="d" * 64,
                    primary_provider_id="mock-primary",
                    secondary_provider_id="mock-secondary",
                )
            )
            await session.flush()
            observation.state = "CONFIRMED"
            observation.solidified_block_number = 101
            observation.provider_agreement = True
            observation.evidence_hash = "e" * 64
            observation.confirmed_at = now
            session.add(
                TronDepositAuditEvent(
                    observation_id=observation.id,
                    from_state="PENDING_CONFIRMATIONS",
                    to_state="CONFIRMED",
                    actor="isolated-test",
                    evidence_hash="e" * 64,
                    primary_provider_id="mock-primary",
                    secondary_provider_id="mock-secondary",
                )
            )
            await session.flush()
            observation.state = "CREDIT_PENDING"
            session.add(
                TronDepositAuditEvent(
                    observation_id=observation.id,
                    from_state="CONFIRMED",
                    to_state="CREDIT_PENDING",
                    actor="isolated-test",
                    evidence_hash="e" * 64,
                    primary_provider_id="mock-primary",
                    secondary_provider_id="mock-secondary",
                )
            )
            await session.flush()
            wallet_account = FinancialAccount(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=usdt.id,
                is_active=True,
            )
            clearing_account = await session.scalar(
                select(FinancialAccount).where(
                    FinancialAccount.account_type == "deposit_clearing",
                    FinancialAccount.network_id == network.id,
                    FinancialAccount.asset_token_id == usdt.id,
                )
            )
            if clearing_account is None:
                clearing_account = FinancialAccount(
                    account_type="deposit_clearing",
                    wallet_id=None,
                    network_id=network.id,
                    asset_token_id=usdt.id,
                    is_active=True,
                )
                session.add(clearing_account)
            session.add(wallet_account)
            await session.flush()
            await FinancialLedgerService(session)._post_journal(
                operation_id=None,
                journal_type="deposit",
                idempotency_key=f"race-opening-deposit:{observation.id}",
                deposit_observation_id=observation.id,
                postings=(
                    (clearing_account.id, "debit", Decimal("60")),
                    (wallet_account.id, "credit", Decimal("60")),
                ),
            )
            trx_wallet_account = FinancialAccount(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=trx.id,
                is_active=True,
            )
            trx_clearing_account = await session.scalar(
                select(FinancialAccount).where(
                    FinancialAccount.account_type == "deposit_clearing",
                    FinancialAccount.network_id == network.id,
                    FinancialAccount.asset_token_id == trx.id,
                )
            )
            if trx_clearing_account is None:
                trx_clearing_account = FinancialAccount(
                    account_type="deposit_clearing",
                    wallet_id=None,
                    network_id=network.id,
                    asset_token_id=trx.id,
                    is_active=True,
                )
                session.add(trx_clearing_account)
            session.add(trx_wallet_account)
            trx_observation = await _opening_deposit_observation(
                session=session,
                network_id=network.id,
                token=trx,
                wallet_address_id=wallet_address.id,
                recipient_address=wallet_address_value,
                suffix=suffix,
                amount_base_units=1_000_000,
                now=now,
            )
            await FinancialLedgerService(session)._post_journal(
                operation_id=None,
                journal_type="deposit",
                idempotency_key=f"race-opening-trx:{trx_observation.id}",
                deposit_observation_id=trx_observation.id,
                postings=(
                    (trx_clearing_account.id, "debit", Decimal("1")),
                    (trx_wallet_account.id, "credit", Decimal("1")),
                ),
            )
            await _mark_opening_deposit_credited(session, trx_observation, now)
            observation.state = "CREDITED"
            observation.credited_at = now
            session.add(
                TronDepositAuditEvent(
                    observation_id=observation.id,
                    from_state="CREDIT_PENDING",
                    to_state="CREDITED",
                    actor="isolated-test",
                    evidence_hash="e" * 64,
                    primary_provider_id="mock-primary",
                    secondary_provider_id="mock-secondary",
                )
            )
            await session.flush()

            async def add_quote(
                *,
                idempotency_key: str,
                amount: Decimal,
                status: str,
                confirmed_at: datetime | None,
            ) -> TransferQuote:
                quote = TransferQuote(
                    id=uuid4(),
                    user_id=user.id,
                    wallet_id=wallet.id,
                    operation_type="withdrawal",
                    network_id=network.id,
                    asset_token_id=usdt.id,
                    recipient_address=tron_address_from_private_key("03" * 32),
                    amount=amount,
                    recipient_amount=amount,
                    amount_usd=amount,
                    idempotency_key=idempotency_key,
                    fee_token_id=usdt.id,
                    platform_fee_amount=Decimal("20"),
                    platform_fee_usd=Decimal("20"),
                    network_fee_token_id=trx.id,
                    estimated_network_fee=Decimal("0.1"),
                    estimated_network_fee_usd=Decimal("0.01"),
                    maximum_network_fee=Decimal("1"),
                    maximum_network_fee_usd=Decimal("0.1"),
                    price_provenance={"schema_version": 1},
                    policy_version=POLICY_VERSION,
                    request_fingerprint="0" * 64,
                    status=status,
                    created_at=now,
                    confirmed_at=confirmed_at,
                    expires_at=now + timedelta(minutes=5),
                )
                quote.request_fingerprint = TransferQuoteService._fingerprint(
                    quote,
                    network=network,
                    token=usdt,
                    fee_token=usdt,
                    network_fee_token=trx,
                )
                session.add(quote)
                await session.flush()
                await session.refresh(quote)
                return quote

            first_quote = await add_quote(
                idempotency_key=f"race-withdrawal-one:{suffix}",
                amount=Decimal("40"),
                status="quoted",
                confirmed_at=None,
            )
            second_quote = await add_quote(
                idempotency_key=f"race-withdrawal-two:{suffix}",
                amount=Decimal("40"),
                status="quoted",
                confirmed_at=None,
            )
            quote_ids = (first_quote.id, second_quote.id)
            for quote in (first_quote, second_quote):
                intent = TronWithdrawalIntent(
                    id=uuid4(),
                    quote_id=quote.id,
                    status="CREATED",
                    intent_fingerprint=TronWithdrawalIntentService._intent_fingerprint(
                        quote=quote,
                        network=network,
                        token=usdt,
                        recipient=quote.recipient_address,
                    ),
                    resource_estimate={
                        "observed_at": now.isoformat(),
                        "maximum_fee_sun": 1_000_000,
                        "estimated_fee_sun": 100_000,
                        "provider_id": "isolated-postgres-concurrency-test",
                    },
                )
                session.add(intent)
                await session.flush()
                for old_state, new_state in (
                    ("CREATED", "QUOTED"),
                    ("QUOTED", "AWAITING_CONFIRMATION"),
                ):
                    intent.status = new_state
                    session.add(
                        TronWithdrawalAuditEvent(
                            intent_id=intent.id,
                            from_state=old_state,
                            to_state=new_state,
                            actor="isolated-test",
                            evidence_hash=hashlib.sha256(
                                f"{intent.id}:{new_state}".encode()
                            ).hexdigest(),
                        )
                    )
                    await session.flush()
    return quote_ids[0], quote_ids[1], user.id, wallet.id


async def _mark_broadcast_uncertain(
    sessions: async_sessionmaker[AsyncSession],
    intent_id: UUID,
) -> None:
    async with sessions() as session:
        intent = await session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.id == intent_id)
            .with_for_update()
        )
        if intent is None or intent.status != "SIGNED":
            raise AssertionError("Expected a signed intent for broadcast recovery")
        now = datetime.now(UTC)
        attempt = TronWithdrawalBroadcastAttempt(
            id=uuid4(),
            intent_id=intent.id,
            transaction_id=intent.transaction_id,
            status="started",
            request_hash="a" * 64,
        )
        session.add(attempt)
        intent.status = "SUBMITTED"
        session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state="SIGNED",
                to_state="SUBMITTED",
                actor="isolated-test",
                evidence_hash="a" * 64,
            )
        )
        await session.flush()
        attempt.status = "uncertain"
        attempt.error_code = "provider_timeout"
        attempt.finished_at = now
        intent.status = "UNCERTAIN"
        session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state="SUBMITTED",
                to_state="UNCERTAIN",
                actor="isolated-test",
                evidence_hash="b" * 64,
            )
        )
        await session.commit()


def _mock_block(number: int, block_id: str) -> TronBlock:
    return TronBlock(number, block_id, ())


class _MockReconciliationProvider:
    def __init__(
        self,
        *,
        info: TronTransactionInfo | None,
        block: TronBlock | None = None,
        events: tuple[TronTransferEvent, ...] = (),
        timeout_on_solidified_info_once: bool = False,
    ) -> None:
        self.info = info
        self.block = block or TronBlock(
            100,
            "c" * 64,
            (
                TronBlockTransaction(
                    info.transaction_hash if info else "d" * 64,
                    (TRON_MAINNET_USDT_CONTRACT,),
                ),
            ),
        )
        self.head = _mock_block(200, "e" * 64)
        self.events = events
        self.timeout_on_solidified_info_once = timeout_on_solidified_info_once
        self.queried_transaction_ids: list[str] = []
        self.primary = self

    async def get_head(self, *, solidified: bool) -> TronBlock:
        del solidified
        return self.head

    async def get_block(
        self,
        number: int,
        *,
        solidified: bool = False,
    ) -> TronBlock:
        del solidified
        if number != self.block.number:
            raise AssertionError("Unexpected block number requested")
        return self.block

    async def get_transaction_info_if_present(
        self,
        transaction_hash: str,
        *,
        solidified: bool = False,
    ) -> TronTransactionInfo | None:
        self.queried_transaction_ids.append(transaction_hash)
        if solidified and self.timeout_on_solidified_info_once:
            self.timeout_on_solidified_info_once = False
            raise TimeoutError("simulated reconciliation interruption")
        return self.info

    def transfer_events(
        self,
        transaction_info: TronTransactionInfo,
        *,
        block_id: str,
        expected_recipient: str | None = None,
    ) -> tuple[TronTransferEvent, ...]:
        del transaction_info, block_id, expected_recipient
        return self.events


def _successful_transfer_event(
    *,
    transaction_id: str,
    sender: str,
    recipient: str,
    amount_base_units: int = 40_000_000,
) -> TronTransferEvent:
    return TronTransferEvent(
        transaction_hash=transaction_id,
        event_index=0,
        block_number=100,
        block_id="c" * 64,
        event_topic=TRC20_TRANSFER_TOPIC,
        sender=sender,
        recipient=recipient,
        amount_base_units=amount_base_units,
    )


async def _opening_deposit_observation(
    *,
    session: AsyncSession,
    network_id: int,
    token: SupportedToken,
    wallet_address_id: int,
    recipient_address: str,
    suffix: str,
    amount_base_units: int,
    now: datetime,
) -> TronDepositObservation:
    is_native = token.symbol == "TRX"
    evidence = f"opening:{suffix}:{token.symbol}"
    observation = TronDepositObservation(
        network_id=network_id,
        token_id=token.id,
        wallet_address_id=wallet_address_id,
        transaction_hash=hashlib.sha256(evidence.encode()).hexdigest(),
        event_index=0,
        token_contract_address=(
            TRON_MAINNET_NATIVE_CONTRACT_MARKER
            if is_native
            else TRON_MAINNET_USDT_CONTRACT
        ),
        event_topic=(
            TRON_MAINNET_NATIVE_EVENT_MARKER
            if is_native
            else TRC20_TRANSFER_TOPIC
        ),
        block_number=100,
        block_id=hashlib.sha256(f"block:{suffix}".encode()).hexdigest(),
        sender_address=tron_address_from_private_key("04" * 32),
        recipient_address=recipient_address,
        amount_base_units=amount_base_units,
        token_decimals=token.decimals,
        state="OBSERVED",
        confirmations=0,
    )
    session.add(observation)
    await session.flush()
    evidence_hash = hashlib.sha256(evidence.encode()).hexdigest()
    for from_state, to_state in (
        ("OBSERVED", "PENDING_CONFIRMATIONS"),
        ("PENDING_CONFIRMATIONS", "CONFIRMED"),
        ("CONFIRMED", "CREDIT_PENDING"),
    ):
        observation.state = to_state
        if to_state == "PENDING_CONFIRMATIONS":
            observation.confirmations = 20
        elif to_state == "CONFIRMED":
            observation.solidified_block_number = 120
            observation.provider_agreement = True
            observation.evidence_hash = evidence_hash
            observation.confirmed_at = now
        session.add(
            TronDepositAuditEvent(
                observation_id=observation.id,
                from_state=from_state,
                to_state=to_state,
                actor="isolated-test",
                evidence_hash=evidence_hash,
                primary_provider_id="mock-primary",
                secondary_provider_id="mock-secondary",
            )
        )
        await session.flush()
    return observation


async def _mark_opening_deposit_credited(
    session: AsyncSession,
    observation: TronDepositObservation,
    now: datetime,
) -> None:
    if observation.evidence_hash is None:
        raise AssertionError("Opening deposit has no confirmation evidence")
    observation.state = "CREDITED"
    observation.credited_at = now
    session.add(
        TronDepositAuditEvent(
            observation_id=observation.id,
            from_state="CREDIT_PENDING",
            to_state="CREDITED",
            actor="isolated-test",
            evidence_hash=observation.evidence_hash,
            primary_provider_id="mock-primary",
            secondary_provider_id="mock-secondary",
        )
    )
    await session.flush()


async def _create_signed_intent(
    sessions: async_sessionmaker[AsyncSession],
    *,
    transaction_id: str | None = None,
    final_state: str = "SIGNED",
    quote_expired_after_reservation: bool = False,
) -> tuple[UUID, str, str]:
    suffix = uuid4().hex
    async with sessions() as session:
        async with session.begin():
            network = await session.scalar(
                select(SupportedNetwork).where(SupportedNetwork.key == "tron_mainnet")
            )
            if network is None:
                raise AssertionError("Migration did not seed the TRON Mainnet identity")
            usdt = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "USDT",
                )
            )
            trx = await session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == network.id,
                    SupportedToken.symbol == "TRX",
                )
            )
            if usdt is None or trx is None:
                raise AssertionError("Mainnet USDT/TRX identities are missing")
            user = User(
                telegram_id=900_000_000_000 + int(suffix[:10], 16),
                username=f"wtest_{suffix[:16]}",
                language="en",
            )
            wallet = Wallet(
                user=user,
                mode=WalletMode.CUSTODIAL,
                label=f"test-{suffix[:8]}",
                status="active",
                wallet_type="custodial",
                is_selected=True,
                is_active=True,
            )
            session.add_all([user, wallet])
            await session.flush()
            address = tron_address_from_private_key(suffix.rjust(64, "0"))
            wallet_address = WalletAddress(
                wallet_id=wallet.id,
                network_id=network.id,
                address=address,
                last_scanned_block=0,
            )
            session.add(wallet_address)
            await session.flush()
            now = datetime.now(UTC)
            confirmed_at = (
                now - timedelta(minutes=2)
                if quote_expired_after_reservation
                else now
            )
            created_at = (
                now - timedelta(minutes=3)
                if quote_expired_after_reservation
                else now
            )
            expires_at = (
                now - timedelta(minutes=1)
                if quote_expired_after_reservation
                else now + timedelta(minutes=5)
            )
            quote = TransferQuote(
                id=uuid4(),
                user_id=user.id,
                wallet_id=wallet.id,
                operation_type="withdrawal",
                network_id=network.id,
                asset_token_id=usdt.id,
                recipient_address=tron_address_from_private_key("02" * 32),
                amount=Decimal("40"),
                recipient_amount=Decimal("40"),
                amount_usd=Decimal("40"),
                idempotency_key=f"pg-test:{suffix}",
                fee_token_id=usdt.id,
                platform_fee_amount=Decimal("20"),
                platform_fee_usd=Decimal("20"),
                network_fee_token_id=trx.id,
                estimated_network_fee=Decimal("0.1"),
                estimated_network_fee_usd=Decimal("0.01"),
                maximum_network_fee=Decimal("1"),
                maximum_network_fee_usd=Decimal("0.1"),
                price_provenance={"schema_version": 1},
                policy_version=POLICY_VERSION,
                request_fingerprint="a" * 64,
                status="confirmed",
                created_at=created_at,
                confirmed_at=confirmed_at,
                expires_at=expires_at,
            )
            quote.request_fingerprint = TransferQuoteService._fingerprint(
                quote,
                network=network,
                token=usdt,
                fee_token=usdt,
                network_fee_token=trx,
            )
            session.add(quote)
            await session.flush()
            await session.refresh(quote)
            operation = FinancialOperation(
                id=uuid4(),
                quote_id=quote.id,
                operation_type="withdrawal",
                idempotency_key=f"pg-operation:{suffix}",
                status="reserved",
                review_status="pending_review",
            )
            session.add(operation)
            await session.flush()
            wallet_account = FinancialAccount(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=usdt.id,
                is_active=True,
            )
            trx_wallet_account = FinancialAccount(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=trx.id,
                is_active=True,
            )
            reserved_account = FinancialAccount(
                account_type="customer_reserved",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=usdt.id,
                is_active=True,
            )
            trx_reserved_account = FinancialAccount(
                account_type="customer_reserved",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=trx.id,
                is_active=True,
            )
            usdt_clearing_account = await session.scalar(
                select(FinancialAccount).where(
                    FinancialAccount.account_type == "deposit_clearing",
                    FinancialAccount.network_id == network.id,
                    FinancialAccount.asset_token_id == usdt.id,
                )
            )
            if usdt_clearing_account is None:
                usdt_clearing_account = FinancialAccount(
                    account_type="deposit_clearing",
                    wallet_id=None,
                    network_id=network.id,
                    asset_token_id=usdt.id,
                    is_active=True,
                )
                session.add(usdt_clearing_account)
            trx_clearing_account = await session.scalar(
                select(FinancialAccount).where(
                    FinancialAccount.account_type == "deposit_clearing",
                    FinancialAccount.network_id == network.id,
                    FinancialAccount.asset_token_id == trx.id,
                )
            )
            if trx_clearing_account is None:
                trx_clearing_account = FinancialAccount(
                    account_type="deposit_clearing",
                    wallet_id=None,
                    network_id=network.id,
                    asset_token_id=trx.id,
                    is_active=True,
                )
                session.add(trx_clearing_account)
            session.add_all(
                [
                    wallet_account,
                    trx_wallet_account,
                    reserved_account,
                    trx_reserved_account,
                ]
            )
            usdt_opening_deposit = await _opening_deposit_observation(
                session=session,
                network_id=network.id,
                token=usdt,
                wallet_address_id=wallet_address.id,
                recipient_address=address,
                suffix=suffix,
                amount_base_units=60_000_000,
                now=now,
            )
            trx_opening_deposit = await _opening_deposit_observation(
                session=session,
                network_id=network.id,
                token=trx,
                wallet_address_id=wallet_address.id,
                recipient_address=address,
                suffix=suffix,
                amount_base_units=1_000_000,
                now=now,
            )
            ledger = FinancialLedgerService(session)
            await ledger._post_journal(
                operation_id=None,
                journal_type="deposit",
                idempotency_key=f"withdrawal-opening-usdt:{suffix}",
                deposit_observation_id=usdt_opening_deposit.id,
                postings=(
                    (usdt_clearing_account.id, "debit", Decimal("60")),
                    (wallet_account.id, "credit", Decimal("60")),
                ),
            )
            await _mark_opening_deposit_credited(
                session,
                usdt_opening_deposit,
                now,
            )
            await ledger._post_journal(
                operation_id=None,
                journal_type="deposit",
                idempotency_key=f"withdrawal-opening-trx:{suffix}",
                deposit_observation_id=trx_opening_deposit.id,
                postings=(
                    (trx_clearing_account.id, "debit", Decimal("1")),
                    (trx_wallet_account.id, "credit", Decimal("1")),
                ),
            )
            await _mark_opening_deposit_credited(
                session,
                trx_opening_deposit,
                now,
            )
            fee_assessment = FeeAssessment(
                operation_id=operation.id,
                network_id=network.id,
                fee_token_id=usdt.id,
                fee_amount=Decimal("20"),
                fee_usd_amount=Decimal("20"),
                status="reserved",
            )
            principal_journal = FinancialJournal(
                operation_id=operation.id,
                journal_type="withdrawal_reservation",
                idempotency_key=f"pg-principal:{suffix}",
                status="draft",
            )
            fee_journal = FinancialJournal(
                operation_id=operation.id,
                journal_type="reservation",
                idempotency_key=f"pg-fee:{suffix}",
                status="draft",
            )
            session.add_all([fee_assessment, principal_journal, fee_journal])
            await session.flush()
            session.add_all(
                [
                    FinancialPosting(
                        journal_id=principal_journal.id,
                        account_id=wallet_account.id,
                        side="debit",
                        amount=Decimal("40"),
                    ),
                    FinancialPosting(
                        journal_id=principal_journal.id,
                        account_id=reserved_account.id,
                        side="credit",
                        amount=Decimal("40"),
                    ),
                    FinancialPosting(
                        journal_id=principal_journal.id,
                        account_id=trx_wallet_account.id,
                        side="debit",
                        amount=Decimal("1"),
                    ),
                    FinancialPosting(
                        journal_id=principal_journal.id,
                        account_id=trx_reserved_account.id,
                        side="credit",
                        amount=Decimal("1"),
                    ),
                    FinancialPosting(
                        journal_id=fee_journal.id,
                        account_id=wallet_account.id,
                        side="debit",
                        amount=Decimal("20"),
                    ),
                    FinancialPosting(
                        journal_id=fee_journal.id,
                        account_id=reserved_account.id,
                        side="credit",
                        amount=Decimal("20"),
                    ),
                ]
            )
            await session.flush()
            principal_journal.status = "posted"
            principal_journal.posted_at = now
            fee_journal.status = "posted"
            fee_journal.posted_at = now
            await session.flush()
            if final_state in {"APPROVED", "SIGNING", "SIGNED"}:
                session.add(
                    WithdrawalReviewDecision(
                        operation_id=operation.id,
                        action="approved",
                        actor="admin:isolated-postgres-test",
                        idempotency_key=f"pg-approval:{suffix}",
                    )
                )
                await session.flush()
                operation.review_status = "approved"
                await session.flush()
            intent = TronWithdrawalIntent(
                id=uuid4(),
                quote_id=quote.id,
                status="CREATED",
                intent_fingerprint=TronWithdrawalIntentService._intent_fingerprint(
                    quote=quote,
                    network=network,
                    token=usdt,
                    recipient=quote.recipient_address,
                ),
                resource_estimate={
                    "observed_at": (confirmed_at - timedelta(seconds=1)).isoformat(),
                    "maximum_fee_sun": 1_000_000,
                    "estimated_fee_sun": 100_000,
                    "provider_id": "isolated-postgres-fixture",
                },
            )
            session.add(intent)
            await session.flush()
            txid = transaction_id or suffix.rjust(64, "0")
            unsigned_hash = suffix.ljust(64, "d")
            signed_hash = suffix.ljust(64, "e")
            transitions = [
                ("CREATED", "QUOTED"),
                ("QUOTED", "AWAITING_CONFIRMATION"),
                ("AWAITING_CONFIRMATION", "RESERVED"),
            ]
            if final_state in {"APPROVED", "SIGNING", "SIGNED"}:
                transitions.append(("RESERVED", "APPROVED"))
            if final_state in {"SIGNING", "SIGNED"}:
                transitions.append(("APPROVED", "SIGNING"))
            if final_state not in {"RESERVED", "APPROVED", "SIGNING", "SIGNED"}:
                raise AssertionError(f"Unsupported fixture terminal state: {final_state}")
            for old_state, new_state in transitions:
                if new_state == "RESERVED":
                    intent.operation_id = operation.id
                intent.status = new_state
                session.add(
                    TronWithdrawalAuditEvent(
                        intent_id=intent.id,
                        from_state=old_state,
                        to_state=new_state,
                        actor="isolated-test",
                        evidence_hash="f" * 64,
                        created_at=(
                            quote.expires_at - timedelta(seconds=1)
                            if (
                                new_state == "RESERVED"
                                and quote_expired_after_reservation
                            )
                            else now
                        ),
                    )
                )
                await session.flush()
            if final_state == "RESERVED":
                return intent.id, txid, suffix
            if final_state == "APPROVED":
                return intent.id, txid, suffix
            if final_state == "SIGNING":
                return intent.id, txid, suffix
            intent.unsigned_transaction_hash = unsigned_hash
            intent.transaction_id = txid
            intent.signed_transaction_hash = signed_hash
            intent.status = "SIGNED"
            session.add(
                TronWithdrawalAuditEvent(
                    intent_id=intent.id,
                    from_state="SIGNING",
                    to_state="SIGNED",
                    actor="isolated-test",
                    evidence_hash=signed_hash,
                )
            )
            await session.flush()
            signed = TronWithdrawalSignedTransaction(
                id=uuid4(),
                intent_id=intent.id,
                signer_id="isolated-mock",
                signing_request_fingerprint="1" * 64,
                unsigned_transaction_hash=unsigned_hash,
                signed_transaction_hash=signed_hash,
                transaction_id=txid,
                encrypted_signed_transaction="mock-ciphertext-only",
            )
            session.add(signed)
            await session.flush()
        return intent.id, txid, suffix


async def _assert_operation_journals_balanced(
    session: AsyncSession,
    operation_id: UUID,
) -> int:
    debits = func.coalesce(
        func.sum(
            case(
                (FinancialPosting.side == "debit", FinancialPosting.amount),
                else_=Decimal("0"),
            )
        ),
        Decimal("0"),
    )
    credits = func.coalesce(
        func.sum(
            case(
                (FinancialPosting.side == "credit", FinancialPosting.amount),
                else_=Decimal("0"),
            )
        ),
        Decimal("0"),
    )
    rows = (
        await session.execute(
            select(FinancialJournal.id, debits, credits)
            .join(FinancialPosting, FinancialPosting.journal_id == FinancialJournal.id)
            .where(
                FinancialJournal.operation_id == operation_id,
                FinancialJournal.status == "posted",
            )
            .group_by(FinancialJournal.id)
        )
    ).all()
    assert rows
    for _, debit_total, credit_total in rows:
        assert Decimal(str(debit_total)) == Decimal(str(credit_total))
    return len(rows)


@pytest.mark.asyncio
async def test_postgres_rejects_duplicate_signed_transaction_identity(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> None:
    first_intent, txid, _ = await _create_signed_intent(withdrawal_sessions)
    with pytest.raises(IntegrityError):
        await _create_signed_intent(
            withdrawal_sessions,
            transaction_id=txid,
        )

    async with withdrawal_sessions() as session:
        assert await session.get(TronWithdrawalIntent, first_intent) is not None


async def _load_intent_owner(
    sessions: async_sessionmaker[AsyncSession],
    intent_id: UUID,
) -> tuple[UUID, int, UUID]:
    async with sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        if intent is None or intent.operation_id is None:
            raise AssertionError("Fixture withdrawal intent is incomplete")
        quote = await session.get(TransferQuote, intent.quote_id)
        if quote is None:
            raise AssertionError("Fixture withdrawal quote is missing")
        return quote.id, quote.user_id, intent.operation_id


async def _operator_approve(
    session: AsyncSession,
    *,
    quote_id: UUID,
    idempotency_key: str,
) -> TronWithdrawalIntent:
    settings = get_settings().model_copy(update={"network_mode": "mainnet"})
    result = await ReviewedWithdrawalService(
        session,
        settings,
        AdapterRegistry(settings),
        cast(PriceService, None),
    ).approve(
        quote_id=quote_id,
        actor="admin:isolated-postgres-test",
        idempotency_key=idempotency_key,
    )
    if not isinstance(result, TronWithdrawalIntent):
        raise AssertionError("Expected reviewed TRON withdrawal intent")
    return result


@pytest.mark.asyncio
async def test_postgres_reserved_withdrawal_approves_idempotently(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> None:
    intent_id, _, _ = await _create_signed_intent(
        withdrawal_sessions,
        final_state="RESERVED",
    )
    quote_id, _, operation_id = await _load_intent_owner(
        withdrawal_sessions,
        intent_id,
    )
    async with withdrawal_sessions() as session:
        approved = await _operator_approve(
            session,
            quote_id=quote_id,
            idempotency_key=f"pg-approve:{operation_id}",
        )
        assert approved.status == "APPROVED"
        replay = await _operator_approve(
            session,
            quote_id=quote_id,
            idempotency_key=f"pg-approve:{operation_id}",
        )
        assert replay.status == "APPROVED"


@pytest.mark.asyncio
async def test_postgres_rejects_operator_approval_without_decision(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> None:
    intent_id, _, _ = await _create_signed_intent(
        withdrawal_sessions,
        final_state="RESERVED",
    )
    quote_id, _, _ = await _load_intent_owner(
        withdrawal_sessions,
        intent_id,
    )
    async with withdrawal_sessions() as session:
        service = TronWithdrawalIntentService(session)
        with pytest.raises(FinancialLedgerConflict, match="approved operator decision"):
            await service.admin_approve(
                quote_id=quote_id,
                actor="admin:isolated-postgres-test",
            )
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None
        assert intent.status == "RESERVED"


@pytest.mark.asyncio
async def test_postgres_concurrent_approval_callbacks_create_one_transition(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> None:
    intent_id, _, _ = await _create_signed_intent(
        withdrawal_sessions,
        final_state="RESERVED",
    )
    quote_id, _, operation_id = await _load_intent_owner(
        withdrawal_sessions,
        intent_id,
    )
    ready = 0
    ready_lock = asyncio.Lock()
    both_ready = asyncio.Event()

    async def approve_once() -> str:
        nonlocal ready
        async with withdrawal_sessions() as session:
            async with ready_lock:
                ready += 1
                if ready == 2:
                    both_ready.set()
            await both_ready.wait()
            intent = await _operator_approve(
                session,
                quote_id=quote_id,
                idempotency_key=f"pg-approve:{operation_id}",
            )
            return intent.status

    results = await asyncio.gather(approve_once(), approve_once())
    assert results == ["APPROVED", "APPROVED"]

    async with withdrawal_sessions() as session:
        events = await session.scalar(
            select(text("count(*)"))
            .select_from(TronWithdrawalAuditEvent)
            .where(
                TronWithdrawalAuditEvent.intent_id == intent_id,
                TronWithdrawalAuditEvent.to_state == "APPROVED",
            )
        )
    assert events == 1


@pytest.mark.asyncio
async def test_postgres_recovers_reserved_intent_after_quote_expiry(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    intent_id, _, _ = await _create_signed_intent(
        withdrawal_sessions,
        final_state="RESERVED",
        quote_expired_after_reservation=True,
    )
    quote_id, user_id, operation_id = await _load_intent_owner(
        withdrawal_sessions,
        intent_id,
    )
    async with withdrawal_sessions() as session:
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "tron_mainnet")
        )
        if network is None:
            raise AssertionError("Migration did not seed the TRON Mainnet identity")
        token = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "USDT",
            )
        )
        trx = await session.scalar(
            select(SupportedToken).where(
                SupportedToken.network_id == network.id,
                SupportedToken.symbol == "TRX",
            )
        )
        if token is None or trx is None:
            raise AssertionError("Migration did not seed Mainnet USDT/TRX identities")
        assert not network.is_active and not token.is_active and not trx.is_active
        journal_count_before = await session.scalar(
            select(text("count(*)")).select_from(FinancialJournal)
        )

    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    async with withdrawal_sessions() as session:
        operation = await FinancialLedgerService(session).reserve_tron_withdrawal(
            quote_id=quote_id,
            user_id=user_id,
        )
        assert operation.id == operation_id
        approved = await _operator_approve(
            session,
            quote_id=quote_id,
            idempotency_key=f"pg-approve:{operation_id}",
        )
        assert approved.status == "APPROVED"
        journal_count_after = await session.scalar(
            select(text("count(*)")).select_from(FinancialJournal)
        )
        assert journal_count_after == journal_count_before


@pytest.mark.asyncio
async def test_postgres_rejects_illegal_withdrawal_state_jump(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> None:
    intent_id, _, _ = await _create_signed_intent(withdrawal_sessions)
    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None
        intent.status = "APPROVED"
        with pytest.raises(DBAPIError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_postgres_rejects_resource_estimate_mutation(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> None:
    intent_id, _, _ = await _create_signed_intent(
        withdrawal_sessions,
        final_state="RESERVED",
    )
    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None
        intent.resource_estimate = {"tampered": True}
        with pytest.raises(DBAPIError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_postgres_audit_events_are_append_only(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> None:
    intent_id, _, _ = await _create_signed_intent(
        withdrawal_sessions,
        final_state="RESERVED",
    )
    async with withdrawal_sessions() as session:
        audit = await session.scalar(
            select(TronWithdrawalAuditEvent)
            .where(TronWithdrawalAuditEvent.intent_id == intent_id)
            .order_by(TronWithdrawalAuditEvent.created_at)
        )
        assert audit is not None
        audit.evidence_hash = "0" * 64
        with pytest.raises(DBAPIError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_postgres_allows_only_one_broadcast_attempt_per_intent(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
) -> None:
    intent_id, txid, _ = await _create_signed_intent(withdrawal_sessions)
    barrier = asyncio.Barrier(2)

    async def insert_attempt(request_hash: str) -> bool:
        async with withdrawal_sessions() as session:
            await barrier.wait()
            session.add(
                TronWithdrawalBroadcastAttempt(
                    id=uuid4(),
                    intent_id=intent_id,
                    transaction_id=txid,
                    status="started",
                    request_hash=request_hash,
                )
            )
            try:
                await session.commit()
                return True
            except IntegrityError:
                await session.rollback()
                return False

    results = await asyncio.gather(
        insert_attempt("2" * 64),
        insert_attempt("3" * 64),
    )
    assert sorted(results) == [False, True]

    async with withdrawal_sessions() as session:
        count = await session.scalar(
            select(text("count(*)"))
            .select_from(TronWithdrawalBroadcastAttempt)
            .where(TronWithdrawalBroadcastAttempt.intent_id == intent_id)
        )
    assert count == 1


@pytest.mark.asyncio
async def test_postgres_concurrent_withdrawals_reserve_only_available_balance(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    mainnet_routes_remain_disabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del mainnet_routes_remain_disabled
    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    first_quote, second_quote, user_id, wallet_id = await _create_race_withdrawals(
        withdrawal_sessions
    )
    ready = 0
    ready_lock = asyncio.Lock()
    both_ready = asyncio.Event()

    async def reserve_once(quote_id: UUID) -> FinancialOperation | BaseException:
        nonlocal ready
        async with withdrawal_sessions() as session:
            async with ready_lock:
                ready += 1
                if ready == 2:
                    both_ready.set()
            await both_ready.wait()
            try:
                return await FinancialLedgerService(session).reserve_tron_withdrawal(
                    quote_id=quote_id,
                    user_id=user_id,
                )
            except FinancialLedgerConflict as exc:
                return exc

    results = await asyncio.gather(
        reserve_once(first_quote),
        reserve_once(second_quote),
    )
    succeeded = [result for result in results if isinstance(result, FinancialOperation)]
    conflicts = [result for result in results if isinstance(result, FinancialLedgerConflict)]
    assert len(succeeded) == 1
    assert len(conflicts) == 1

    async with withdrawal_sessions() as session:
        operation = succeeded[0]
        assert operation.status == "reserved"
        journals = (
            await session.scalars(
                select(FinancialJournal).where(
                    FinancialJournal.operation_id == operation.id,
                    FinancialJournal.journal_type.in_(
                        ("withdrawal_reservation", "reservation")
                    ),
                    FinancialJournal.status == "posted",
                )
            )
        ).all()
        assert len(journals) == 2
        assert await _assert_operation_journals_balanced(session, operation.id) == 2
        network = await session.scalar(
            select(SupportedNetwork).where(SupportedNetwork.key == "tron_mainnet")
        )
        assert network is not None
        tokens = {
            token.symbol: token
            for token in (
                await session.scalars(
                    select(SupportedToken).where(
                        SupportedToken.network_id == network.id,
                        SupportedToken.symbol.in_(("TRX", "USDT")),
                    )
                )
            ).all()
        }
        assert set(tokens) == {"TRX", "USDT"}
        wallet_account = await session.scalar(
            select(FinancialAccount).where(
                FinancialAccount.account_type == "customer_wallet",
                FinancialAccount.wallet_id == wallet_id,
                FinancialAccount.asset_token_id == tokens["USDT"].id,
            )
        )
        reserved_account = await session.scalar(
            select(FinancialAccount).where(
                FinancialAccount.account_type == "customer_reserved",
                FinancialAccount.wallet_id == wallet_id,
                FinancialAccount.asset_token_id == tokens["USDT"].id,
            )
        )
        trx_wallet_account = await session.scalar(
            select(FinancialAccount).where(
                FinancialAccount.account_type == "customer_wallet",
                FinancialAccount.wallet_id == wallet_id,
                FinancialAccount.asset_token_id == tokens["TRX"].id,
            )
        )
        trx_reserved_account = await session.scalar(
            select(FinancialAccount).where(
                FinancialAccount.account_type == "customer_reserved",
                FinancialAccount.wallet_id == wallet_id,
                FinancialAccount.asset_token_id == tokens["TRX"].id,
            )
        )
        assert wallet_account is not None
        assert reserved_account is not None
        assert trx_wallet_account is not None
        assert trx_reserved_account is not None
        wallet_balance = await FinancialLedgerService(session)._account_balance(
            wallet_account.id
        )
        reserved_balance = await FinancialLedgerService(session)._account_balance(
            reserved_account.id
        )
        assert wallet_balance == Decimal("0")
        assert reserved_balance == Decimal("60")
        assert await FinancialLedgerService(session)._account_balance(
            trx_wallet_account.id
        ) == Decimal("0")
        assert await FinancialLedgerService(session)._account_balance(
            trx_reserved_account.id
        ) == Decimal("1")
        operations = (
            await session.scalars(
                select(FinancialOperation).where(
                    FinancialOperation.quote_id.in_((first_quote, second_quote))
                )
            )
        ).all()
        assert len(operations) == 1
        intents = (
            await session.scalars(
                select(TronWithdrawalIntent).where(
                    TronWithdrawalIntent.quote_id.in_((first_quote, second_quote))
                )
            )
        ).all()
        assert sorted(intent.status for intent in intents) == [
            "AWAITING_CONFIRMATION",
            "RESERVED",
        ]


def _unsigned_tron_transfer(
    *,
    owner_address: str,
    call: TronTrc20Call,
    now_ms: int,
) -> dict[str, object]:
    owner_hex = TronTrc20TransactionBuilder._address_payload(owner_address).hex()
    contract_hex = TronTrc20TransactionBuilder._address_payload(
        call.contract_address
    ).hex()
    return {
        "raw_data": {
            "ref_block_bytes": "0001",
            "ref_block_hash": "0011223344556677",
            "expiration": now_ms + 90_000,
            "timestamp": now_ms - 1_000,
            "fee_limit": 500_000,
            "contract": [
                {
                    "type": "TriggerSmartContract",
                    "parameter": {
                        "type_url": "type.googleapis.com/protocol.TriggerSmartContract",
                        "value": {
                            "owner_address": owner_hex,
                            "contract_address": contract_hex,
                            "data": call.calldata,
                            "call_value": 0,
                        },
                    },
                }
            ],
        }
    }


class _TimeoutSigner:
    signer_id = "isolated-timeout-signer"

    def __init__(self, *, completed_before_timeout: bool) -> None:
        self.completed_before_timeout = completed_before_timeout
        self.completed = False
        self.calls = 0
        self.authorizations: list[TronSigningAuthorization] = []

    async def sign_transaction(
        self,
        *,
        authorization: TronSigningAuthorization,
        unsigned_transaction: dict[str, object],
    ) -> TronSignedPayload:
        del unsigned_transaction
        self.calls += 1
        self.authorizations.append(authorization)
        if self.completed_before_timeout:
            self.completed = True
        raise TimeoutError("simulated signer response timeout")


@pytest.mark.asyncio
@pytest.mark.parametrize("completed_before_timeout", [False, True])
async def test_postgres_signer_timeout_is_uncertain_and_never_resigns(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    mainnet_routes_remain_disabled: None,
    monkeypatch: pytest.MonkeyPatch,
    completed_before_timeout: bool,
) -> None:
    del mainnet_routes_remain_disabled
    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    intent_id, _, suffix = await _create_signed_intent(
        withdrawal_sessions,
        final_state="APPROVED",
    )
    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None
        quote = await session.get(TransferQuote, intent.quote_id)
        assert quote is not None and quote.recipient_address is not None
        network = await session.get(SupportedNetwork, quote.network_id)
        token = await session.get(SupportedToken, quote.asset_token_id)
        assert network is not None and token is not None
        await _activate_mock_mainnet_route(session, quote.id)
        owner_address = tron_address_from_private_key(suffix.rjust(64, "0"))
        call = TronTrc20TransactionBuilder.build_transfer(
            network=network,
            token=token,
            recipient_address=quote.recipient_address,
            amount=quote.amount,
            quote_id=quote.id,
            wallet_id=quote.wallet_id,
        )
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        unsigned_transaction = _unsigned_tron_transfer(
            owner_address=owner_address,
            call=call,
            now_ms=now_ms,
        )
        signer = _TimeoutSigner(completed_before_timeout=completed_before_timeout)
        service = TronWithdrawalSigningService(
            session,
            get_settings(),
            signer=signer,
        )
        with pytest.raises(TronSigningError, match="outcome is uncertain"):
            await service.sign_and_persist(
                intent_id=intent_id,
                unsigned_transaction=unsigned_transaction,
                now_ms=now_ms,
            )
        assert signer.calls == 1
        assert signer.completed is completed_before_timeout
        authorization = signer.authorizations[0]
        assert authorization.intent_fingerprint == intent.intent_fingerprint

    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None
        assert intent.status == "UNCERTAIN"
        assert intent.unsigned_transaction_hash is None
        assert intent.transaction_id is None
        assert (
            await session.scalar(
                select(func.count(TronWithdrawalSignedTransaction.id)).where(
                    TronWithdrawalSignedTransaction.intent_id == intent_id
                )
            )
            == 0
        )
        timeout_events = (
            await session.scalars(
                select(TronWithdrawalAuditEvent)
                .where(
                    TronWithdrawalAuditEvent.intent_id == intent_id,
                    TronWithdrawalAuditEvent.to_state.in_(("SIGNING", "UNCERTAIN")),
                )
                .order_by(TronWithdrawalAuditEvent.created_at)
            )
        ).all()
        assert [event.to_state for event in timeout_events] == ["SIGNING", "UNCERTAIN"]
        assert timeout_events[0].evidence_hash == timeout_events[1].evidence_hash
        retry = TronWithdrawalSigningService(
            session,
            get_settings(),
            signer=signer,
        )
        with pytest.raises(TronSigningError, match="not approved"):
            await retry.sign_and_persist(
                intent_id=intent_id,
                unsigned_transaction=unsigned_transaction,
                now_ms=now_ms,
            )
        assert signer.calls == 1


class _TimeoutBroadcastClient:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        intent_id: UUID,
        transaction_id: str,
    ) -> None:
        self.sessions = sessions
        self.intent_id = intent_id
        self.transaction_id = transaction_id
        self.calls = 0
        self.persisted_before_request = False

    async def broadcast_transaction(
        self,
        *,
        signed_transaction_hex: str,
        network_key: str,
        transaction_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> object:
        del signed_transaction_hex
        assert network_key == "tron_mainnet"
        assert transaction_id == self.transaction_id
        assert idempotency_key == self.transaction_id
        self.calls += 1
        async with self.sessions() as session:
            intent = await session.get(TronWithdrawalIntent, self.intent_id)
            attempt = await session.scalar(
                select(TronWithdrawalBroadcastAttempt).where(
                    TronWithdrawalBroadcastAttempt.intent_id == self.intent_id
                )
            )
            self.persisted_before_request = (
                intent is not None
                and intent.status == "SUBMITTED"
                and intent.transaction_id == self.transaction_id
                and attempt is not None
                and attempt.status == "started"
                and attempt.transaction_id == self.transaction_id
                and attempt.request_hash == request_fingerprint
            )
        raise TimeoutError("simulated broadcaster timeout")


@pytest.mark.asyncio
async def test_postgres_broadcast_timeout_persists_identity_and_recovery_queries_it(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    mainnet_routes_remain_disabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del mainnet_routes_remain_disabled
    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    intent_id, transaction_id, suffix = await _create_signed_intent(withdrawal_sessions)
    owner_address = tron_address_from_private_key(suffix.rjust(64, "0"))
    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None
        signed_hash = intent.signed_transaction_hash
        unsigned_hash = intent.unsigned_transaction_hash
        assert signed_hash is not None and unsigned_hash is not None
        await _activate_mock_mainnet_route(session, intent.quote_id)
    monkeypatch.setattr(
        TronSignedTransactionStore,
        "decrypt_for_broadcast",
        lambda self, record: _async_value("01"),
    )
    monkeypatch.setattr(
        TronSignedTransactionStore,
        "_wallet_address",
        lambda self, wallet_id: _async_value(owner_address),
    )
    monkeypatch.setattr(
        TronSignedTransactionVerifier,
        "verify",
        staticmethod(
            lambda **_kwargs: VerifiedTronSignedTransaction(
                transaction_id=transaction_id,
                unsigned_transaction_hash=unsigned_hash,
                signed_transaction_hash=signed_hash,
                signer_address=owner_address,
                signed_transaction_hex="01",
            )
        ),
    )
    client = _TimeoutBroadcastClient(
        withdrawal_sessions,
        intent_id,
        transaction_id,
    )
    provider = _MockReconciliationProvider(info=None)
    async with withdrawal_sessions() as session:
        broadcaster = TronWithdrawalBroadcaster(session, get_settings(), client=client)
        with pytest.raises(TronBroadcastUncertain, match="will not be resubmitted"):
            await broadcaster.broadcast(intent_id=intent_id)
        assert client.calls == 1
        assert client.persisted_before_request
        with pytest.raises(TronBroadcastError, match="not durably signed"):
            await broadcaster.broadcast(intent_id=intent_id)
        assert client.calls == 1

    async with withdrawal_sessions() as session:
        worker = TronWithdrawalReconciliationWorker(
            session,
            get_settings(),
            provider,
        )
        assert await worker.reconcile(intent_id=intent_id) == "UNCERTAIN"
        assert provider.queried_transaction_ids == [transaction_id]

    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None
        assert intent.status == "UNCERTAIN"
        assert intent.transaction_id == transaction_id
        attempts = (
            await session.scalars(
                select(TronWithdrawalBroadcastAttempt).where(
                    TronWithdrawalBroadcastAttempt.intent_id == intent_id
                )
            )
        ).all()
        assert len(attempts) == 1
        assert attempts[0].status == "uncertain"
        assert (
            await session.scalar(
                select(func.count(FinancialJournal.id)).where(
                    FinancialJournal.operation_id == intent.operation_id,
                    FinancialJournal.journal_type == "withdrawal_release",
                )
            )
            == 0
        )


def _mock_transaction_info(transaction_id: str, *, succeeded: bool) -> TronTransactionInfo:
    return TronTransactionInfo(
        transaction_hash=transaction_id,
        block_number=100,
        contract_address=TRON_MAINNET_USDT_CONTRACT,
        succeeded=succeeded,
        logs=(),
        fee_sun=100_000,
    )


@pytest.mark.asyncio
async def test_postgres_worker_restart_settles_solidified_transfer_exactly_once(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    mainnet_routes_remain_disabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del mainnet_routes_remain_disabled
    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    intent_id, transaction_id, suffix = await _create_signed_intent(withdrawal_sessions)
    await _mark_broadcast_uncertain(withdrawal_sessions, intent_id)
    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None
        await _activate_mock_mainnet_route(session, intent.quote_id)
    recipient = tron_address_from_private_key("02" * 32)
    sender = tron_address_from_private_key(suffix.rjust(64, "0"))
    event = _successful_transfer_event(
        transaction_id=transaction_id,
        sender=sender,
        recipient=recipient,
    )
    provider = _MockReconciliationProvider(
        info=_mock_transaction_info(transaction_id, succeeded=True),
        events=(event,),
        timeout_on_solidified_info_once=True,
    )
    async with withdrawal_sessions() as session:
        worker = TronWithdrawalReconciliationWorker(
            session,
            get_settings(),
            provider,
        )
        with pytest.raises(TimeoutError, match="simulated reconciliation interruption"):
            await worker.reconcile(intent_id=intent_id)
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None and intent.status == "UNCERTAIN"

    async with withdrawal_sessions() as session:
        worker = TronWithdrawalReconciliationWorker(
            session,
            get_settings(),
            provider,
        )
        assert await worker.reconcile(intent_id=intent_id) == "COMPLETED"
        with pytest.raises(FinancialLedgerConflict):
            await worker.reconcile(intent_id=intent_id)

    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None and intent.status == "COMPLETED"
        assert intent.operation_id is not None
        operation = await session.get(FinancialOperation, intent.operation_id)
        assert operation is not None and operation.status == "succeeded"
        assessment = await session.scalar(
            select(FeeAssessment).where(FeeAssessment.operation_id == operation.id)
        )
        assert assessment is not None and assessment.status == "accrued"
        settlements = await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.operation_id == operation.id,
                FinancialJournal.journal_type == "withdrawal_settlement",
                FinancialJournal.status == "posted",
            )
        )
        assert settlements == 1
        assert await _assert_operation_journals_balanced(session, operation.id) == 4
        assert (
            await session.scalar(
                select(func.count(FinancialJournal.id)).where(
                    FinancialJournal.operation_id == operation.id,
                    FinancialJournal.journal_type == "withdrawal_settlement",
                    FinancialJournal.status == "posted",
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_postgres_incorrect_transfer_event_cannot_settle_or_release(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    mainnet_routes_remain_disabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del mainnet_routes_remain_disabled
    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    intent_id, transaction_id, suffix = await _create_signed_intent(withdrawal_sessions)
    await _mark_broadcast_uncertain(withdrawal_sessions, intent_id)
    event = _successful_transfer_event(
        transaction_id=transaction_id,
        sender=tron_address_from_private_key(suffix.rjust(64, "0")),
        recipient=tron_address_from_private_key("02" * 32),
        amount_base_units=40_000_001,
    )
    provider = _MockReconciliationProvider(
        info=_mock_transaction_info(transaction_id, succeeded=True),
        events=(event,),
    )
    async with withdrawal_sessions() as session:
        worker = TronWithdrawalReconciliationWorker(
            session,
            get_settings(),
            provider,
        )
        assert await worker.reconcile(intent_id=intent_id) == "MANUAL_REVIEW"

    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None and intent.status == "MANUAL_REVIEW"
        assert intent.operation_id is not None
        operation = await session.get(FinancialOperation, intent.operation_id)
        assert operation is not None and operation.status == "reserved"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.operation_id == operation.id,
                FinancialJournal.journal_type.in_(
                    ("withdrawal_settlement", "withdrawal_release")
                ),
            )
        ) == 0


@pytest.mark.asyncio
async def test_postgres_definitive_failure_releases_reservation_once(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    mainnet_routes_remain_disabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del mainnet_routes_remain_disabled
    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    intent_id, transaction_id, _ = await _create_signed_intent(withdrawal_sessions)
    await _mark_broadcast_uncertain(withdrawal_sessions, intent_id)
    provider = _MockReconciliationProvider(
        info=_mock_transaction_info(transaction_id, succeeded=False),
    )
    async with withdrawal_sessions() as session:
        worker = TronWithdrawalReconciliationWorker(
            session,
            get_settings(),
            provider,
        )
        assert await worker.reconcile(intent_id=intent_id) == "FAILED"
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None and intent.operation_id is not None
        evidence_hash = await session.scalar(
            select(TronWithdrawalAuditEvent.evidence_hash).where(
                TronWithdrawalAuditEvent.intent_id == intent_id,
                TronWithdrawalAuditEvent.from_state == "CONFIRMING",
                TronWithdrawalAuditEvent.to_state == "FAILED",
            )
        )
        assert evidence_hash is not None
        await FinancialLedgerService(session).release_failed_tron_withdrawal(
            operation_id=intent.operation_id,
            evidence_hash=evidence_hash,
            actor="isolated-idempotency-test",
            actual_fee_sun=100_000,
        )

    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None and intent.status == "FAILED"
        assert intent.operation_id is not None
        operation = await session.get(FinancialOperation, intent.operation_id)
        assert operation is not None and operation.status == "failed"
        assessment = await session.scalar(
            select(FeeAssessment).where(FeeAssessment.operation_id == operation.id)
        )
        assert assessment is not None and assessment.status == "released"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.operation_id == operation.id,
                FinancialJournal.journal_type == "withdrawal_release",
                FinancialJournal.status == "posted",
            )
        ) == 1
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.operation_id == operation.id,
                FinancialJournal.journal_type == "release",
                FinancialJournal.status == "posted",
            )
        ) == 1
        assert await _assert_operation_journals_balanced(session, operation.id) == 4


@pytest.mark.asyncio
async def test_postgres_missing_transaction_data_does_not_release_reservation(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    mainnet_routes_remain_disabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del mainnet_routes_remain_disabled
    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    intent_id, _, _ = await _create_signed_intent(withdrawal_sessions)
    await _mark_broadcast_uncertain(withdrawal_sessions, intent_id)
    provider = _MockReconciliationProvider(info=None)
    async with withdrawal_sessions() as session:
        worker = TronWithdrawalReconciliationWorker(
            session,
            get_settings(),
            provider,
        )
        assert await worker.reconcile(intent_id=intent_id) == "UNCERTAIN"

    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None and intent.status == "UNCERTAIN"
        assert intent.operation_id is not None
        operation = await session.get(FinancialOperation, intent.operation_id)
        assert operation is not None and operation.status == "reserved"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.operation_id == operation.id,
                FinancialJournal.journal_type.in_(("release", "withdrawal_release")),
            )
        ) == 0
        assert await _assert_operation_journals_balanced(session, operation.id) == 2


@pytest.mark.asyncio
async def test_postgres_partial_release_failure_rolls_back_without_unbalanced_journals(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    mainnet_routes_remain_disabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del mainnet_routes_remain_disabled
    monkeypatch.setattr(
        "app.core.financial_execution.assert_financial_execution_allowed",
        lambda _operation: None,
    )
    intent_id, transaction_id, _ = await _create_signed_intent(withdrawal_sessions)
    await _mark_broadcast_uncertain(withdrawal_sessions, intent_id)
    provider = _MockReconciliationProvider(
        info=_mock_transaction_info(transaction_id, succeeded=False),
    )

    async def fail_fee_release(
        self: FinancialLedgerService,
        operation_id: UUID,
        *,
        idempotency_key: str,
    ) -> FeeAssessment:
        del self, operation_id, idempotency_key
        raise RuntimeError("simulated fee-release persistence failure")

    monkeypatch.setattr(FinancialLedgerService, "release_fee", fail_fee_release)
    async with withdrawal_sessions() as session:
        worker = TronWithdrawalReconciliationWorker(
            session,
            get_settings(),
            provider,
        )
        with pytest.raises(RuntimeError, match="fee-release persistence failure"):
            await worker.reconcile(intent_id=intent_id)

    async with withdrawal_sessions() as session:
        intent = await session.get(TronWithdrawalIntent, intent_id)
        assert intent is not None and intent.status == "CONFIRMING"
        assert intent.operation_id is not None
        operation = await session.get(FinancialOperation, intent.operation_id)
        assert operation is not None and operation.status == "reserved"
        assessment = await session.scalar(
            select(FeeAssessment).where(FeeAssessment.operation_id == operation.id)
        )
        assert assessment is not None and assessment.status == "reserved"
        assert await session.scalar(
            select(func.count(FinancialJournal.id)).where(
                FinancialJournal.operation_id == operation.id,
                FinancialJournal.journal_type.in_(("release", "withdrawal_release")),
            )
        ) == 0
        assert await _assert_operation_journals_balanced(session, operation.id) == 2


async def _async_value(value: str) -> str:
    return value


@pytest.mark.asyncio
async def test_worker_resumes_a_durable_signed_withdrawal_after_restart(
    withdrawal_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    intent_id, _, _ = await _create_signed_intent(
        withdrawal_sessions,
        final_state="SIGNED",
    )
    broadcast_intents: list[UUID] = []

    class MockBroadcaster:
        def __init__(self, session: AsyncSession, settings: object) -> None:
            del session, settings

        async def broadcast(self, *, intent_id: UUID) -> None:
            broadcast_intents.append(intent_id)

    monkeypatch.setattr(
        "app.core.financial_execution.FINANCIAL_EXECUTION_ENABLED",
        True,
    )
    monkeypatch.setattr(
        "app.services.tron_withdrawal_broadcaster.TronWithdrawalBroadcaster",
        MockBroadcaster,
    )
    async with withdrawal_sessions() as session:
        worker = TronWithdrawalReconciliationWorker(
            session,
            get_settings(),
            _MockReconciliationProvider(info=None),
        )
        assert await worker.run_once() >= 1

    assert broadcast_intents.count(intent_id) == 1

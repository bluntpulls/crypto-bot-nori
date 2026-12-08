"""Append-only accounting for transfer fee reservations and Treasury expectations."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

import base58
from sqlalchemy import case, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.adapters.tron_treasury_liquidity import (
    TronTreasuryLiquidityProvider,
)
from app.core import financial_execution
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.mainnet_networks import (
    SOLANA_MAINNET_NETWORK_KEY,
    evm_mainnet_identity,
    is_evm_mainnet_network,
    is_solana_mainnet_network,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NATIVE_EVENT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_TRX_DECIMALS,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
    validate_mainnet_trx_asset_identity,
    validate_mainnet_trx_identity,
    validate_mainnet_usdt_asset_identity,
    validate_mainnet_usdt_identity,
)
from app.core.tron_trc20 import TRC20_TRANSFER_TOPIC
from app.database.enums import AssetKind, CheckStatus, TxDirection, TxStatus, UserStatus
from app.database.models import (
    BingxPayoutDestinationVersion,
    Deposit,
    EthereumWithdrawalExecution,
    FeeAssessment,
    FeePayout,
    FeePayoutOutbox,
    FinancialAccount,
    FinancialJournal,
    FinancialOperation,
    FinancialPosting,
    PaymentCheck,
    PaymentCheckClaim,
    SolanaWithdrawalAuditEvent,
    SolanaWithdrawalIntent,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    TreasuryAccount,
    TreasuryCrossNetworkClearing,
    TreasuryLiquidityPosition,
    TreasurySettlement,
    TreasurySettlementApproval,
    TreasurySettlementIntent,
    TreasurySettlementItem,
    TreasuryTronPayoutExecution,
    TronDepositAuditEvent,
    TronDepositObservation,
    TronWithdrawalAuditEvent,
    TronWithdrawalIntent,
    User,
    Wallet,
    WalletAddress,
    WithdrawalReviewDecision,
)
from app.services.bingx_destination_approval import (
    BingxDestinationApprovalError,
    BingxDestinationApprovalService,
)
from app.services.fee_payout_fingerprint import compute_fee_payout_intent_fingerprint
from app.services.mainnet_asset_registry import (
    asset_route_for,
    asset_route_identity_matches,
    asset_route_matches,
    assets_for_network,
)
from app.services.transfer_quote_service import (
    MINIMUM_TRANSFER_USD,
    PLATFORM_FEE_USDT,
    POLICY_VERSION,
    TransferQuoteIntegrityError,
    TransferQuoteService,
)
from app.services.treasury_liquidity import (
    TreasuryLiquidityError,
    TreasuryLiquidityService,
)
from app.services.tron_wallet import validate_tron_address

_USDT = "USDT"
_USDT_DECIMALS = 6
_USDT_BASE_UNITS = 20_000_000
_ZERO = Decimal("0")
_MAX_OUTBOX_ATTEMPTS = 5


def _validate_tron_deposit_asset(
    network: SupportedNetwork,
    token: SupportedToken,
    observation: TronDepositObservation,
) -> int:
    try:
        if token.symbol == "USDT":
            validate_mainnet_usdt_identity(
                network_key=network.key,
                network_family=network.network_family,
                chain_id=network.chain_id,
                is_testnet=network.is_testnet,
                network_active=network.is_active,
                token_symbol=token.symbol,
                token_kind=token.kind.value,
                token_contract_address=token.contract_address or "",
                token_decimals=token.decimals,
                token_active=token.is_active,
            )
            expected_contract = TRON_MAINNET_USDT_CONTRACT
            expected_topic = TRC20_TRANSFER_TOPIC
            expected_decimals = TRON_MAINNET_USDT_DECIMALS
        elif token.symbol == "TRX":
            validate_mainnet_trx_identity(
                network_key=network.key,
                network_family=network.network_family,
                chain_id=network.chain_id,
                is_testnet=network.is_testnet,
                network_active=network.is_active,
                token_symbol=token.symbol,
                token_kind=token.kind.value,
                token_contract_address=token.contract_address,
                token_decimals=token.decimals,
                token_active=token.is_active,
            )
            expected_contract = TRON_MAINNET_NATIVE_CONTRACT_MARKER
            expected_topic = TRON_MAINNET_NATIVE_EVENT_MARKER
            expected_decimals = TRON_MAINNET_TRX_DECIMALS
        else:
            raise FinancialLedgerConflict(
                "TRON deposit asset is not an allowed Mainnet asset"
            )
    except ValueError as exc:
        raise FinancialLedgerConflict(
            "TRON deposit token identity is not configured for Mainnet"
        ) from exc

    if (
        observation.token_contract_address != expected_contract
        or observation.event_topic != expected_topic
        or observation.token_decimals != expected_decimals
        or token.decimals != expected_decimals
    ):
        raise FinancialLedgerConflict(
            "TRON deposit event metadata does not match the configured asset"
        )
    return expected_decimals


def _tron_deposit_idempotency_key(
    observation: TronDepositObservation,
    *,
    reversal: bool = False,
) -> str:
    prefix = "tron-deposit-reversal" if reversal else "tron-deposit"
    return (
        f"{prefix}:{observation.network_id}:{observation.transaction_hash}:"
        f"{observation.event_index}:{observation.token_contract_address}"
    )


class FinancialLedgerConflict(RuntimeError):
    """A requested accounting transition conflicts with immutable history."""


class FeePayoutDestinationUnavailable(FinancialLedgerConflict):
    """A valid Mainnet payout destination is not currently approved."""


@dataclass(frozen=True)
class InternalTransferResult:
    operation_id: UUID | None
    quote_id: UUID
    status: str
    recipient_user_id: int
    amount: Decimal
    fee_amount: Decimal
    network_key: str
    asset_symbol: str
    failure_code: str | None = None


class FinancialLedgerService:
    """Manage internal accounting only; this service never executes transfers."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _transition_solana_withdrawal(
        self,
        intent: SolanaWithdrawalIntent,
        *,
        to_state: str,
        actor: str,
        event_key: str,
        details: dict[str, object],
    ) -> None:
        allowed = {
            "requested": {"quoted"},
            "quoted": {"reserved", "expired", "recovery_required"},
            "reserved": {"pending_review"},
            "pending_review": {
                "approved",
                "rejected",
                "expired",
                "recovery_required",
            },
            "approved": {"signing_pending", "recovery_required"},
            "signing_pending": {"signed", "recovery_required"},
            "signed": {"broadcast_pending", "recovery_required"},
            "broadcast_pending": {
                "broadcast_unknown",
                "submitted",
                "recovery_required",
            },
            "broadcast_unknown": {
                "submitted",
                "confirmed",
                "failed",
                "recovery_required",
            },
            "submitted": {"confirmed", "finalized", "failed", "recovery_required"},
            "confirmed": {"finalized", "recovery_required"},
            "recovery_required": {
                "broadcast_unknown",
                "submitted",
                "confirmed",
                "finalized",
                "failed",
            },
        }
        from_state = intent.status
        if to_state not in allowed.get(from_state, set()):
            raise FinancialLedgerConflict(
                f"Invalid Solana withdrawal transition: {from_state} -> {to_state}"
            )
        if not actor.strip() or not event_key.strip():
            raise FinancialLedgerConflict(
                "Solana withdrawal audit identity is required"
            )
        evidence = json.dumps(
            {
                "intent_id": str(intent.id),
                "from_state": from_state,
                "to_state": to_state,
                "event_key": event_key,
                "details": details,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        intent.status = to_state
        self.session.add(
            SolanaWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state=from_state,
                to_state=to_state,
                actor=actor,
                event_key=event_key,
                evidence_hash=hashlib.sha256(evidence.encode()).hexdigest(),
                details=details,
            )
        )

    async def wallet_account_balances(
        self,
        wallet_id: int,
    ) -> list[tuple[str, str, Decimal]]:
        return (await self.wallet_account_balances_for_wallets({wallet_id})).get(
            wallet_id, []
        )

    async def wallet_account_balances_for_wallets(
        self,
        wallet_ids: set[int],
    ) -> dict[int, list[tuple[str, str, Decimal]]]:
        if not wallet_ids:
            return {}

        balance = func.coalesce(
            func.sum(
                case(
                    (FinancialPosting.side == "credit", FinancialPosting.amount),
                    else_=-FinancialPosting.amount,
                )
            ),
            _ZERO,
        )
        rows = await self.session.execute(
            select(
                FinancialAccount.wallet_id,
                SupportedNetwork.key,
                SupportedToken.symbol,
                balance,
            )
            .join(FinancialAccount, FinancialAccount.network_id == SupportedNetwork.id)
            .join(
                SupportedToken,
                (SupportedToken.id == FinancialAccount.asset_token_id)
                & (SupportedToken.network_id == FinancialAccount.network_id),
            )
            .join(
                FinancialPosting,
                FinancialPosting.account_id == FinancialAccount.id,
            )
            .join(
                FinancialJournal,
                FinancialJournal.id == FinancialPosting.journal_id,
            )
            .where(
                FinancialAccount.wallet_id.in_(wallet_ids),
                FinancialAccount.account_type == "customer_wallet",
                FinancialJournal.status == "posted",
            )
            .group_by(
                FinancialAccount.wallet_id,
                SupportedNetwork.key,
                SupportedToken.symbol,
            )
            .order_by(
                FinancialAccount.wallet_id,
                SupportedNetwork.key,
                SupportedToken.symbol,
            )
        )
        balances: dict[int, list[tuple[str, str, Decimal]]] = {}
        for wallet_id, network_key, symbol, amount in rows:
            if wallet_id is not None:
                balances.setdefault(wallet_id, []).append(
                    (network_key, symbol, Decimal(str(amount)))
                )
        return balances

    async def execute_internal_transfer(
        self,
        *,
        quote_id: UUID,
        user_id: int,
        idempotency_key: str,
        expected_is_testnet: bool,
    ) -> InternalTransferResult:
        financial_execution.assert_financial_execution_allowed(
            "internal USDT transfer"
        )
        key = self._validated_key(idempotency_key)
        result: InternalTransferResult | None = None
        async with self.session.begin_nested():
            await self._require_read_committed()
            quote = await self.session.scalar(
                select(TransferQuote)
                .where(
                    TransferQuote.id == quote_id,
                    TransferQuote.user_id == user_id,
                )
                .with_for_update()
            )
            if quote is None:
                raise LookupError("Transfer quote was not found")
            if (
                quote.operation_type != "ledger_transfer"
                or quote.recipient_user_id is None
                or quote.recipient_user_id == user_id
                or quote.idempotency_key is None
                or quote.idempotency_key != key
            ):
                raise FinancialLedgerConflict(
                    "Transfer confirmation does not match its saved quote"
                )

            network = await self.session.get(SupportedNetwork, quote.network_id)
            token = await self.session.get(SupportedToken, quote.asset_token_id)
            fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
            network_fee_token = (
                await self.session.get(SupportedToken, quote.network_fee_token_id)
                if quote.network_fee_token_id is not None
                else None
            )
            if network is None or token is None or fee_token is None:
                raise FinancialLedgerConflict(
                    "Transfer quote references a missing network or asset"
                )
            try:
                TransferQuoteService.validate_quote_snapshot(
                    quote,
                    network=network,
                    token=token,
                    fee_token=fee_token,
                    network_fee_token=network_fee_token,
                )
            except TransferQuoteIntegrityError as exc:
                raise FinancialLedgerConflict(
                    "Transfer quote failed its integrity check"
                ) from exc

            if (
                quote.status not in {"quoted", "confirmed", "expired"}
                or network.is_testnet != expected_is_testnet
                or not network.is_active
                or not token.is_active
                or token.symbol.upper() != _USDT
                or token.decimals != _USDT_DECIMALS
                or token.id != fee_token.id
                or quote.network_fee_token_id is not None
                or Decimal(str(quote.estimated_network_fee)) != _ZERO
                or Decimal(str(quote.estimated_network_fee_usd)) != _ZERO
                or Decimal(str(quote.platform_fee_amount)) != PLATFORM_FEE_USDT
                or Decimal(str(quote.amount_usd)) < MINIMUM_TRANSFER_USD
                or Decimal(str(quote.recipient_amount)) != Decimal(str(quote.amount))
            ):
                raise FinancialLedgerConflict(
                    "Transfer quote does not satisfy the active USDT internal-transfer policy"
                )

            operation_key = self._operation_key(
                "internal-transfer",
                quote.id,
                key,
            )
            operation = await self.session.scalar(
                select(FinancialOperation)
                .where(FinancialOperation.quote_id == quote.id)
                .with_for_update()
            )
            db_now = await self.session.scalar(select(func.statement_timestamp()))
            if db_now is None:
                raise FinancialLedgerConflict("Database time is unavailable")

            if operation is not None:
                if (
                    operation.operation_type != "ledger_transfer"
                    or operation.idempotency_key != operation_key
                    or operation.recipient_user_id != quote.recipient_user_id
                    or operation.recipient_wallet_id is None
                ):
                    raise FinancialLedgerConflict(
                        "Saved transfer operation conflicts with its quote"
                    )
                if operation.status == "succeeded":
                    result = await self._existing_internal_transfer_result(
                        operation=operation,
                        quote=quote,
                        network=network,
                        token=token,
                        key=key,
                    )
                elif operation.status == "failed":
                    result = InternalTransferResult(
                        operation_id=operation.id,
                        quote_id=quote.id,
                        status="failed",
                        recipient_user_id=quote.recipient_user_id,
                        amount=Decimal(str(quote.amount)),
                        fee_amount=Decimal(str(quote.platform_fee_amount)),
                        network_key=network.key,
                        asset_symbol=token.symbol.upper(),
                        failure_code="insufficient_balance",
                    )
                else:
                    raise FinancialLedgerConflict(
                        "Transfer operation is unexpectedly left processing; "
                        "manual review is required"
                    )
            elif quote.status == "expired" or (
                quote.status == "quoted" and quote.expires_at <= db_now
            ):
                if quote.status == "quoted":
                    quote.status = "expired"
                    await self.session.flush()
                result = InternalTransferResult(
                    operation_id=None,
                    quote_id=quote.id,
                    status="expired",
                    recipient_user_id=quote.recipient_user_id,
                    amount=Decimal(str(quote.amount)),
                    fee_amount=Decimal(str(quote.platform_fee_amount)),
                    network_key=network.key,
                    asset_symbol=token.symbol.upper(),
                )
            elif quote.status == "confirmed":
                raise FinancialLedgerConflict(
                    "Confirmed transfer quote has no durable operation"
                )
            else:
                await self._lock_token(quote.network_id, quote.asset_token_id)
                user_ids = sorted({user_id, quote.recipient_user_id})
                locked_users = list(
                    await self.session.scalars(
                        select(User)
                        .where(User.id.in_(user_ids))
                        .order_by(User.id)
                        .with_for_update()
                    )
                )
                users_by_id = {user.id: user for user in locked_users}
                sender = users_by_id.get(user_id)
                recipient = users_by_id.get(quote.recipient_user_id)
                if (
                    sender is None
                    or sender.status != UserStatus.ACTIVE
                    or recipient is None
                    or recipient.status != UserStatus.ACTIVE
                ):
                    raise FinancialLedgerConflict(
                        "Sender or recipient is not eligible for internal transfers"
                    )

                recipient_wallet_id = quote.recipient_wallet_id
                if recipient_wallet_id is None:
                    raise FinancialLedgerConflict(
                        "Internal quote has no bound recipient wallet"
                    )
                wallet_ids = sorted({quote.wallet_id, recipient_wallet_id})
                locked_wallets = list(
                    await self.session.scalars(
                        select(Wallet)
                        .where(Wallet.id.in_(wallet_ids))
                        .order_by(Wallet.id)
                        .with_for_update()
                    )
                )
                wallets_by_id = {wallet.id: wallet for wallet in locked_wallets}
                sender_wallet = wallets_by_id.get(quote.wallet_id)
                recipient_wallet = wallets_by_id.get(recipient_wallet_id)
                if (
                    sender_wallet is None
                    or sender_wallet.user_id != sender.id
                    or not sender_wallet.is_active
                    or sender_wallet.status != "active"
                    or sender_wallet.mode.value != "custodial"
                    or recipient_wallet is None
                    or recipient_wallet.user_id != recipient.id
                    or not recipient_wallet.is_active
                    or recipient_wallet.status != "active"
                    or (
                        recipient_wallet.network_id is not None
                        and (
                            recipient_wallet.network_id != quote.network_id
                            or recipient_wallet.asset_token_id != quote.asset_token_id
                        )
                    )
                ):
                    raise FinancialLedgerConflict(
                        "Sender or recipient wallet ownership is invalid"
                    )

                accounts: dict[int, FinancialAccount] = {}
                for wallet_id in wallet_ids:
                    accounts[wallet_id] = await self._get_or_create_account(
                        account_type="customer_wallet",
                        wallet_id=wallet_id,
                        network_id=quote.network_id,
                        asset_token_id=quote.asset_token_id,
                        token_locked=True,
                    )
                account_ids = sorted(
                    (account.id for account in accounts.values()),
                    key=str,
                )
                await self.session.scalars(
                    select(FinancialAccount)
                    .where(FinancialAccount.id.in_(account_ids))
                    .order_by(FinancialAccount.id)
                    .with_for_update()
                )
                sender_account = accounts[sender_wallet.id]
                recipient_account = accounts[recipient_wallet.id]
                if not sender_account.is_active or not recipient_account.is_active:
                    raise FinancialLedgerConflict(
                        "Sender or recipient accounting account is inactive"
                    )

                amount_base_units = self._transfer_base_units(
                    Decimal(str(quote.amount)),
                    token.decimals,
                )
                fee_base_units = self._transfer_base_units(
                    Decimal(str(quote.platform_fee_amount)),
                    token.decimals,
                )
                amount = Decimal(amount_base_units).scaleb(-token.decimals)
                fee_amount = Decimal(fee_base_units).scaleb(-token.decimals)
                balance = await self._account_balance(sender_account.id)
                if balance < amount + fee_amount:
                    result = InternalTransferResult(
                        operation_id=None,
                        quote_id=quote.id,
                        status="failed",
                        recipient_user_id=recipient.id,
                        amount=amount,
                        fee_amount=fee_amount,
                        network_key=network.key,
                        asset_symbol=token.symbol.upper(),
                        failure_code="insufficient_balance",
                    )
                else:
                    quote.status = "confirmed"
                    quote.confirmed_at = db_now
                    await self.session.flush([quote])
                    operation = FinancialOperation(
                        quote_id=quote.id,
                        operation_type="ledger_transfer",
                        recipient_user_id=recipient.id,
                        recipient_wallet_id=recipient_wallet.id,
                        idempotency_key=operation_key,
                        status="reserved",
                    )
                    self.session.add(operation)
                    await self.session.flush()
                    await self.reserve_fee(
                        operation.id,
                        idempotency_key=self._operation_key(
                            "internal-transfer-reserve",
                            quote.id,
                            key,
                        ),
                    )
                    await self._post_journal(
                        operation_id=operation.id,
                        journal_type="internal_transfer",
                        idempotency_key=self._operation_key(
                            "internal-transfer-principal",
                            quote.id,
                            key,
                        ),
                        postings=(
                            (sender_account.id, "debit", amount),
                            (recipient_account.id, "credit", amount),
                        ),
                    )
                    operation.status = "succeeded"
                    await self.session.flush()
                    await self.accrue_fee(
                        operation.id,
                        idempotency_key=self._operation_key(
                            "internal-transfer-accrue",
                            quote.id,
                            key,
                        ),
                    )
                    result = InternalTransferResult(
                        operation_id=operation.id,
                        quote_id=quote.id,
                        status="completed",
                        recipient_user_id=recipient.id,
                        amount=amount,
                        fee_amount=fee_amount,
                        network_key=network.key,
                        asset_symbol=token.symbol.upper(),
                    )

        if result is None:
            raise FinancialLedgerConflict("Internal transfer produced no durable result")
        await self.session.commit()
        return result

    async def reserve_reviewed_withdrawal(
        self,
        *,
        quote_id: UUID,
        user_id: int,
        idempotency_key: str,
        expected_is_testnet: bool,
        execution_settings: Settings | None = None,
        commit: bool = True,
    ) -> tuple[FinancialOperation, TransferQuote]:
        if type(expected_is_testnet) is not bool:
            raise FinancialLedgerConflict("Withdrawal network mode is invalid")
        if execution_settings is None:
            financial_execution.assert_financial_execution_allowed(
                "reviewed withdrawal reservation"
            )
        elif expected_is_testnet is False:
            if execution_settings.is_testnet:
                raise FinancialLedgerConflict(
                    "EVM Mainnet withdrawals require explicit Mainnet mode"
                )
            financial_execution.assert_financial_execution_allowed(
                "EVM Mainnet withdrawal reservation"
            )
        key = self._operation_key("reviewed-withdrawal", quote_id, idempotency_key)
        await self._require_read_committed()
        expired = False
        result: tuple[FinancialOperation, TransferQuote] | None = None
        async with self.session.begin_nested():
            quote = await self.session.scalar(
                select(TransferQuote)
                .where(
                    TransferQuote.id == quote_id,
                    TransferQuote.user_id == user_id,
                )
                .with_for_update()
            )
            if quote is None:
                raise LookupError("Transfer quote not found")
            network = await self.session.get(SupportedNetwork, quote.network_id)
            solana_mainnet = (
                network is not None
                and is_solana_mainnet_network(network)
                and expected_is_testnet is False
            )
            solana_intent: SolanaWithdrawalIntent | None = None
            if expected_is_testnet is False:
                if (
                    network is None
                    or not (
                        is_evm_mainnet_network(network)
                        or solana_mainnet
                    )
                ):
                    raise FinancialLedgerConflict(
                        "Mainnet reviewed withdrawal network identity is unsupported"
                    )
                if is_evm_mainnet_network(network):
                    financial_execution.assert_financial_execution_allowed(
                        "EVM Mainnet withdrawal reservation"
                    )
            else:
                financial_execution.assert_testnet_execution_allowed(
                    execution_settings,
                    network_key=network.key if network is not None else "",
                    network_is_testnet=network.is_testnet if network is not None else False,
                    chain_id=network.chain_id if network is not None else None,
                )
            asset = await self.session.get(SupportedToken, quote.asset_token_id)
            fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
            network_fee_token = (
                await self.session.get(
                    SupportedToken,
                    quote.network_fee_token_id,
                )
                if quote.network_fee_token_id is not None
                else None
            )
            if network is None or asset is None or fee_token is None:
                raise FinancialLedgerConflict(
                    "Reviewed withdrawal quote references missing assets"
                )
            try:
                TransferQuoteService.validate_quote_snapshot(
                    quote,
                    network=network,
                    token=asset,
                    fee_token=fee_token,
                    network_fee_token=network_fee_token,
                )
            except TransferQuoteIntegrityError as exc:
                raise FinancialLedgerConflict(
                    "Reviewed withdrawal quote failed integrity validation"
                ) from exc
            if (
                quote.operation_type != "withdrawal"
                or fee_token.symbol.upper() != _USDT
                or (
                    network.network_family not in {"evm", "solana"}
                    and not (
                        network.key == "tron_shasta"
                        and network.network_family == "tron"
                    )
                )
                or not network.is_active
                or network.is_testnet != expected_is_testnet
                or (
                    expected_is_testnet is False
                    and not (
                        is_evm_mainnet_network(network)
                        or solana_mainnet
                    )
                )
            ):
                raise FinancialLedgerConflict(
                    "Quote does not target a supported withdrawal network"
                )
            if expected_is_testnet is False:
                if solana_mainnet:
                    solana_intent = await self.session.scalar(
                        select(SolanaWithdrawalIntent)
                        .where(SolanaWithdrawalIntent.quote_id == quote.id)
                        .with_for_update()
                    )
                    route = asset_route_for(
                        SOLANA_MAINNET_NETWORK_KEY,
                        asset.symbol,
                        execution_settings,
                    )
                    if (
                        solana_intent is None
                        or solana_intent.status
                        not in {
                            "quoted",
                            "pending_review",
                            "approved",
                            "recovery_required",
                        }
                        or (
                            solana_intent.status == "quoted"
                            and solana_intent.operation_id is not None
                        )
                        or (
                            solana_intent.status != "quoted"
                            and solana_intent.operation_id is None
                        )
                        or solana_intent.user_id != quote.user_id
                        or solana_intent.wallet_id != quote.wallet_id
                        or solana_intent.network_id != network.id
                        or solana_intent.asset_token_id != asset.id
                        or solana_intent.destination_address
                        != quote.recipient_address
                        or solana_intent.quote_expires_at != quote.expires_at
                        or not asset.is_active
                        or asset.kind not in {AssetKind.NATIVE, AssetKind.SPL}
                        or not asset_route_identity_matches(
                            route,
                            kind=asset.kind,
                            contract_address=asset.contract_address,
                            decimals=asset.decimals,
                        )
                        or network_fee_token is None
                        or network_fee_token.symbol.upper() != "SOL"
                        or network_fee_token.kind != AssetKind.NATIVE
                        or network_fee_token.decimals != 9
                        or not network_fee_token.is_active
                        or quote.maximum_network_fee is None
                    ):
                        raise FinancialLedgerConflict(
                            "Solana Mainnet withdrawal quote identity is invalid"
                        )
                    fee_metadata = quote.price_provenance.get(
                        "solana_fee_estimate"
                    )
                    if not isinstance(fee_metadata, dict):
                        raise FinancialLedgerConflict(
                            "Solana Mainnet fee quote metadata is incomplete"
                        )
                    try:
                        fee_lamports = self._transfer_base_units(
                            Decimal(str(quote.maximum_network_fee)),
                            9,
                        )
                    except (ValueError, InvalidOperation) as exc:
                        raise FinancialLedgerConflict(
                            "Solana Mainnet fee quote is invalid"
                        ) from exc
                    if (
                        fee_lamports
                        != solana_intent.base_fee_lamports
                        + solana_intent.priority_fee_lamports
                        or fee_lamports
                        + solana_intent.rent_reserve_lamports
                        != solana_intent.required_sol_reserve_lamports
                        or fee_metadata.get("base_fee_lamports")
                        != solana_intent.base_fee_lamports
                        or fee_metadata.get("priority_fee_lamports")
                        != solana_intent.priority_fee_lamports
                        or fee_metadata.get("rent_reserve_lamports")
                        != solana_intent.rent_reserve_lamports
                        or fee_metadata.get("compute_unit_limit")
                        != solana_intent.compute_unit_limit
                        or fee_metadata.get(
                            "priority_fee_micro_lamports_per_compute_unit"
                        )
                        != solana_intent.compute_unit_price_micro_lamports
                        or Decimal(str(quote.amount)).scaleb(asset.decimals)
                        != Decimal(str(solana_intent.amount_base_units))
                    ):
                        raise FinancialLedgerConflict(
                            "Solana Mainnet fee quote differs from its durable intent"
                        )
                else:
                    network_identity = evm_mainnet_identity(network.key)
                    if network_identity is None:
                        raise FinancialLedgerConflict("Unsupported EVM Mainnet network")
                asset_route = asset_route_for(
                    SOLANA_MAINNET_NETWORK_KEY
                    if solana_mainnet
                    else network_identity[0],
                    asset.symbol,
                    execution_settings,
                )
                fee_route = asset_route_for(
                    SOLANA_MAINNET_NETWORK_KEY
                    if solana_mainnet
                    else network_identity[0],
                    fee_token.symbol,
                    execution_settings,
                )
                network_fee_route = (
                    asset_route_for(
                        SOLANA_MAINNET_NETWORK_KEY
                        if solana_mainnet
                        else network_identity[0],
                        network_fee_token.symbol,
                        execution_settings,
                    )
                    if network_fee_token is not None
                    else None
                )
                maximum_network_fee = (
                    Decimal(str(quote.maximum_network_fee))
                    if quote.maximum_network_fee is not None
                    else _ZERO
                )
                if (
                    not (
                        asset_route_identity_matches
                        if solana_mainnet
                        else asset_route_matches
                    )(
                        asset_route,
                        kind=asset.kind,
                        contract_address=asset.contract_address,
                        decimals=asset.decimals,
                    )
                    or not (
                        asset_route_identity_matches
                        if solana_mainnet
                        else asset_route_matches
                    )(
                        fee_route,
                        kind=fee_token.kind,
                        contract_address=fee_token.contract_address,
                        decimals=fee_token.decimals,
                    )
                    or not (
                        asset_route_identity_matches
                        if solana_mainnet
                        else asset_route_matches
                    )(
                        network_fee_route,
                        kind=(
                            network_fee_token.kind
                            if network_fee_token is not None
                            else None
                        ),
                        contract_address=(
                            network_fee_token.contract_address
                            if network_fee_token is not None
                            else None
                        ),
                        decimals=(
                            network_fee_token.decimals
                            if network_fee_token is not None
                            else -1
                        ),
                    )
                    or network_fee_token is None
                    or network_fee_token.symbol.upper()
                    != network.native_symbol.upper()
                    or network_fee_token.kind != AssetKind.NATIVE
                    or network_fee_token.decimals
                    != (9 if solana_mainnet else 18)
                    or not maximum_network_fee.is_finite()
                    or maximum_network_fee <= 0
                ):
                    raise FinancialLedgerConflict(
                        "Mainnet quote assets or fee policy are incomplete"
                    )

            operation = await self.session.scalar(
                select(FinancialOperation)
                .where(FinancialOperation.quote_id == quote.id)
                .with_for_update()
            )
            db_now = await self.session.scalar(select(func.statement_timestamp()))
            if db_now is None:
                raise FinancialLedgerConflict("Database time is unavailable")
            if operation is not None:
                if (
                    operation.operation_type != "withdrawal"
                    or operation.idempotency_key != key
                    or operation.status not in {"reserved", "uncertain", "succeeded", "failed"}
                ):
                    raise FinancialLedgerConflict(
                        "Existing withdrawal operation conflicts with its quote"
                    )
                if quote.status != "confirmed":
                    raise FinancialLedgerConflict(
                        "Existing withdrawal operation has an unconfirmed quote"
                    )
                if solana_mainnet and (
                    solana_intent is None
                    or solana_intent.operation_id != operation.id
                    or solana_intent.status
                    not in {
                        "pending_review",
                        "approved",
                        "recovery_required",
                    }
                ):
                    raise FinancialLedgerConflict(
                        "Existing Solana withdrawal intent differs from its operation"
                    )
                result = (operation, quote)
            elif quote.status == "quoted" and quote.expires_at <= db_now:
                quote.status = "expired"
                if solana_intent is not None:
                    self._transition_solana_withdrawal(
                        solana_intent,
                        to_state="expired",
                        actor="quote-expiry",
                        event_key="quote-expired",
                        details={"expired_at": db_now.isoformat()},
                    )
                expired = True
            elif quote.status != "quoted":
                raise FinancialLedgerConflict(
                    "Withdrawal quote is not available for confirmation"
                )
            else:
                user = await self.session.scalar(
                    select(User)
                    .where(User.id == user_id)
                    .with_for_update()
                )
                wallet = await self.session.scalar(
                    select(Wallet)
                    .where(
                        Wallet.id == quote.wallet_id,
                        Wallet.user_id == user_id,
                    )
                    .with_for_update()
                )
                if (
                    user is None
                    or user.status != UserStatus.ACTIVE
                    or wallet is None
                    or not wallet.is_active
                    or wallet.status != "active"
                    or wallet.mode.value != "custodial"
                ):
                    raise FinancialLedgerConflict(
                        "User or custodial wallet is not eligible for withdrawal"
                    )

                fee_amount = Decimal(str(quote.platform_fee_amount))
                principal_amount = Decimal(
                    self._transfer_base_units(
                        Decimal(str(quote.amount)),
                        asset.decimals,
                    )
                ).scaleb(-asset.decimals)
                network_fee_amount = _ZERO
                network_fee_account = None
                network_fee_reserved_account = None
                if is_evm_mainnet_network(network) or solana_mainnet:
                    if (
                        network_fee_token is None
                        or quote.maximum_network_fee is None
                    ):
                        raise FinancialLedgerConflict(
                            "Mainnet withdrawal has no network-fee asset or ceiling"
                        )
                    network_fee_amount = Decimal(
                        self._transfer_base_units(
                            Decimal(str(quote.maximum_network_fee)),
                            network_fee_token.decimals,
                        )
                    ).scaleb(-network_fee_token.decimals)
                    if solana_mainnet:
                        if solana_intent is None:
                            raise FinancialLedgerConflict(
                                "Solana withdrawal has no durable fee quote"
                            )
                        rent_amount = Decimal(
                            solana_intent.rent_reserve_lamports
                        ).scaleb(-9)
                        network_fee_amount += rent_amount
                        if (
                            network_fee_amount.scaleb(9)
                            != Decimal(
                                solana_intent.required_sol_reserve_lamports
                            )
                        ):
                            raise FinancialLedgerConflict(
                                "Solana SOL fee and rent reserve do not match the quote"
                            )
                    network_fee_account = await self._get_or_create_account(
                        account_type="customer_wallet",
                        wallet_id=wallet.id,
                        network_id=quote.network_id,
                        asset_token_id=network_fee_token.id,
                        token_locked=True,
                    )
                    network_fee_reserved_account = await self._get_or_create_account(
                        account_type="customer_reserved",
                        wallet_id=wallet.id,
                        network_id=quote.network_id,
                        asset_token_id=network_fee_token.id,
                        token_locked=True,
                    )
                principal_account = await self._get_or_create_account(
                    account_type="customer_wallet",
                    wallet_id=wallet.id,
                    network_id=quote.network_id,
                    asset_token_id=asset.id,
                    token_locked=True,
                )
                principal_reserved_account = await self._get_or_create_account(
                    account_type="customer_reserved",
                    wallet_id=wallet.id,
                    network_id=quote.network_id,
                    asset_token_id=asset.id,
                    token_locked=True,
                )
                fee_account = None
                fee_reserved_account = None
                if fee_amount > 0:
                    fee_account = await self._get_or_create_account(
                        account_type="customer_wallet",
                        wallet_id=wallet.id,
                        network_id=quote.network_id,
                        asset_token_id=quote.fee_token_id,
                        token_locked=True,
                    )
                    fee_reserved_account = await self._get_or_create_account(
                        account_type="customer_reserved",
                        wallet_id=wallet.id,
                        network_id=quote.network_id,
                        asset_token_id=quote.fee_token_id,
                        token_locked=True,
                    )
                account_rows = {
                    account.id: account
                    for account in (
                        principal_account,
                        principal_reserved_account,
                        fee_account,
                        fee_reserved_account,
                        network_fee_account,
                        network_fee_reserved_account,
                    )
                    if account is not None
                }
                locked_accounts = list(
                    await self.session.scalars(
                        select(FinancialAccount)
                        .where(FinancialAccount.id.in_(sorted(account_rows, key=str)))
                        .order_by(FinancialAccount.id)
                        .with_for_update()
                    )
                )
                accounts_by_id = {account.id: account for account in locked_accounts}
                principal_account = accounts_by_id[principal_account.id]
                principal_reserved_account = accounts_by_id[
                    principal_reserved_account.id
                ]
                if (
                    not principal_account.is_active
                    or not principal_reserved_account.is_active
                ):
                    raise FinancialLedgerConflict(
                        "Withdrawal principal ledger account is inactive"
                    )
                principal_available = await self._account_balance(
                    principal_account.id
                )
                required_principal = principal_amount
                if fee_amount > 0 and quote.fee_token_id == asset.id:
                    required_principal += fee_amount
                if network_fee_token is not None and network_fee_token.id == asset.id:
                    required_principal += network_fee_amount
                if principal_available < required_principal:
                    raise FinancialLedgerConflict(
                        "Insufficient posted balance for withdrawal principal and fee"
                    )
                if (
                    network_fee_amount > 0
                    and network_fee_account is not None
                    and network_fee_reserved_account is not None
                ):
                    network_fee_account = accounts_by_id[network_fee_account.id]
                    network_fee_reserved_account = accounts_by_id[
                        network_fee_reserved_account.id
                    ]
                    if (
                        not network_fee_account.is_active
                        or not network_fee_reserved_account.is_active
                    ):
                        raise FinancialLedgerConflict(
                            f"{network.native_symbol} Mainnet network-fee account is inactive"
                        )
                    if (
                        network_fee_token.id != asset.id
                        and await self._account_balance(network_fee_account.id)
                        < network_fee_amount
                    ):
                        raise FinancialLedgerConflict(
                            f"Insufficient posted {network.native_symbol} balance "
                            "to reserve the network fee"
                        )
                if fee_account is not None and fee_reserved_account is not None:
                    fee_account = accounts_by_id[fee_account.id]
                    fee_reserved_account = accounts_by_id[fee_reserved_account.id]
                    if not fee_account.is_active or not fee_reserved_account.is_active:
                        raise FinancialLedgerConflict(
                            "USDT fee ledger account is inactive"
                        )
                    if await self._account_balance(fee_account.id) < fee_amount:
                        raise FinancialLedgerConflict(
                            "Insufficient posted USDT balance to reserve the service fee"
                        )

                quote.status = "confirmed"
                quote.confirmed_at = db_now
                await self.session.flush([quote])
                operation = FinancialOperation(
                    quote_id=quote.id,
                    operation_type="withdrawal",
                    idempotency_key=key,
                    status="reserved",
                    review_status="pending_review",
                )
                self.session.add(operation)
                await self.session.flush()
                if solana_mainnet:
                    if solana_intent is None:
                        raise FinancialLedgerConflict(
                            "Solana withdrawal intent disappeared before reservation"
                        )
                    solana_intent.operation_id = operation.id
                    self._transition_solana_withdrawal(
                        solana_intent,
                        to_state="reserved",
                        actor="financial-ledger",
                        event_key="ledger-reserved",
                        details={
                            "principal_base_units": str(
                                solana_intent.amount_base_units
                            ),
                            "required_sol_reserve_lamports": (
                                solana_intent.required_sol_reserve_lamports
                            ),
                        },
                    )
                    await self.session.flush([solana_intent])
                    self._transition_solana_withdrawal(
                        solana_intent,
                        to_state="pending_review",
                        actor="financial-ledger",
                        event_key="review-requested",
                        details={"operation_id": str(operation.id)},
                    )
                reservation_postings = [
                    (principal_account.id, "debit", principal_amount),
                    (
                        principal_reserved_account.id,
                        "credit",
                        principal_amount,
                    ),
                ]
                if (
                    network_fee_amount > 0
                    and network_fee_account is not None
                    and network_fee_reserved_account is not None
                ):
                    reservation_postings.extend(
                        (
                            (network_fee_account.id, "debit", network_fee_amount),
                            (
                                network_fee_reserved_account.id,
                                "credit",
                                network_fee_amount,
                            ),
                        )
                    )
                await self._post_journal(
                    operation_id=operation.id,
                    journal_type="withdrawal_reservation",
                    idempotency_key=self._operation_key(
                        "reviewed-withdrawal-principal-reserve",
                        quote.id,
                        idempotency_key,
                    ),
                    postings=tuple(reservation_postings),
                )
                if fee_amount > 0:
                    await self.reserve_fee(
                        operation.id,
                        idempotency_key=self._operation_key(
                            "reviewed-withdrawal-reserve",
                            quote.id,
                            idempotency_key,
                        ),
                        allow_reviewed_withdrawal_fee=True,
                    )
                result = (operation, quote)

        if commit:
            await self.session.commit()
        if expired:
            raise FinancialLedgerConflict(
                "Withdrawal quote expired; create a new quote"
            )
        if result is None:
            raise FinancialLedgerConflict(
                "Reviewed withdrawal reservation produced no durable result"
            )
        return result

    async def mark_reviewed_withdrawal_uncertain(
        self,
        quote_id: UUID,
        *,
        commit: bool = True,
    ) -> None:
        async with self.session.begin_nested():
            operation = await self.session.scalar(
                select(FinancialOperation)
                .where(
                    FinancialOperation.quote_id == quote_id,
                    FinancialOperation.operation_type == "withdrawal",
                )
                .with_for_update()
            )
            if operation is None:
                raise FinancialLedgerConflict(
                    "Reviewed withdrawal operation was not found"
                )
            if operation.status == "reserved":
                operation.status = "uncertain"
                await self.session.flush()
            elif operation.status != "uncertain":
                raise FinancialLedgerConflict(
                    "Only an unresolved withdrawal can become uncertain"
                )
        if commit:
            await self.session.commit()

    async def recover_solana_withdrawals(self, *, limit: int = 100) -> dict[str, int]:
        if not 1 <= limit <= 500:
            raise ValueError("Recovery batch limit must be between 1 and 500")
        db_now = await self.session.scalar(select(func.statement_timestamp()))
        if db_now is None:
            raise FinancialLedgerConflict("Database time is unavailable")
        rows = await self.session.scalars(
            select(SolanaWithdrawalIntent)
            .where(
                SolanaWithdrawalIntent.status.in_(
                    (
                        "quoted",
                        "reserved",
                        "pending_review",
                        "approved",
                        "signing_pending",
                        "signed",
                        "broadcast_pending",
                        "broadcast_unknown",
                        "submitted",
                        "confirmed",
                        "recovery_required",
                    )
                )
            )
            .order_by(SolanaWithdrawalIntent.updated_at, SolanaWithdrawalIntent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        counts = {"checked": 0, "expired": 0, "recovery_required": 0}
        for intent in rows:
            async with self.session.begin_nested():
                quote = await self.session.scalar(
                    select(TransferQuote)
                    .where(TransferQuote.id == intent.quote_id)
                    .with_for_update()
                )
                operation = (
                    await self.session.scalar(
                        select(FinancialOperation)
                        .where(FinancialOperation.id == intent.operation_id)
                        .with_for_update()
                    )
                    if intent.operation_id is not None
                    else None
                )
                if quote is None:
                    self._mark_solana_recovery_required(
                        intent,
                        "Referenced quote is missing",
                    )
                    counts["recovery_required"] += 1
                    continue
                if intent.status == "quoted":
                    if quote.status == "quoted" and quote.expires_at <= db_now:
                        quote.status = "expired"
                        self._transition_solana_withdrawal(
                            intent,
                            to_state="expired",
                            actor="system:recovery",
                            event_key="recovery-quote-expired",
                            details={"expired_at": db_now.isoformat()},
                        )
                        counts["expired"] += 1
                    elif quote.status != "quoted":
                        self._mark_solana_recovery_required(
                            intent,
                            "Quoted intent and transfer quote states disagree",
                        )
                        counts["recovery_required"] += 1
                    else:
                        counts["checked"] += 1
                    intent.recovery_last_checked_at = db_now
                    continue

                if intent.status == "reserved":
                    self._transition_solana_withdrawal(
                        intent,
                        to_state="pending_review",
                        actor="system:recovery",
                        event_key="recovery-review-state",
                        details={"recovered_at": db_now.isoformat()},
                    )
                    await self.session.flush([intent])

                if intent.status == "pending_review":
                    if (
                        operation is None
                        or operation.status != "reserved"
                        or operation.review_status != "pending_review"
                        or quote.status != "confirmed"
                    ):
                        self._mark_solana_recovery_required(
                            intent,
                            "Pending-review operation or quote state is inconsistent",
                        )
                        counts["recovery_required"] += 1
                    else:
                        try:
                            await self.assert_reviewed_withdrawal_reservation(
                                operation_id=operation.id,
                                quote_id=quote.id,
                                allow_pending_review=True,
                            )
                        except FinancialLedgerConflict as exc:
                            self._mark_solana_recovery_required(
                                intent,
                                f"Pending-review reservation is inconsistent: {exc}",
                            )
                            counts["recovery_required"] += 1
                        else:
                            if intent.quote_expires_at <= db_now:
                                operation.review_status = "rejected"
                                self.session.add(
                                    WithdrawalReviewDecision(
                                        operation_id=operation.id,
                                        action="rejected",
                                        actor="system:quote-expiry",
                                        idempotency_key=f"solana-expired:{quote.id}",
                                        reason=(
                                            "Solana quote expired before "
                                            "administrator review"
                                        ),
                                    )
                                )
                                quote.status = "expired"
                                self._transition_solana_withdrawal(
                                    intent,
                                    to_state="expired",
                                    actor="system:quote-expiry",
                                    event_key="review-quote-expired",
                                    details={"expired_at": db_now.isoformat()},
                                )
                                await self.settle_reviewed_withdrawal(
                                    quote_id=quote.id,
                                    succeeded=False,
                                )
                                counts["expired"] += 1
                            else:
                                counts["checked"] += 1
                elif intent.status == "approved":
                    if (
                        operation is None
                        or operation.status != "reserved"
                        or operation.review_status != "approved"
                    ):
                        self._mark_solana_recovery_required(
                            intent,
                            "Approved operation state is inconsistent",
                        )
                        counts["recovery_required"] += 1
                    else:
                        try:
                            await self.assert_reviewed_withdrawal_reservation(
                                operation_id=operation.id,
                                quote_id=quote.id,
                            )
                        except FinancialLedgerConflict as exc:
                            self._mark_solana_recovery_required(
                                intent,
                                f"Approved reservation is inconsistent: {exc}",
                            )
                            counts["recovery_required"] += 1
                        else:
                            counts["checked"] += 1
                elif intent.status == "recovery_required":
                    intent.recovery_status = "recovery_required"
                    if (
                        operation is not None
                        and operation.status in {"reserved", "uncertain"}
                        and operation.review_status
                        in {"pending_review", "approved"}
                    ):
                        try:
                            await self.assert_reviewed_withdrawal_reservation(
                                operation_id=operation.id,
                                quote_id=quote.id,
                                allow_pending_review=(
                                    operation.review_status == "pending_review"
                                ),
                            )
                        except FinancialLedgerConflict as exc:
                            intent.recovery_error = (
                                f"Reservation reconciliation failed: {exc}"[:2000]
                            )
                    counts["recovery_required"] += 1
                elif intent.status in {
                    "signing_pending",
                    "signed",
                    "broadcast_pending",
                    "broadcast_unknown",
                    "submitted",
                    "confirmed",
                }:
                    self._mark_solana_recovery_required(
                        intent,
                        "Transaction state requires reconciliation; funds remain reserved",
                    )
                    counts["recovery_required"] += 1
                intent.recovery_last_checked_at = db_now
        await self.session.flush()
        return counts

    def _mark_solana_recovery_required(
        self,
        intent: SolanaWithdrawalIntent,
        reason: str,
    ) -> None:
        if intent.status != "recovery_required":
            self._transition_solana_withdrawal(
                intent,
                to_state="recovery_required",
                actor="system:recovery",
                event_key=f"recovery-required:{intent.status}",
                details={"reason": reason},
            )
        intent.recovery_status = "recovery_required"
        intent.recovery_error = reason[:2000]

    async def assert_reviewed_withdrawal_reservation(
        self,
        *,
        operation_id: UUID,
        quote_id: UUID,
        allow_pending_review: bool = False,
    ) -> None:
        operation, quote, _ = await self._load_operation(operation_id)
        if (
            operation.operation_type != "withdrawal"
            or operation.status not in {"reserved", "uncertain"}
            or operation.review_status
            not in (
                {"pending_review", "approved"}
                if allow_pending_review
                else {"approved"}
            )
            or quote.id != quote_id
            or quote.operation_type != "withdrawal"
            or quote.status != "confirmed"
        ):
            raise FinancialLedgerConflict(
                "Withdrawal does not have an unresolved approved operation"
            )

        token = await self._lock_token(quote.network_id, quote.asset_token_id)
        amount = Decimal(
            self._transfer_base_units(
                Decimal(str(quote.amount)),
                token.decimals,
            )
        ).scaleb(-token.decimals)
        wallet_account = await self._get_account(
            account_type="customer_wallet",
            wallet_id=quote.wallet_id,
            network_id=quote.network_id,
            asset_token_id=token.id,
        )
        reserved_account = await self._get_account(
            account_type="customer_reserved",
            wallet_id=quote.wallet_id,
            network_id=quote.network_id,
            asset_token_id=token.id,
        )
        reservation = await self._get_journal(
            operation.id,
            "withdrawal_reservation",
        )
        if (
            wallet_account is None
            or reserved_account is None
            or not wallet_account.is_active
            or not reserved_account.is_active
            or reservation is None
        ):
            raise FinancialLedgerConflict(
                "Withdrawal principal reservation is missing"
            )
        network = await self.session.get(SupportedNetwork, quote.network_id)
        if network is None:
            raise FinancialLedgerConflict("Withdrawal network is missing")
        expected_reservation = [
            (wallet_account.id, "debit", amount),
            (reserved_account.id, "credit", amount),
        ]
        reserved_principal_required = amount
        if is_evm_mainnet_network(network):
            network_fee_token = (
                await self.session.get(
                    SupportedToken,
                    quote.network_fee_token_id,
                )
                if quote.network_fee_token_id is not None
                else None
            )
            if (
                network_fee_token is None
                or network_fee_token.network_id != network.id
                or network_fee_token.symbol.upper()
                != network.native_symbol.upper()
                or network_fee_token.kind != AssetKind.NATIVE
                or network_fee_token.decimals != 18
                or quote.maximum_network_fee is None
            ):
                raise FinancialLedgerConflict(
                    "EVM Mainnet network-fee reservation identity is missing"
                )
            maximum_network_fee = Decimal(str(quote.maximum_network_fee))
            if not maximum_network_fee.is_finite() or maximum_network_fee <= 0:
                raise FinancialLedgerConflict(
                    "EVM Mainnet network-fee ceiling is invalid"
                )
            network_fee_amount = Decimal(
                self._transfer_base_units(
                    maximum_network_fee,
                    network_fee_token.decimals,
                )
            ).scaleb(-network_fee_token.decimals)
            if network_fee_amount != maximum_network_fee:
                raise FinancialLedgerConflict(
                    "EVM Mainnet network-fee ceiling has invalid precision"
                )
            gas_wallet_account = await self._get_account(
                account_type="customer_wallet",
                wallet_id=quote.wallet_id,
                network_id=network.id,
                asset_token_id=network_fee_token.id,
            )
            gas_reserved_account = await self._get_account(
                account_type="customer_reserved",
                wallet_id=quote.wallet_id,
                network_id=network.id,
                asset_token_id=network_fee_token.id,
            )
            if (
                gas_wallet_account is None
                or gas_reserved_account is None
                or not gas_wallet_account.is_active
                or not gas_reserved_account.is_active
            ):
                raise FinancialLedgerConflict(
                    f"{network.native_symbol} Mainnet network-fee ledger accounts are missing"
                )
            expected_reservation.extend(
                (
                    (gas_wallet_account.id, "debit", network_fee_amount),
                    (gas_reserved_account.id, "credit", network_fee_amount),
                )
            )
            if network_fee_token.id == token.id:
                reserved_principal_required += network_fee_amount
            elif await self._account_balance(gas_reserved_account.id) < network_fee_amount:
                raise FinancialLedgerConflict(
                    f"Reserved {network.native_symbol} Mainnet network fee is no longer available"
                )
        elif is_solana_mainnet_network(network):
            intent = await self.session.scalar(
                select(SolanaWithdrawalIntent)
                .where(
                    SolanaWithdrawalIntent.operation_id == operation.id,
                    SolanaWithdrawalIntent.quote_id == quote.id,
                )
                .with_for_update()
            )
            network_fee_token = (
                await self.session.get(
                    SupportedToken,
                    quote.network_fee_token_id,
                )
                if quote.network_fee_token_id is not None
                else None
            )
            if (
                intent is None
                or intent.status
                not in {
                    "pending_review",
                    "approved",
                    "recovery_required",
                }
                or network_fee_token is None
                or network_fee_token.network_id != network.id
                or network_fee_token.symbol.upper() != "SOL"
                or network_fee_token.kind != AssetKind.NATIVE
                or network_fee_token.decimals != 9
                or quote.maximum_network_fee is None
            ):
                raise FinancialLedgerConflict(
                    "Solana Mainnet reservation identity is missing"
                )
            fee_metadata = quote.price_provenance.get("solana_fee_estimate")
            if not isinstance(fee_metadata, dict):
                raise FinancialLedgerConflict(
                    "Solana Mainnet fee quote metadata is incomplete"
                )
            maximum_fee = Decimal(str(quote.maximum_network_fee))
            fee_lamports = Decimal(
                self._transfer_base_units(maximum_fee, 9)
            )
            if (
                not maximum_fee.is_finite()
                or maximum_fee <= 0
                or fee_lamports
                != Decimal(
                    intent.base_fee_lamports + intent.priority_fee_lamports
                )
                or fee_lamports + Decimal(intent.rent_reserve_lamports)
                != Decimal(intent.required_sol_reserve_lamports)
                or intent.amount_base_units
                != self._transfer_base_units(
                    Decimal(str(quote.amount)),
                    token.decimals,
                )
                or fee_metadata.get("base_fee_lamports")
                != intent.base_fee_lamports
                or fee_metadata.get("priority_fee_lamports")
                != intent.priority_fee_lamports
                or fee_metadata.get("rent_reserve_lamports")
                != intent.rent_reserve_lamports
                or fee_metadata.get("compute_unit_limit")
                != intent.compute_unit_limit
                or fee_metadata.get(
                    "priority_fee_micro_lamports_per_compute_unit"
                )
                != intent.compute_unit_price_micro_lamports
            ):
                raise FinancialLedgerConflict(
                    "Solana Mainnet fee quote differs from its durable intent"
                )
            network_fee_amount = Decimal(
                intent.required_sol_reserve_lamports
            ).scaleb(-9)
            gas_wallet_account = await self._get_account(
                account_type="customer_wallet",
                wallet_id=quote.wallet_id,
                network_id=network.id,
                asset_token_id=network_fee_token.id,
            )
            gas_reserved_account = await self._get_account(
                account_type="customer_reserved",
                wallet_id=quote.wallet_id,
                network_id=network.id,
                asset_token_id=network_fee_token.id,
            )
            if (
                gas_wallet_account is None
                or gas_reserved_account is None
                or not gas_wallet_account.is_active
                or not gas_reserved_account.is_active
            ):
                raise FinancialLedgerConflict(
                    "SOL fee and rent reservation accounts are missing"
                )
            expected_reservation.extend(
                (
                    (gas_wallet_account.id, "debit", network_fee_amount),
                    (gas_reserved_account.id, "credit", network_fee_amount),
                )
            )
            if network_fee_token.id == token.id:
                reserved_principal_required += network_fee_amount
            elif (
                await self._account_balance(gas_reserved_account.id)
                < network_fee_amount
            ):
                raise FinancialLedgerConflict(
                    "Reserved SOL fees and rent are no longer available"
                )
        await self._assert_journal(
            reservation,
            expected=tuple(expected_reservation),
        )
        if await self._account_balance(reserved_account.id) < reserved_principal_required:
            raise FinancialLedgerConflict(
                "Reserved withdrawal principal is no longer available"
            )
        if (
            await self._get_journal(operation.id, "withdrawal_settlement")
            is not None
            or await self._get_journal(operation.id, "withdrawal_release") is not None
        ):
            raise FinancialLedgerConflict(
                "Withdrawal reservation has already been settled or released"
            )

        fee_amount = Decimal(str(quote.platform_fee_amount))
        assessment = await self._get_assessment(operation.id)
        fee_reservation = await self._get_journal(operation.id, "reservation")
        if fee_amount == 0:
            if assessment is not None or fee_reservation is not None:
                raise FinancialLedgerConflict(
                    "Zero-fee withdrawal has unexpected fee reservation history"
                )
            return
        fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
        fee_wallet_account = await self._get_account(
            account_type="customer_wallet",
            wallet_id=quote.wallet_id,
            network_id=quote.network_id,
            asset_token_id=quote.fee_token_id,
        )
        fee_reserved_account = await self._get_account(
            account_type="customer_reserved",
            wallet_id=quote.wallet_id,
            network_id=quote.network_id,
            asset_token_id=quote.fee_token_id,
        )
        if (
            fee_token is None
            or assessment is None
            or assessment.status != "reserved"
            or fee_reservation is None
            or fee_wallet_account is None
            or fee_reserved_account is None
            or not fee_wallet_account.is_active
            or not fee_reserved_account.is_active
        ):
            raise FinancialLedgerConflict(
                "Withdrawal fee reservation is missing"
            )
        self._validate_assessment(assessment, quote)
        await self._assert_journal(
            fee_reservation,
            expected=(
                (fee_wallet_account.id, "debit", fee_amount),
                (fee_reserved_account.id, "credit", fee_amount),
            ),
        )
        if await self._account_balance(fee_reserved_account.id) < fee_amount:
            raise FinancialLedgerConflict(
                "Reserved withdrawal fee is no longer available"
            )

    async def settle_reviewed_withdrawal(
        self,
        *,
        quote_id: UUID,
        succeeded: bool,
    ) -> None:
        async with self.session.begin_nested():
            check_id = await self.session.scalar(
                select(PaymentCheckClaim.payment_check_id).where(
                    PaymentCheckClaim.quote_id == quote_id
                )
            )
            if check_id is not None:
                await self.session.scalar(
                    select(PaymentCheck)
                    .where(PaymentCheck.id == check_id)
                    .with_for_update()
                )
            operation = await self.session.scalar(
                select(FinancialOperation)
                .where(
                    FinancialOperation.quote_id == quote_id,
                    FinancialOperation.operation_type == "withdrawal",
                )
                .with_for_update()
            )
            if operation is None:
                raise FinancialLedgerConflict(
                    "Reviewed withdrawal operation was not found"
                )
            if operation.status in {"succeeded", "failed"}:
                if operation.status != ("succeeded" if succeeded else "failed"):
                    raise FinancialLedgerConflict(
                        "Reviewed withdrawal already settled with a different outcome"
                    )
                return
            if operation.status not in {"reserved", "uncertain"}:
                raise FinancialLedgerConflict(
                    "Reviewed withdrawal is not awaiting reconciliation"
                )
            _, quote, _ = await self._load_operation(operation.id)
            operation.status = "succeeded" if succeeded else "failed"
            await self.session.flush()
            token = await self._lock_token(quote.network_id, quote.asset_token_id)
            network = await self.session.get(SupportedNetwork, quote.network_id)
            if network is None:
                raise FinancialLedgerConflict(
                    "Reviewed withdrawal network identity is missing"
                )
            amount = Decimal(
                self._transfer_base_units(
                    Decimal(str(quote.amount)),
                    token.decimals,
                )
            ).scaleb(-token.decimals)
            reserved_account = await self._get_account(
                account_type="customer_reserved",
                wallet_id=quote.wallet_id,
                network_id=quote.network_id,
                asset_token_id=token.id,
            )
            if reserved_account is None or await self._account_balance(
                reserved_account.id
            ) < amount:
                raise FinancialLedgerConflict(
                    "Reserved withdrawal principal is missing"
                )
            network_fee_postings: list[tuple[UUID, str, Decimal]] = []
            if network is not None and is_solana_mainnet_network(network):
                if succeeded:
                    raise FinancialLedgerConflict(
                        "Solana withdrawal cannot settle without verified finality"
                    )
                intent = await self.session.scalar(
                    select(SolanaWithdrawalIntent)
                    .where(
                        SolanaWithdrawalIntent.operation_id == operation.id,
                        SolanaWithdrawalIntent.quote_id == quote.id,
                    )
                    .with_for_update()
                )
                fee_token = (
                    await self._lock_token(
                        quote.network_id,
                        quote.network_fee_token_id,
                    )
                    if quote.network_fee_token_id is not None
                    else None
                )
                if (
                    intent is None
                    or intent.status not in {"rejected", "expired"}
                    or fee_token is None
                    or fee_token.symbol.upper() != "SOL"
                    or fee_token.kind != AssetKind.NATIVE
                    or fee_token.decimals != 9
                    or intent.required_sol_reserve_lamports
                    != intent.base_fee_lamports
                    + intent.priority_fee_lamports
                    + intent.rent_reserve_lamports
                ):
                    raise FinancialLedgerConflict(
                        "Solana withdrawal is not safely releasable"
                    )
                reserve = Decimal(
                    intent.required_sol_reserve_lamports
                ).scaleb(-9)
                fee_reserved_account = await self._get_account(
                    account_type="customer_reserved",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=fee_token.id,
                )
                fee_wallet_account = await self._get_account(
                    account_type="customer_wallet",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=fee_token.id,
                )
                if (
                    fee_reserved_account is None
                    or fee_wallet_account is None
                    or not fee_reserved_account.is_active
                    or not fee_wallet_account.is_active
                    or await self._account_balance(fee_reserved_account.id)
                    < reserve
                ):
                    raise FinancialLedgerConflict(
                        "Reserved Solana fees and rent are missing"
                    )
                network_fee_postings.extend(
                    (
                        (fee_reserved_account.id, "debit", reserve),
                        (fee_wallet_account.id, "credit", reserve),
                    )
                )
            elif network is not None and is_evm_mainnet_network(network):
                fee_token = (
                    await self._lock_token(
                        quote.network_id,
                        quote.network_fee_token_id,
                    )
                    if quote.network_fee_token_id is not None
                    else None
                )
                if (
                    fee_token is None
                    or fee_token.symbol.upper() != network.native_symbol.upper()
                    or fee_token.kind != AssetKind.NATIVE
                    or fee_token.decimals != 18
                    or quote.maximum_network_fee is None
                ):
                    raise FinancialLedgerConflict(
                        "EVM Mainnet settlement fee identity is missing"
                    )
                maximum_fee = Decimal(str(quote.maximum_network_fee))
                if not maximum_fee.is_finite() or maximum_fee <= 0:
                    raise FinancialLedgerConflict(
                        "EVM Mainnet settlement fee ceiling is invalid"
                    )
                maximum_fee = Decimal(
                    self._transfer_base_units(maximum_fee, fee_token.decimals)
                ).scaleb(-fee_token.decimals)
                transaction = await self.session.scalar(
                    select(Transaction)
                    .where(Transaction.transfer_quote_id == quote.id)
                    .with_for_update()
                )
                execution = await self.session.scalar(
                    select(EthereumWithdrawalExecution)
                    .where(EthereumWithdrawalExecution.operation_id == operation.id)
                    .with_for_update()
                )
                actual_fee = _ZERO
                has_transaction_hash = (
                    transaction is not None and transaction.tx_hash is not None
                )
                broadcast_attempted = (
                    execution is not None
                    and execution.broadcast_attempt_count == 1
                )
                if has_transaction_hash:
                    if transaction is None or transaction.tx_hash is None:
                        raise FinancialLedgerConflict(
                            "Ethereum transaction identity could not be loaded"
                        )
                    if (
                        execution is None
                        or execution.signed_transaction_hash is None
                        or transaction.tx_hash.lower()
                        not in {
                            execution.signed_transaction_hash.lower(),
                            (execution.replacement_tx_hash or "").lower(),
                        }
                    ):
                        raise FinancialLedgerConflict(
                            "EVM transaction hash has no matching durable execution"
                        )
                    if (
                        not transaction.network_fee_is_actual
                        or transaction.fee_amount is None
                    ):
                        if broadcast_attempted:
                            raise FinancialLedgerConflict(
                                "EVM Mainnet receipt fee is not verified"
                            )
                    else:
                        actual_fee = Decimal(str(transaction.fee_amount))
                        if (
                            not actual_fee.is_finite()
                            or actual_fee < 0
                            or actual_fee > maximum_fee
                        ):
                            raise FinancialLedgerConflict(
                                "EVM Mainnet actual fee exceeds its reserved ceiling"
                            )
                        if actual_fee > 0:
                            self._transfer_base_units(actual_fee, fee_token.decimals)
                elif succeeded:
                    raise FinancialLedgerConflict(
                        "EVM Mainnet success requires a persisted transaction receipt"
                    )
                elif broadcast_attempted:
                    raise FinancialLedgerConflict(
                        "Uncertain EVM broadcast cannot release its reservation"
                    )
                if succeeded and not (
                    has_transaction_hash
                    and execution is not None
                    and execution.broadcast_attempt_count == 1
                    and transaction is not None
                    and transaction.network_fee_is_actual
                    and transaction.status == TxStatus.CONFIRMED
                ):
                    raise FinancialLedgerConflict(
                        "EVM Mainnet success requires a verified broadcast receipt"
                    )
                if (
                    broadcast_attempted
                    and not succeeded
                    and (
                        transaction is None
                        or transaction.status != TxStatus.FAILED
                        or not transaction.network_fee_is_actual
                    )
                ):
                    raise FinancialLedgerConflict(
                        "EVM Mainnet failure requires a verified failed receipt"
                    )
                gas_reserved_account = await self._get_account(
                    account_type="customer_reserved",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=fee_token.id,
                )
                gas_wallet_account = await self._get_account(
                    account_type="customer_wallet",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=fee_token.id,
                )
                if (
                    gas_reserved_account is None
                    or gas_wallet_account is None
                    or not gas_reserved_account.is_active
                    or not gas_wallet_account.is_active
                ):
                    raise FinancialLedgerConflict(
                        "EVM Mainnet network-fee reservation accounts are missing"
                    )
                required_gas_reserve = maximum_fee
                if fee_token.id == token.id:
                    required_gas_reserve += amount
                if (
                    await self._account_balance(gas_reserved_account.id)
                    < required_gas_reserve
                ):
                    raise FinancialLedgerConflict(
                        "Reserved EVM Mainnet network fee is missing"
                    )
                if actual_fee > 0:
                    expense_account = await self._get_or_create_account(
                        account_type="treasury_network_expense",
                        wallet_id=None,
                        network_id=quote.network_id,
                        asset_token_id=fee_token.id,
                        token_locked=True,
                    )
                    network_fee_postings.extend(
                        (
                            (gas_reserved_account.id, "debit", actual_fee),
                            (expense_account.id, "credit", actual_fee),
                        )
                    )
                unused_fee = maximum_fee - actual_fee
                if unused_fee > 0:
                    network_fee_postings.extend(
                        (
                            (gas_reserved_account.id, "debit", unused_fee),
                            (gas_wallet_account.id, "credit", unused_fee),
                        )
                    )
            if succeeded:
                clearing_account = await self._get_or_create_account(
                    account_type="withdrawal_clearing",
                    wallet_id=None,
                    network_id=quote.network_id,
                    asset_token_id=token.id,
                    token_locked=True,
                )
                await self._post_journal(
                    operation_id=operation.id,
                    journal_type="withdrawal_settlement",
                    idempotency_key=self._operation_key(
                        "reviewed-withdrawal-principal-settlement",
                        quote.id,
                        quote.idempotency_key or "",
                    ),
                    postings=tuple(
                        [
                            (reserved_account.id, "debit", amount),
                            (clearing_account.id, "credit", amount),
                        ]
                        + network_fee_postings
                    ),
                )
                await self._complete_payment_check_claim(quote)
            else:
                wallet_account = await self._get_account(
                    account_type="customer_wallet",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=token.id,
                )
                if wallet_account is None:
                    raise FinancialLedgerConflict(
                        "Withdrawal principal account is missing"
                    )
                await self._post_journal(
                    operation_id=operation.id,
                    journal_type="withdrawal_release",
                    idempotency_key=self._operation_key(
                        "reviewed-withdrawal-principal-release",
                        quote.id,
                        quote.idempotency_key or "",
                    ),
                    postings=tuple(
                        [
                            (reserved_account.id, "debit", amount),
                            (wallet_account.id, "credit", amount),
                        ]
                        + network_fee_postings
                    ),
                )
            if is_evm_mainnet_network(network) and execution is not None:
                execution.recovery_status = "confirmed" if succeeded else "failed"
                execution.recovery_last_checked_at = datetime.now(UTC)
            if Decimal(str(quote.platform_fee_amount)) > 0:
                if succeeded:
                    await self.accrue_fee(
                        operation.id,
                        idempotency_key=self._operation_key(
                            "reviewed-withdrawal-accrue",
                            quote.id,
                            str(quote.id),
                        ),
                        allow_reviewed_withdrawal_fee=True,
                    )
                else:
                    await self.release_fee(
                        operation.id,
                        idempotency_key=self._operation_key(
                            "reviewed-withdrawal-release",
                            quote.id,
                            str(quote.id),
                        ),
                        allow_reviewed_withdrawal_fee=True,
                    )

    async def _complete_payment_check_claim(self, quote: TransferQuote) -> None:
        claim = await self.session.scalar(
            select(PaymentCheckClaim)
            .where(PaymentCheckClaim.quote_id == quote.id)
            .with_for_update()
        )
        if claim is None or claim.completed_at is not None:
            return
        if claim.terminal_reason is not None:
            raise FinancialLedgerConflict(
                "A terminal payment-check claim cannot settle successfully"
            )
        transaction = await self.session.scalar(
            select(Transaction)
            .where(
                Transaction.transfer_quote_id == quote.id,
                Transaction.status == TxStatus.CONFIRMED,
            )
            .with_for_update()
        )
        if transaction is None:
            raise FinancialLedgerConflict(
                "Confirmed payment-check transaction is required for settlement"
            )
        check = await self.session.scalar(
            select(PaymentCheck)
            .where(PaymentCheck.id == claim.payment_check_id)
            .with_for_update()
        )
        if (
            check is None
            or check.status != CheckStatus.ACTIVE
            or check.activations_used >= check.max_activations
        ):
            raise FinancialLedgerConflict(
                "Payment check cannot record another completed activation"
            )
        claim.completed_at = datetime.now(UTC)
        check.activations_used += 1
        check.claimer_user_id = claim.claimant_user_id
        check.claim_tx_id = transaction.id
        check.claimed_at = claim.completed_at
        if check.activations_used >= check.max_activations:
            check.status = CheckStatus.CLAIMED

    async def reserve_tron_withdrawal(
        self,
        *,
        quote_id: UUID,
        user_id: int,
        resource_max_age_seconds: int = 30,
    ) -> FinancialOperation:
        if resource_max_age_seconds < 1:
            raise FinancialLedgerConflict("TRON resource freshness bound is invalid")

        operation: FinancialOperation | None = None
        async with self.session.begin_nested():
            await self._require_read_committed()
            quote = await self.session.scalar(
                select(TransferQuote)
                .where(
                    TransferQuote.id == quote_id,
                    TransferQuote.user_id == user_id,
                )
                .with_for_update()
            )
            intent = await self.session.scalar(
                select(TronWithdrawalIntent)
                .where(TronWithdrawalIntent.quote_id == quote_id)
                .with_for_update()
            )
            if quote is None or intent is None:
                raise LookupError("Prepared TRON withdrawal was not found")
            if intent.status == "RESERVED" and intent.operation_id is not None:
                operation = await self.session.scalar(
                    select(FinancialOperation)
                    .where(FinancialOperation.id == intent.operation_id)
                    .with_for_update()
                )
                if operation is None or operation.quote_id != quote.id:
                    raise FinancialLedgerConflict(
                        "Existing TRON reservation has no matching operation"
                    )
                if operation.status != "reserved":
                    raise FinancialLedgerConflict(
                        "Existing TRON reservation is not in a recoverable state"
                    )
                reservation_event = await self.session.scalar(
                    select(TronWithdrawalAuditEvent).where(
                        TronWithdrawalAuditEvent.intent_id == intent.id,
                        TronWithdrawalAuditEvent.from_state == "AWAITING_CONFIRMATION",
                        TronWithdrawalAuditEvent.to_state == "RESERVED",
                    )
                )
                if (
                    reservation_event is None
                    or reservation_event.created_at > quote.expires_at
                ):
                    raise FinancialLedgerConflict(
                        "Existing TRON reservation has no timely confirmation evidence"
                    )
            elif intent.status != "AWAITING_CONFIRMATION":
                raise FinancialLedgerConflict(
                    "TRON withdrawal is not awaiting user confirmation"
                )
            if quote.operation_type != "withdrawal" or quote.idempotency_key is None:
                raise FinancialLedgerConflict("Saved quote is not a withdrawal intent")

            network = await self.session.get(SupportedNetwork, quote.network_id)
            token = await self.session.get(SupportedToken, quote.asset_token_id)
            fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
            network_fee_token = (
                await self.session.get(SupportedToken, quote.network_fee_token_id)
                if quote.network_fee_token_id is not None
                else None
            )
            if network is None or token is None or fee_token is None:
                raise FinancialLedgerConflict("Withdrawal quote identity is incomplete")
            try:
                TransferQuoteService.validate_quote_snapshot(
                    quote,
                    network=network,
                    token=token,
                    fee_token=fee_token,
                    network_fee_token=network_fee_token,
                )
            except TransferQuoteIntegrityError as exc:
                raise FinancialLedgerConflict(
                    "Withdrawal quote failed its integrity check"
                ) from exc
            if network.key == TRON_MAINNET_NETWORK_KEY:
                if network_fee_token is None:
                    raise FinancialLedgerConflict(
                        "Mainnet TRON withdrawal fee identity is missing"
                    )
                try:
                    if token.symbol.upper() == "USDT":
                        validate_mainnet_usdt_identity(
                            network_key=network.key,
                            network_family=network.network_family,
                            chain_id=network.chain_id,
                            is_testnet=network.is_testnet,
                            network_active=network.is_active,
                            token_symbol=token.symbol.upper(),
                            token_kind=token.kind.value,
                            token_contract_address=token.contract_address or "",
                            token_decimals=token.decimals,
                            token_active=token.is_active,
                        )
                    elif token.symbol.upper() == "TRX":
                        validate_mainnet_trx_identity(
                            network_key=network.key,
                            network_family=network.network_family,
                            chain_id=network.chain_id,
                            is_testnet=network.is_testnet,
                            network_active=network.is_active,
                            token_symbol=token.symbol.upper(),
                            token_kind=token.kind.value,
                            token_contract_address=token.contract_address,
                            token_decimals=token.decimals,
                            token_active=token.is_active,
                        )
                    else:
                        raise ValueError("Unsupported TRON Mainnet withdrawal asset")
                except ValueError as exc:
                    raise FinancialLedgerConflict(
                        "Mainnet TRON asset identity is disabled or inconsistent"
                    ) from exc
            elif network.key == "tron_shasta":
                if (
                    network.network_family != "tron"
                    or network.chain_id is not None
                    or not network.is_testnet
                    or not network.is_active
                    or token.symbol.upper() != _USDT
                    or token.kind != AssetKind.TRC20
                    or not token.contract_address
                    or token.decimals != _USDT_DECIMALS
                    or not token.is_active
                    or fee_token.id != token.id
                ):
                    raise FinancialLedgerConflict(
                        "Shasta TRON USDT identity is disabled or inconsistent"
                    )
                try:
                    validate_tron_address(token.contract_address)
                except ValueError as exc:
                    raise FinancialLedgerConflict(
                        "Shasta USDT contract identity is invalid"
                    ) from exc
            else:
                raise FinancialLedgerConflict("Unsupported TRON network")
            if (
                token.network_id != network.id
                or fee_token.symbol.upper() != _USDT
                or fee_token.decimals != _USDT_DECIMALS
                or fee_token.network_id != network.id
                or network_fee_token is None
                or network_fee_token.symbol.upper() != "TRX"
                or network_fee_token.kind != AssetKind.NATIVE
                or network_fee_token.decimals != TRON_MAINNET_TRX_DECIMALS
                or network_fee_token.network_id != network.id
                or (
                    network.key == "tron_shasta"
                    and (
                        fee_token.id != token.id
                        or not network_fee_token.is_active
                    )
                )
                or (
                    network.key == TRON_MAINNET_NETWORK_KEY
                    and (
                        network_fee_token.contract_address is not None
                        or network_fee_token.is_active
                    )
                )
            ):
                raise FinancialLedgerConflict(
                    "Withdrawal quote has an inconsistent TRON fee identity"
                )
            if (
                quote.status not in {"quoted", "confirmed"}
                or Decimal(str(quote.amount_usd)) < MINIMUM_TRANSFER_USD
                or Decimal(str(quote.platform_fee_amount)) != PLATFORM_FEE_USDT
                or Decimal(str(quote.recipient_amount)) != Decimal(str(quote.amount))
                or quote.maximum_network_fee is None
                or (
                    operation is None
                    and quote.expires_at <= datetime.now(UTC)
                )
            ):
                raise FinancialLedgerConflict(
                    "Withdrawal is not on an active approved TRON USDT configuration"
                )

            estimate = intent.resource_estimate
            if not isinstance(estimate, dict):
                raise FinancialLedgerConflict("TRON withdrawal resource estimate is missing")
            try:
                observed_at = datetime.fromisoformat(str(estimate["observed_at"]))
                max_fee_sun = int(estimate["maximum_fee_sun"])
                estimated_fee_sun = int(estimate["estimated_fee_sun"])
                provider_id = str(estimate["provider_id"])
            except (KeyError, TypeError, ValueError):
                raise FinancialLedgerConflict("TRON resource estimate is malformed") from None
            now = datetime.now(UTC)
            if (
                observed_at.tzinfo is None
                or now - observed_at < timedelta(0)
                or (
                    operation is None
                    and now - observed_at > timedelta(seconds=resource_max_age_seconds)
                )
                or not provider_id
                or max_fee_sun <= 0
                or estimated_fee_sun < 0
                or estimated_fee_sun > max_fee_sun
                or Decimal(max_fee_sun).scaleb(-6)
                != Decimal(str(quote.maximum_network_fee))
                or Decimal(estimated_fee_sun).scaleb(-6)
                != Decimal(str(quote.estimated_network_fee))
            ):
                raise FinancialLedgerConflict(
                    "TRON withdrawal resource estimate is stale or mismatched"
                )

            wallet = await self.session.scalar(
                select(Wallet)
                .where(
                    Wallet.id == quote.wallet_id,
                    Wallet.user_id == user_id,
                    Wallet.is_active.is_(True),
                    Wallet.status == "active",
                )
                .with_for_update()
            )
            user = await self.session.scalar(
                select(User)
                .where(User.id == user_id, User.status == UserStatus.ACTIVE)
                .with_for_update()
            )
            if (
                wallet is None
                or user is None
                or wallet.mode.value != "custodial"
            ):
                raise FinancialLedgerConflict(
                    "Withdrawal wallet is unavailable or not owned by an active user"
                )

            amount_units = self._transfer_base_units(
                Decimal(str(quote.amount)),
                token.decimals,
            )
            network_fee_units = self._transfer_base_units(
                Decimal(str(quote.maximum_network_fee)),
                network_fee_token.decimals,
            )
            amount = Decimal(amount_units).scaleb(-token.decimals)
            network_fee = Decimal(network_fee_units).scaleb(
                -network_fee_token.decimals
            )
            reserve_amounts = {token.id: amount}
            reserve_amounts[network_fee_token.id] = (
                reserve_amounts.get(network_fee_token.id, _ZERO) + network_fee
            )
            account_pairs: dict[int, tuple[FinancialAccount, FinancialAccount]] = {}
            for asset_id in reserve_amounts:
                account = await self._get_or_create_account(
                    account_type="customer_wallet",
                    wallet_id=wallet.id,
                    network_id=network.id,
                    asset_token_id=asset_id,
                )
                reserved = await self._get_or_create_account(
                    account_type="customer_reserved",
                    wallet_id=wallet.id,
                    network_id=network.id,
                    asset_token_id=asset_id,
                )
                account_pairs[asset_id] = (account, reserved)
            locked_accounts = list(
                await self.session.scalars(
                    select(FinancialAccount)
                    .where(
                        FinancialAccount.id.in_(
                            sorted(
                                {
                                    account.id
                                    for pair in account_pairs.values()
                                    for account in pair
                                },
                                key=str,
                            )
                        )
                    )
                    .order_by(FinancialAccount.id)
                    .with_for_update()
                )
            )
            accounts_by_id = {row.id: row for row in locked_accounts}
            account_pairs = {
                asset_id: (
                    accounts_by_id[account.id],
                    accounts_by_id[reserved.id],
                )
                for asset_id, (account, reserved) in account_pairs.items()
            }
            if any(
                not account.is_active or not reserved.is_active
                for account, reserved in account_pairs.values()
            ):
                raise FinancialLedgerConflict("Withdrawal accounting account is inactive")
            if operation is None:
                now = datetime.now(UTC)
                if quote.expires_at <= now:
                    raise FinancialLedgerConflict("Withdrawal quote expired before reservation")
                for asset_id, required in reserve_amounts.items():
                    if (
                        await self._account_balance(
                            account_pairs[asset_id][0].id
                        )
                        < required
                    ):
                        raise FinancialLedgerConflict(
                            "Insufficient posted TRON asset for principal and network fee"
                        )
                if quote.status == "quoted":
                    quote.status = "confirmed"
                    quote.confirmed_at = now
                    await self.session.flush([quote])
                operation = FinancialOperation(
                    quote_id=quote.id,
                    operation_type="withdrawal",
                    idempotency_key=self._operation_key(
                        "tron-withdrawal-reserve",
                        quote.id,
                        quote.idempotency_key,
                    ),
                    status="reserved",
                    review_status="pending_review",
                )
                self.session.add(operation)
                await self.session.flush()
                await self.reserve_fee(
                    operation.id,
                    idempotency_key=self._operation_key(
                        "tron-withdrawal-fee-reserve",
                        quote.id,
                        quote.idempotency_key,
                    ),
                )
                postings: list[tuple[UUID, str, Decimal]] = []
                for asset_id, required in sorted(
                    reserve_amounts.items(),
                    key=lambda item: str(item[0]),
                ):
                    account, reserved = account_pairs[asset_id]
                    postings.extend(
                        (
                            (account.id, "debit", required),
                            (reserved.id, "credit", required),
                        )
                    )
                await self._post_journal(
                    operation_id=operation.id,
                    journal_type="withdrawal_reservation",
                    idempotency_key=self._operation_key(
                        "tron-withdrawal-principal-reserve",
                        quote.id,
                        quote.idempotency_key,
                    ),
                    postings=tuple(postings),
                )
                intent.operation_id = operation.id
                intent.status = "RESERVED"
                self.session.add(
                    TronWithdrawalAuditEvent(
                        intent_id=intent.id,
                        from_state="AWAITING_CONFIRMATION",
                        to_state="RESERVED",
                        actor="financial-ledger",
                        evidence_hash=intent.intent_fingerprint,
                        created_at=now,
                    )
                )
                await self.session.flush()

        if operation is None:
            raise FinancialLedgerConflict("TRON reservation produced no durable operation")
        await self.verify_tron_withdrawal_reservation(
            operation_id=operation.id,
            user_id=user_id,
        )
        await self.session.commit()
        return operation

    async def verify_tron_withdrawal_reservation(
        self,
        *,
        operation_id: UUID,
        user_id: int,
    ) -> FinancialOperation:
        operation, quote, fee_token = await self._load_operation(operation_id)
        intent = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.operation_id == operation.id)
            .with_for_update()
        )
        if (
            operation.operation_type != "withdrawal"
            or operation.status != "reserved"
            or quote.user_id != user_id
            or intent is None
            or intent.status
            not in {
                "RESERVED",
                "APPROVED",
                "SIGNING",
                "SIGNED",
                "SUBMITTED",
                "CONFIRMING",
                "UNCERTAIN",
                "MANUAL_REVIEW",
            }
            or intent.operation_id != operation.id
        ):
            raise FinancialLedgerConflict(
                "Withdrawal does not have a matching active reservation"
            )
        reservation_event = await self.session.scalar(
            select(TronWithdrawalAuditEvent).where(
                TronWithdrawalAuditEvent.intent_id == intent.id,
                TronWithdrawalAuditEvent.from_state == "AWAITING_CONFIRMATION",
                TronWithdrawalAuditEvent.to_state == "RESERVED",
            )
        )
        if (
            reservation_event is None
            or reservation_event.created_at > quote.expires_at
        ):
            raise FinancialLedgerConflict(
                "Withdrawal reservation has no timely confirmation evidence"
            )

        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        network_fee_token = (
            await self.session.get(SupportedToken, quote.network_fee_token_id)
            if quote.network_fee_token_id is not None
            else None
        )
        if network is None or token is None or network_fee_token is None:
            raise FinancialLedgerConflict("Withdrawal reservation identity is incomplete")
        try:
            TransferQuoteService.validate_quote_snapshot(
                quote,
                network=network,
                token=token,
                fee_token=fee_token,
                network_fee_token=network_fee_token,
            )
        except TransferQuoteIntegrityError as exc:
            raise FinancialLedgerConflict(
                "Withdrawal reservation quote failed its integrity check"
            ) from exc
        is_mainnet = network.key == TRON_MAINNET_NETWORK_KEY
        is_shasta = network.key == "tron_shasta"
        try:
            if is_mainnet and token.symbol.upper() == "USDT":
                validate_mainnet_usdt_asset_identity(
                    network_key=network.key,
                    network_family=network.network_family,
                    chain_id=network.chain_id,
                    is_testnet=network.is_testnet,
                    token_symbol=token.symbol.upper(),
                    token_kind=token.kind.value,
                    token_contract_address=token.contract_address or "",
                    token_decimals=token.decimals,
                )
            elif is_mainnet and token.symbol.upper() == "TRX":
                validate_mainnet_trx_asset_identity(
                    network_key=network.key,
                    network_family=network.network_family,
                    chain_id=network.chain_id,
                    is_testnet=network.is_testnet,
                    token_symbol=token.symbol.upper(),
                    token_kind=token.kind.value,
                    token_contract_address=token.contract_address,
                    token_decimals=token.decimals,
                )
            elif is_shasta and (
                network.network_family == "tron"
                and network.chain_id is None
                and network.is_testnet
                and network.is_active
                and token.symbol.upper() == _USDT
                and token.kind == AssetKind.TRC20
                and token.contract_address
                and token.decimals == _USDT_DECIMALS
                and token.is_active
                and fee_token.id == token.id
            ):
                validate_tron_address(token.contract_address)
            else:
                raise ValueError("Unsupported TRON withdrawal asset identity")
        except ValueError as exc:
            raise FinancialLedgerConflict(
                "Withdrawal reservation asset identity is invalid"
            ) from exc
        if (
            quote.status != "confirmed"
            or quote.confirmed_at is None
            or quote.confirmed_at > quote.expires_at
            or quote.operation_type != "withdrawal"
            or quote.idempotency_key is None
            or token.network_id != network.id
            or fee_token.symbol.upper() != _USDT
            or fee_token.decimals != _USDT_DECIMALS
            or fee_token.network_id != network.id
            or (token.symbol.upper() == "USDT" and fee_token.id != token.id)
            or (token.symbol.upper() == "TRX" and fee_token.id == token.id)
            or network_fee_token.symbol.upper() != "TRX"
            or network_fee_token.kind != AssetKind.NATIVE
            or network_fee_token.decimals != TRON_MAINNET_TRX_DECIMALS
            or network_fee_token.network_id != network.id
            or (is_shasta and not network_fee_token.is_active)
            or quote.amount_usd is None
            or Decimal(str(quote.amount_usd)) < MINIMUM_TRANSFER_USD
            or Decimal(str(quote.platform_fee_amount)) != PLATFORM_FEE_USDT
            or Decimal(str(quote.recipient_amount)) != Decimal(str(quote.amount))
            or quote.recipient_address is None
        ):
            raise FinancialLedgerConflict(
                "Withdrawal reservation no longer matches approved TRON policy"
            )
        estimate = intent.resource_estimate
        if not isinstance(estimate, dict):
            raise FinancialLedgerConflict("Withdrawal resource reservation is missing")
        try:
            observed_at = datetime.fromisoformat(str(estimate["observed_at"]))
            maximum_fee_sun = estimate["maximum_fee_sun"]
            estimated_fee_sun = estimate["estimated_fee_sun"]
            provider_id = estimate["provider_id"]
        except (KeyError, TypeError, ValueError):
            raise FinancialLedgerConflict("Withdrawal resource reservation is malformed") from None
        if (
            observed_at.tzinfo is None
            or observed_at > quote.confirmed_at
            or type(maximum_fee_sun) is not int
            or type(estimated_fee_sun) is not int
            or maximum_fee_sun <= 0
            or estimated_fee_sun < 0
            or estimated_fee_sun > maximum_fee_sun
            or not isinstance(provider_id, str)
            or not provider_id.strip()
            or quote.maximum_network_fee is None
            or Decimal(maximum_fee_sun).scaleb(-6)
            != Decimal(str(quote.maximum_network_fee))
            or Decimal(estimated_fee_sun).scaleb(-6)
            != Decimal(str(quote.estimated_network_fee))
        ):
            raise FinancialLedgerConflict(
                "Withdrawal resource reservation does not match the confirmed quote"
            )
        try:
            validate_tron_address(quote.recipient_address)
        except ValueError as exc:
            raise FinancialLedgerConflict(
                "Withdrawal recipient address is invalid"
            ) from exc

        wallet = await self.session.scalar(
            select(Wallet)
            .where(
                Wallet.id == quote.wallet_id,
                Wallet.user_id == user_id,
                Wallet.is_active.is_(True),
                Wallet.status == "active",
            )
            .with_for_update()
        )
        user = await self.session.scalar(
            select(User)
            .where(User.id == user_id, User.status == UserStatus.ACTIVE)
            .with_for_update()
        )
        if wallet is None or user is None or wallet.mode.value != "custodial":
            raise FinancialLedgerConflict(
                "Withdrawal reservation wallet is not owned by an active user"
            )

        principal_units = self._transfer_base_units(
            Decimal(str(quote.amount)),
            token.decimals,
        )
        maximum_fee_units = self._transfer_base_units(
            Decimal(str(quote.maximum_network_fee)),
            network_fee_token.decimals,
        )
        fee_units = self._transfer_base_units(
            Decimal(str(quote.platform_fee_amount)),
            fee_token.decimals,
        )
        principal_amount = Decimal(principal_units).scaleb(-token.decimals)
        fee_amount = Decimal(fee_units).scaleb(-fee_token.decimals)
        maximum_fee_amount = Decimal(maximum_fee_units).scaleb(
            -network_fee_token.decimals
        )
        expected_reserve_amounts = {token.id: principal_amount}
        expected_reserve_amounts[network_fee_token.id] = (
            expected_reserve_amounts.get(network_fee_token.id, _ZERO)
            + maximum_fee_amount
        )
        accounts_by_asset: dict[int, tuple[FinancialAccount, FinancialAccount]] = {}
        for asset_id in expected_reserve_amounts:
            wallet_account = await self._get_account(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=asset_id,
            )
            reserved_account = await self._get_account(
                account_type="customer_reserved",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=asset_id,
            )
            if (
                wallet_account is None
                or reserved_account is None
                or not wallet_account.is_active
                or not reserved_account.is_active
            ):
                raise FinancialLedgerConflict(
                    "Withdrawal reservation accounts are missing"
                )
            accounts_by_asset[asset_id] = (wallet_account, reserved_account)
        fee_wallet_account = await self._get_account(
            account_type="customer_wallet",
            wallet_id=wallet.id,
            network_id=network.id,
            asset_token_id=fee_token.id,
        )
        fee_reserved_account = await self._get_account(
            account_type="customer_reserved",
            wallet_id=wallet.id,
            network_id=network.id,
            asset_token_id=fee_token.id,
        )
        if fee_wallet_account is None or fee_reserved_account is None:
            raise FinancialLedgerConflict("Withdrawal fee accounts are missing")
        principal_journal = await self._get_journal(
            operation.id,
            "withdrawal_reservation",
        )
        fee_journal = await self._get_journal(operation.id, "reservation")
        assessment = await self._get_assessment(operation.id, lock=True)
        if principal_journal is None or fee_journal is None or assessment is None:
            raise FinancialLedgerConflict("Withdrawal reservation journals are incomplete")
        self._validate_assessment(assessment, quote)
        if assessment.status != "reserved":
            raise FinancialLedgerConflict("Withdrawal fee is not reserved")
        await self._assert_journal(
            principal_journal,
            expected=tuple(
                posting
                for asset_id, amount in sorted(
                    expected_reserve_amounts.items(),
                    key=lambda item: str(item[0]),
                )
                for wallet_account, reserved_account in (
                    accounts_by_asset[asset_id],
                )
                for posting in (
                    (wallet_account.id, "debit", amount),
                    (reserved_account.id, "credit", amount),
                )
            ),
        )
        await self._assert_journal(
            fee_journal,
            expected=(
                (fee_wallet_account.id, "debit", fee_amount),
                (fee_reserved_account.id, "credit", fee_amount),
            ),
        )
        return operation

    async def reject_tron_withdrawal(
        self,
        *,
        operation_id: UUID,
        actor: str,
        evidence_hash: str,
        commit: bool = True,
    ) -> None:
        if not actor.strip() or not re.fullmatch(r"[0-9a-f]{64}", evidence_hash):
            raise FinancialLedgerConflict("TRON withdrawal rejection evidence is invalid")
        async with self.session.begin_nested():
            await self._require_read_committed()
            operation, quote, _ = await self._load_operation(operation_id)
            intent = await self.session.scalar(
                select(TronWithdrawalIntent)
                .where(TronWithdrawalIntent.operation_id == operation.id)
                .with_for_update()
            )
            network_fee_token = (
                await self.session.get(SupportedToken, quote.network_fee_token_id)
                if quote.network_fee_token_id is not None
                else None
            )
            existing = await self._get_journal(operation.id, "withdrawal_release")
            if (
                intent is None
                or network_fee_token is None
                or operation.review_status != "rejected"
            ):
                raise FinancialLedgerConflict(
                    "Rejected TRON withdrawal identity is incomplete"
                )
            if existing is not None:
                if intent.status != "REJECTED" or operation.status != "cancelled":
                    raise FinancialLedgerConflict(
                        "Existing TRON rejection release is inconsistent"
                    )
            else:
                if intent.status != "RESERVED" or operation.status != "reserved":
                    raise FinancialLedgerConflict(
                        "Only an unexecuted reserved withdrawal may be rejected"
                    )
                token = await self._lock_token(quote.network_id, quote.asset_token_id)
                principal = Decimal(
                    self._transfer_base_units(
                        Decimal(str(quote.amount)),
                        token.decimals,
                    )
                ).scaleb(-token.decimals)
                network_fee = Decimal(
                    self._transfer_base_units(
                        Decimal(str(quote.maximum_network_fee)),
                        network_fee_token.decimals,
                    )
                ).scaleb(-network_fee_token.decimals)
                accounts_by_asset: dict[int, tuple[FinancialAccount, FinancialAccount]] = {}
                for asset_id in {token.id, network_fee_token.id}:
                    wallet_account = await self._get_account(
                        account_type="customer_wallet",
                        wallet_id=quote.wallet_id,
                        network_id=quote.network_id,
                        asset_token_id=asset_id,
                    )
                    reserved_account = await self._get_account(
                        account_type="customer_reserved",
                        wallet_id=quote.wallet_id,
                        network_id=quote.network_id,
                        asset_token_id=asset_id,
                    )
                    if wallet_account is None or reserved_account is None:
                        raise FinancialLedgerConflict(
                            "TRON rejection reservation accounts are missing"
                        )
                    accounts_by_asset[asset_id] = (
                        wallet_account,
                        reserved_account,
                    )
                release_amounts = {token.id: principal}
                release_amounts[network_fee_token.id] = (
                    release_amounts.get(network_fee_token.id, Decimal("0"))
                    + network_fee
                )
                postings: list[tuple[UUID, str, Decimal]] = []
                for asset_id, amount in sorted(
                    release_amounts.items(),
                    key=lambda item: str(item[0]),
                ):
                    wallet_account, reserved_account = accounts_by_asset[asset_id]
                    if await self._account_balance(reserved_account.id) < amount:
                        raise FinancialLedgerConflict(
                            "Reserved TRON funds are missing from the rejection release"
                        )
                    postings.extend(
                        (
                            (reserved_account.id, "debit", amount),
                            (wallet_account.id, "credit", amount),
                        )
                    )
                operation.status = "cancelled"
                await self.session.flush()
                await self.release_fee(
                    operation.id,
                    idempotency_key=self._operation_key(
                        "tron-withdrawal-admin-rejection-fee",
                        quote.id,
                        quote.idempotency_key or "",
                    ),
                )
                await self._post_journal(
                    operation_id=operation.id,
                    journal_type="withdrawal_release",
                    idempotency_key=self._operation_key(
                        "tron-withdrawal-admin-rejection-release",
                        quote.id,
                        quote.idempotency_key or "",
                    ),
                    postings=tuple(postings),
                )
                intent.status = "REJECTED"
                self.session.add(
                    TronWithdrawalAuditEvent(
                        intent_id=intent.id,
                        from_state="RESERVED",
                        to_state="REJECTED",
                        actor=actor[:128],
                        evidence_hash=evidence_hash,
                    )
                )
                await self.session.flush()
        if commit:
            await self.session.commit()

    async def release_failed_tron_withdrawal(
        self,
        *,
        operation_id: UUID,
        evidence_hash: str,
        actor: str,
        actual_fee_sun: int,
    ) -> None:
        financial_execution.assert_financial_execution_allowed(
            "TRON withdrawal release after definitive failure"
        )
        if (
            not re.fullmatch(r"[0-9a-f]{64}", evidence_hash)
            or not actor.strip()
            or isinstance(actual_fee_sun, bool)
            or not isinstance(actual_fee_sun, int)
            or actual_fee_sun < 0
        ):
            raise FinancialLedgerConflict("Definitive failure evidence is invalid")
        async with self.session.begin_nested():
            await self._require_read_committed()
            operation, quote, _ = await self._load_operation(operation_id)
            intent = await self.session.scalar(
                select(TronWithdrawalIntent)
                .where(TronWithdrawalIntent.operation_id == operation.id)
                .with_for_update()
            )
            network_fee_token = (
                await self.session.get(SupportedToken, quote.network_fee_token_id)
                if quote.network_fee_token_id is not None
                else None
            )
            if intent is None or network_fee_token is None:
                raise FinancialLedgerConflict(
                    "TRON withdrawal intent or network-fee identity is missing"
                )
            existing = await self._get_journal(operation.id, "withdrawal_release")
            if existing is not None:
                if intent.status != "FAILED" or operation.status != "failed":
                    raise FinancialLedgerConflict("Existing withdrawal release is inconsistent")
                prior_evidence = await self.session.scalar(
                    select(TronWithdrawalAuditEvent.evidence_hash).where(
                        TronWithdrawalAuditEvent.intent_id == intent.id,
                        TronWithdrawalAuditEvent.from_state == "CONFIRMING",
                        TronWithdrawalAuditEvent.to_state == "FAILED",
                    )
                )
                if prior_evidence != evidence_hash:
                    raise FinancialLedgerConflict(
                        "TRON failure settlement evidence changed after release"
                    )
            else:
                if intent.status != "CONFIRMING" or operation.status not in {
                    "reserved",
                    "uncertain",
                }:
                    raise FinancialLedgerConflict(
                        "Only a definitively failed confirming withdrawal may release funds"
                    )
                token = await self._lock_token(quote.network_id, quote.asset_token_id)
                amount_units = self._transfer_base_units(
                    Decimal(str(quote.amount)),
                    token.decimals,
                )
                amount = Decimal(amount_units).scaleb(-token.decimals)
                maximum_fee = Decimal(
                    self._transfer_base_units(
                        Decimal(str(quote.maximum_network_fee)),
                        network_fee_token.decimals,
                    )
                ).scaleb(-network_fee_token.decimals)
                actual_fee = Decimal(actual_fee_sun).scaleb(-6)
                if actual_fee > maximum_fee:
                    raise FinancialLedgerConflict(
                        "Verified TRON network fee exceeds its reserved ceiling"
                    )
                wallet_account = await self._get_account(
                    account_type="customer_wallet",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=quote.asset_token_id,
                )
                reserved_account = await self._get_account(
                    account_type="customer_reserved",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=quote.asset_token_id,
                )
                fee_wallet_account = await self._get_account(
                    account_type="customer_wallet",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=network_fee_token.id,
                )
                fee_reserved_account = await self._get_account(
                    account_type="customer_reserved",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=network_fee_token.id,
                )
                if (
                    wallet_account is None
                    or reserved_account is None
                    or fee_wallet_account is None
                    or fee_reserved_account is None
                ):
                    raise FinancialLedgerConflict("Withdrawal reservation accounts are missing")
                required_by_asset = {token.id: amount}
                required_by_asset[network_fee_token.id] = (
                    required_by_asset.get(network_fee_token.id, Decimal("0"))
                    + maximum_fee
                )
                reserved_by_asset = {
                    token.id: reserved_account,
                    network_fee_token.id: fee_reserved_account,
                }
                for asset_id, required in required_by_asset.items():
                    if await self._account_balance(
                        reserved_by_asset[asset_id].id
                    ) < required:
                        raise FinancialLedgerConflict(
                            "Reserved principal or TRX network fee is missing"
                        )
                operation.status = "failed"
                await self.session.flush()
                await self.release_fee(
                    operation.id,
                    idempotency_key=self._operation_key(
                        "tron-withdrawal-fee-release",
                        quote.id,
                        quote.idempotency_key or "",
                    ),
                )
                postings: list[tuple[UUID, str, Decimal]] = [
                    (reserved_account.id, "debit", amount),
                    (wallet_account.id, "credit", amount),
                ]
                if actual_fee > 0:
                    expense_account = await self._get_or_create_account(
                        account_type="treasury_network_expense",
                        wallet_id=None,
                        network_id=quote.network_id,
                        asset_token_id=network_fee_token.id,
                        token_locked=True,
                    )
                    postings.extend(
                        (
                            (fee_reserved_account.id, "debit", actual_fee),
                            (expense_account.id, "credit", actual_fee),
                        )
                    )
                unused_fee = maximum_fee - actual_fee
                if unused_fee > 0:
                    postings.extend(
                        (
                            (fee_reserved_account.id, "debit", unused_fee),
                            (fee_wallet_account.id, "credit", unused_fee),
                        )
                    )
                await self._post_journal(
                    operation_id=operation.id,
                    journal_type="withdrawal_release",
                    idempotency_key=self._operation_key(
                        "tron-withdrawal-principal-release",
                        quote.id,
                        quote.idempotency_key or "",
                    ),
                    postings=tuple(postings),
                )
                intent.status = "FAILED"
                self.session.add(
                    TronWithdrawalAuditEvent(
                        intent_id=intent.id,
                        from_state="CONFIRMING",
                        to_state="FAILED",
                        actor=actor[:128],
                        evidence_hash=evidence_hash,
                    )
                )
                await self.session.flush()
        await self.session.commit()

    async def complete_tron_withdrawal(
        self,
        *,
        operation_id: UUID,
        transfer_event: dict[str, object],
    ) -> FinancialJournal:
        financial_execution.assert_financial_execution_allowed(
            "TRON withdrawal settlement"
        )
        async with self.session.begin_nested():
            await self._require_read_committed()
            operation, quote, fee_token = await self._load_operation(operation_id)
            intent = await self.session.scalar(
                select(TronWithdrawalIntent)
                .where(TronWithdrawalIntent.operation_id == operation.id)
                .with_for_update()
            )
            network = await self.session.get(SupportedNetwork, quote.network_id)
            token = await self.session.get(SupportedToken, quote.asset_token_id)
            network_fee_token = (
                await self.session.get(SupportedToken, quote.network_fee_token_id)
                if quote.network_fee_token_id is not None
                else None
            )
            if (
                intent is None
                or network is None
                or token is None
                or network_fee_token is None
            ):
                raise FinancialLedgerConflict("TRON withdrawal settlement identity is missing")
            txid = transfer_event.get("transaction_id")
            block_number = transfer_event.get("block_number")
            solidified_block = transfer_event.get("solidified_block_number")
            raw_amount = transfer_event.get("amount_base_units")
            actual_fee_sun = transfer_event.get("actual_fee_sun")
            confirmations = transfer_event.get("confirmations")
            evidence_hash = transfer_event.get("evidence_hash")
            native_transfer = token.symbol.upper() == "TRX"
            try:
                if native_transfer:
                    validate_mainnet_trx_asset_identity(
                        network_key=network.key,
                        network_family=network.network_family,
                        chain_id=network.chain_id,
                        is_testnet=network.is_testnet,
                        token_symbol=token.symbol.upper(),
                        token_kind=token.kind.value,
                        token_contract_address=token.contract_address,
                        token_decimals=token.decimals,
                    )
                else:
                    validate_mainnet_usdt_asset_identity(
                        network_key=network.key,
                        network_family=network.network_family,
                        chain_id=network.chain_id,
                        is_testnet=network.is_testnet,
                        token_symbol=token.symbol.upper(),
                        token_kind=token.kind.value,
                        token_contract_address=token.contract_address or "",
                        token_decimals=token.decimals,
                    )
            except ValueError as exc:
                raise FinancialLedgerConflict(
                    "TRON withdrawal asset identity is invalid"
                ) from exc
            expected_event_name = "native-transfer" if native_transfer else "Transfer"
            expected_contract = (
                TRON_MAINNET_NATIVE_CONTRACT_MARKER
                if native_transfer
                else TRON_MAINNET_USDT_CONTRACT
            )
            if (
                intent.status != "CONFIRMING"
                or operation.status not in {"reserved", "uncertain"}
                or network.key != TRON_MAINNET_NETWORK_KEY
                or network.network_family != "tron"
                or network.is_testnet
                or not network.is_active
                or not token.is_active
                or transfer_event.get("event_name") != expected_event_name
                or transfer_event.get("network_key") != TRON_MAINNET_NETWORK_KEY
                or transfer_event.get("contract_address") != expected_contract
                or transfer_event.get("status") != "SUCCESS"
                or transfer_event.get("provider_agreement") is not True
                or network.confirmations <= 0
                or isinstance(confirmations, bool)
                or not isinstance(confirmations, int)
                or confirmations < network.confirmations
                or isinstance(block_number, bool)
                or not isinstance(block_number, int)
                or isinstance(solidified_block, bool)
                or not isinstance(solidified_block, int)
                or solidified_block < block_number
                or isinstance(raw_amount, bool)
                or not isinstance(raw_amount, int)
                or raw_amount != self._transfer_base_units(
                    Decimal(str(quote.amount)),
                    token.decimals,
                )
                or isinstance(actual_fee_sun, bool)
                or not isinstance(actual_fee_sun, int)
                or actual_fee_sun < 0
                or quote.maximum_network_fee is None
                or Decimal(actual_fee_sun).scaleb(-TRON_MAINNET_TRX_DECIMALS)
                > Decimal(str(quote.maximum_network_fee))
                or network_fee_token.symbol.upper() != "TRX"
                or network_fee_token.kind != AssetKind.NATIVE
                or network_fee_token.decimals != TRON_MAINNET_TRX_DECIMALS
                or network_fee_token.network_id != network.id
                or not network_fee_token.is_active
                or fee_token.symbol.upper() != _USDT
                or fee_token.decimals != _USDT_DECIMALS
                or fee_token.network_id != network.id
                or (
                    not native_transfer
                    and (
                        fee_token.id != token.id
                        or transfer_event.get("contract_address")
                        != TRON_MAINNET_USDT_CONTRACT
                    )
                )
                or (native_transfer and fee_token.id == token.id)
                or not isinstance(txid, str)
                or not re.fullmatch(r"[0-9a-f]{64}", txid)
                or txid != intent.transaction_id
                or not isinstance(evidence_hash, str)
                or not re.fullmatch(r"[0-9a-f]{64}", evidence_hash)
            ):
                raise FinancialLedgerConflict(
                    "Authoritative TRON transfer confirmation does not match the intent"
                )
            from app.services.tron_wallet import validate_tron_address

            wallet_addresses = list(
                (
                    await self.session.scalars(
                        select(WalletAddress.address)
                        .join(
                            SupportedNetwork,
                            SupportedNetwork.id == WalletAddress.network_id,
                        )
                        .where(
                            WalletAddress.wallet_id == quote.wallet_id,
                            SupportedNetwork.key == TRON_MAINNET_NETWORK_KEY,
                        )
                    )
                ).all()
            )
            try:
                sender_addresses = {
                    validate_tron_address(address) for address in wallet_addresses
                }
            except ValueError as exc:
                raise FinancialLedgerConflict(
                    "Withdrawal wallet has an invalid TRON address"
                ) from exc
            if (
                len(sender_addresses) != 1
                or transfer_event.get("sender_address") != next(iter(sender_addresses), None)
                or transfer_event.get("recipient_address") != quote.recipient_address
            ):
                raise FinancialLedgerConflict(
                    "Confirmed TRON transfer sender or recipient does not match the quote"
                )
            amount_units = self._transfer_base_units(
                Decimal(str(quote.amount)),
                token.decimals,
            )
            amount = Decimal(amount_units).scaleb(-token.decimals)
            maximum_fee = Decimal(
                self._transfer_base_units(
                    Decimal(str(quote.maximum_network_fee)),
                    network_fee_token.decimals,
                )
            ).scaleb(-network_fee_token.decimals)
            actual_fee = Decimal(actual_fee_sun).scaleb(-network_fee_token.decimals)
            reserved_account = await self._get_account(
                account_type="customer_reserved",
                wallet_id=quote.wallet_id,
                network_id=network.id,
                asset_token_id=token.id,
            )
            fee_reserved_account = await self._get_account(
                account_type="customer_reserved",
                wallet_id=quote.wallet_id,
                network_id=network.id,
                asset_token_id=network_fee_token.id,
            )
            fee_wallet_account = await self._get_account(
                account_type="customer_wallet",
                wallet_id=quote.wallet_id,
                network_id=network.id,
                asset_token_id=network_fee_token.id,
            )
            clearing_account = await self._get_or_create_account(
                account_type="withdrawal_clearing",
                wallet_id=None,
                network_id=network.id,
                asset_token_id=token.id,
                token_locked=True,
            )
            required_by_asset = {token.id: amount}
            required_by_asset[network_fee_token.id] = (
                required_by_asset.get(network_fee_token.id, Decimal("0"))
                + maximum_fee
            )
            reserved_by_asset = {
                token.id: reserved_account,
                network_fee_token.id: fee_reserved_account,
            }
            if fee_wallet_account is None or any(
                account is None for account in reserved_by_asset.values()
            ):
                raise FinancialLedgerConflict("Reserved withdrawal accounts are missing")
            for asset_id, required in required_by_asset.items():
                reserved_for_asset = reserved_by_asset[asset_id]
                if reserved_for_asset is None or await self._account_balance(
                    reserved_for_asset.id
                ) < required:
                    raise FinancialLedgerConflict(
                        "Reserved principal or TRX network fee is missing"
                    )
            postings: list[tuple[UUID, str, Decimal]] = [
                (reserved_account.id, "debit", amount),
                (clearing_account.id, "credit", amount),
            ]
            if actual_fee > 0:
                expense_account = await self._get_or_create_account(
                    account_type="treasury_network_expense",
                    wallet_id=None,
                    network_id=network.id,
                    asset_token_id=network_fee_token.id,
                    token_locked=True,
                )
                postings.extend(
                    (
                        (fee_reserved_account.id, "debit", actual_fee),
                        (expense_account.id, "credit", actual_fee),
                    )
                )
            unused_fee = maximum_fee - actual_fee
            if unused_fee > 0:
                postings.extend(
                    (
                        (fee_reserved_account.id, "debit", unused_fee),
                        (fee_wallet_account.id, "credit", unused_fee),
                    )
                )
            journal = await self._post_journal(
                operation_id=operation.id,
                journal_type="withdrawal_settlement",
                idempotency_key=self._operation_key(
                    "tron-withdrawal-settlement",
                    quote.id,
                    quote.idempotency_key or "",
                ),
                postings=tuple(postings),
            )
            operation.status = "succeeded"
            await self.session.flush()
            await self.accrue_fee(
                operation.id,
                idempotency_key=self._operation_key(
                    "tron-withdrawal-fee-accrual",
                    quote.id,
                    quote.idempotency_key or "",
                ),
            )
            intent.status = "COMPLETED"
            self.session.add(
                TronWithdrawalAuditEvent(
                    intent_id=intent.id,
                    from_state="CONFIRMING",
                    to_state="COMPLETED",
                    actor="tron-withdrawal-reconciler",
                    evidence_hash=evidence_hash,
                )
            )
            await self.session.flush()
        await self.session.commit()
        return journal

    async def _existing_internal_transfer_result(
        self,
        *,
        operation: FinancialOperation,
        quote: TransferQuote,
        network: SupportedNetwork,
        token: SupportedToken,
        key: str,
    ) -> InternalTransferResult:
        if operation.recipient_wallet_id is None:
            raise FinancialLedgerConflict("Transfer operation has no recipient wallet")
        sender_account = await self._get_account(
            account_type="customer_wallet",
            wallet_id=quote.wallet_id,
            network_id=quote.network_id,
            asset_token_id=quote.asset_token_id,
        )
        recipient_account = await self._get_account(
            account_type="customer_wallet",
            wallet_id=operation.recipient_wallet_id,
            network_id=quote.network_id,
            asset_token_id=quote.asset_token_id,
        )
        journal = await self._get_journal(operation.id, "internal_transfer")
        amount = Decimal(str(quote.amount))
        fee_amount = Decimal(str(quote.platform_fee_amount))
        if sender_account is None or recipient_account is None or journal is None:
            raise FinancialLedgerConflict(
                "Completed transfer is missing its accounting journal"
            )
        await self._assert_journal(
            journal,
            expected=(
                (sender_account.id, "debit", amount),
                (recipient_account.id, "credit", amount),
            ),
        )
        await self.reserve_fee(
            operation.id,
            idempotency_key=self._operation_key(
                "internal-transfer-reserve",
                quote.id,
                key,
            ),
        )
        await self.accrue_fee(
            operation.id,
            idempotency_key=self._operation_key(
                "internal-transfer-accrue",
                quote.id,
                key,
            ),
        )
        if operation.recipient_user_id is None:
            raise FinancialLedgerConflict("Transfer operation has no recipient identity")
        return InternalTransferResult(
            operation_id=operation.id,
            quote_id=quote.id,
            status="completed",
            recipient_user_id=operation.recipient_user_id,
            amount=amount,
            fee_amount=fee_amount,
            network_key=network.key,
            asset_symbol=token.symbol.upper(),
        )

    async def _account_balance(self, account_id: UUID) -> Decimal:
        balance = await self.session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (FinancialPosting.side == "credit", FinancialPosting.amount),
                            else_=-FinancialPosting.amount,
                        )
                    ),
                    _ZERO,
                )
            )
            .join(
                FinancialJournal,
                FinancialJournal.id == FinancialPosting.journal_id,
            )
            .where(
                FinancialPosting.account_id == account_id,
                FinancialJournal.status == "posted",
            )
        )
        return Decimal(str(balance or 0))

    @staticmethod
    def _transfer_base_units(amount: Decimal, decimals: int) -> int:
        if (
            not amount.is_finite()
            or amount <= 0
            or decimals < 0
            or decimals > 18
        ):
            raise FinancialLedgerConflict("Transfer amount or token precision is invalid")
        scaled = amount.scaleb(decimals)
        if scaled != scaled.to_integral_value():
            raise FinancialLedgerConflict(
                "Transfer amount has unsupported fractional base units"
            )
        return int(scaled)

    async def credit_testnet_deposit(
        self,
        deposit_id: int,
        *,
        settings: Settings,
    ) -> FinancialJournal:
        async with self.session.begin_nested():
            await self._require_read_committed()
            deposit = await self.session.scalar(
                select(Deposit)
                .where(Deposit.id == deposit_id)
                .with_for_update()
            )
            if deposit is None:
                raise LookupError("Testnet deposit was not found")
            transaction = await self.session.scalar(
                select(Transaction)
                .where(Transaction.id == deposit.transaction_id)
                .with_for_update()
            )
            if transaction is None:
                raise FinancialLedgerConflict(
                    "Testnet deposit transaction is missing"
                )
            network = await self.session.scalar(
                select(SupportedNetwork)
                .where(SupportedNetwork.id == transaction.network_id)
                .with_for_update()
            )
            if network is None:
                raise LookupError("Testnet deposit network was not found")
            financial_execution.assert_testnet_execution_allowed(
                settings,
                network_key=network.key,
                network_is_testnet=network.is_testnet,
                chain_id=network.chain_id,
            )
            if (
                transaction.direction != TxDirection.DEPOSIT
                or transaction.network_id != network.id
                or transaction.wallet_id is None
                or transaction.token_id is None
                or transaction.tx_hash is None
                or transaction.block_number is None
                or transaction.block_hash is None
                or transaction.event_index < -1
                or transaction.status != TxStatus.CONFIRMED
                or not network.is_active
                or (
                    network.network_family != "solana"
                    and transaction.confirmations < network.confirmations
                )
            ):
                raise FinancialLedgerConflict(
                    "Testnet deposit lacks a confirmed on-chain identity"
                )
            if network.network_family not in {"evm", "tron", "solana"}:
                raise FinancialLedgerConflict(
                    "This testnet deposit event format is not verified for ledger credit"
                )
            token = await self._lock_token(network.id, transaction.token_id)
            address = await self.session.scalar(
                select(WalletAddress)
                .where(
                    WalletAddress.wallet_id == transaction.wallet_id,
                    WalletAddress.network_id == network.id,
                    WalletAddress.address == transaction.to_address,
                )
                .with_for_update()
            )
            wallet = await self.session.scalar(
                select(Wallet)
                .where(
                    Wallet.id == transaction.wallet_id,
                    Wallet.user_id == transaction.user_id,
                )
                .with_for_update()
            )
            user = (
                await self.session.get(User, transaction.user_id)
                if wallet is not None
                else None
            )
            if (
                address is None
                or wallet is None
                or user is None
                or not wallet.is_active
                or wallet.status != "active"
                or wallet.wallet_type != "custodial"
                or wallet.mode.value != "custodial"
                or user.status != UserStatus.ACTIVE
            ):
                raise FinancialLedgerConflict(
                    "Testnet deposit recipient is not an active owned custodial wallet"
                )
            if wallet.network_id is not None and (
                wallet.network_id != network.id
                or wallet.asset_token_id != token.id
            ):
                raise FinancialLedgerConflict(
                    "Testnet deposit asset does not match the scoped wallet"
                )
            if (
                not token.is_active
                or token.symbol.upper() != transaction.asset_symbol.upper()
                or token.decimals < 0
                or token.decimals > 18
            ):
                raise FinancialLedgerConflict(
                    "Testnet deposit token identity is inactive or mismatched"
                )
            if token.kind == AssetKind.NATIVE:
                if (
                    token.symbol.upper() != network.native_symbol.upper()
                    or deposit.contract_address is not None
                ):
                    raise FinancialLedgerConflict(
                        "Native testnet deposit contract identity is invalid"
                    )
            elif token.kind == AssetKind.ERC20:
                if (
                    network.network_family != "evm"
                    or not token.contract_address
                    or deposit.contract_address is None
                    or token.contract_address.lower()
                    != deposit.contract_address.lower()
                ):
                    raise FinancialLedgerConflict(
                        "Testnet token deposit contract does not match the active registry"
                    )
            elif token.kind == AssetKind.TRC20:
                if (
                    network.network_family != "tron"
                    or network.key not in {"tron_shasta", "tron_mainnet"}
                    or not token.contract_address
                    or deposit.contract_address is None
                    or token.contract_address.lower()
                    != deposit.contract_address.lower()
                    or token.decimals != 6
                ):
                    raise FinancialLedgerConflict(
                        "TRON USDT deposit contract or decimal identity is invalid"
                    )
                if network.key == "tron_shasta":
                    if not network.is_testnet:
                        raise FinancialLedgerConflict(
                            "Shasta USDT deposit is not testnet"
                        )
                elif network.is_testnet:
                    raise FinancialLedgerConflict(
                        "Mainnet USDT deposit cannot be treated as testnet"
                    )
            else:
                raise FinancialLedgerConflict(
                    "This testnet token standard cannot be credited"
                )
            amount = Decimal(str(transaction.amount))
            if (
                not amount.is_finite()
                or amount <= 0
                or amount.scaleb(token.decimals)
                != amount.scaleb(token.decimals).to_integral_value()
                or amount >= Decimal("1e18")
            ):
                raise FinancialLedgerConflict(
                    "Testnet deposit amount is invalid for its token precision"
                )
            existing = await self.session.scalar(
                select(FinancialJournal)
                .where(
                    FinancialJournal.deposit_id == deposit.id,
                    FinancialJournal.journal_type == "deposit",
                )
                .with_for_update()
            )
            wallet_account = await self._get_or_create_account(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=token.id,
                token_locked=True,
            )
            clearing_account = await self._get_or_create_account(
                account_type="deposit_clearing",
                wallet_id=None,
                network_id=network.id,
                asset_token_id=token.id,
                token_locked=True,
            )
            expected = (
                (clearing_account.id, "debit", amount),
                (wallet_account.id, "credit", amount),
            )
            if existing is not None:
                if deposit.ledger_state != "credited":
                    raise FinancialLedgerConflict(
                        "A testnet deposit journal exists without credited state"
                    )
                await self._assert_journal(existing, expected=expected)
                return existing
            if deposit.ledger_state != "pending":
                raise FinancialLedgerConflict(
                    "Only a pending confirmed testnet deposit may be credited"
                )
            journal = await self._post_journal(
                operation_id=None,
                journal_type="deposit",
                idempotency_key=f"testnet-deposit:{deposit.id}",
                postings=expected,
                deposit_id=deposit.id,
            )
            deposit.ledger_state = "credited"
            deposit.credited_at = datetime.now(UTC)
            deposit.credit_error_code = None
            await self.session.flush()
            return journal

    async def reverse_testnet_deposit(
        self,
        deposit_id: int,
        *,
        settings: Settings,
        old_block_hash: str,
        canonical_block_hash: str,
    ) -> FinancialJournal:
        if (
            not re.fullmatch(r"[0-9a-fA-F]{64}", old_block_hash)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", canonical_block_hash)
            or old_block_hash.lower() == canonical_block_hash.lower()
        ):
            raise FinancialLedgerConflict("Testnet reorganization evidence is invalid")
        async with self.session.begin_nested():
            await self._require_read_committed()
            deposit = await self.session.scalar(
                select(Deposit)
                .where(Deposit.id == deposit_id)
                .with_for_update()
            )
            if deposit is None:
                raise LookupError("Testnet deposit was not found")
            transaction = await self.session.scalar(
                select(Transaction)
                .where(Transaction.id == deposit.transaction_id)
                .with_for_update()
            )
            if transaction is None:
                raise FinancialLedgerConflict(
                    "Reorganized testnet deposit transaction is missing"
                )
            network = await self.session.get(SupportedNetwork, transaction.network_id)
            if network is None:
                raise LookupError("Testnet deposit network was not found")
            financial_execution.assert_testnet_execution_allowed(
                settings,
                network_key=network.key,
                network_is_testnet=network.is_testnet,
                chain_id=network.chain_id,
            )
            if (
                not network.is_active
                or not network.is_testnet
                or network.network_family not in {"evm", "tron", "solana"}
                or transaction.direction != TxDirection.DEPOSIT
                or transaction.network_id != network.id
                or transaction.block_hash is None
                or transaction.block_hash.lower() != old_block_hash.lower()
                or deposit.ledger_state not in {"credited", "reversed"}
            ):
                raise FinancialLedgerConflict(
                    "Only the matching credited testnet deposit can be reversed"
                )
            original = await self.session.scalar(
                select(FinancialJournal)
                .where(
                    FinancialJournal.deposit_id == deposit.id,
                    FinancialJournal.journal_type == "deposit",
                )
                .with_for_update()
            )
            if original is None:
                raise FinancialLedgerConflict(
                    "Credited testnet deposit has no original ledger journal"
                )
            original_postings = await self._journal_postings(original.id)
            if len(original_postings) != 2:
                raise FinancialLedgerConflict(
                    "Testnet deposit journal cannot be safely reversed"
                )
            inverse = tuple(
                (
                    posting.account_id,
                    "credit" if posting.side == "debit" else "debit",
                    Decimal(posting.amount),
                )
                for posting in original_postings
            )
            existing = await self.session.scalar(
                select(FinancialJournal)
                .where(
                    FinancialJournal.deposit_id == deposit.id,
                    FinancialJournal.journal_type == "deposit_reversal",
                )
                .with_for_update()
            )
            if existing is not None:
                if deposit.ledger_state != "reversed":
                    raise FinancialLedgerConflict(
                        "A testnet reversal journal exists without reversed state"
                    )
                await self._assert_journal(existing, expected=inverse)
                return existing
            if deposit.ledger_state != "credited":
                raise FinancialLedgerConflict(
                    "Testnet deposit is not in a reversible credited state"
                )
            journal = await self._post_journal(
                operation_id=None,
                journal_type="deposit_reversal",
                idempotency_key=f"testnet-deposit-reversal:{deposit.id}",
                postings=inverse,
                reversal_of_id=original.id,
                deposit_id=deposit.id,
            )
            deposit.ledger_state = "reversed"
            deposit.reversed_at = datetime.now(UTC)
            deposit.credit_error_code = "reorg_detected"
            transaction.status = TxStatus.FAILED
            transaction.error_message = "Deposit block was removed by a testnet reorganization"
            await self.session.flush()
            return journal

    async def credit_ethereum_mainnet_deposit(
        self,
        deposit_id: int,
        *,
        settings: Settings,
    ) -> FinancialJournal:
        return await self.credit_evm_mainnet_deposit(
            deposit_id,
            settings=settings,
            network_key="ethereum_mainnet",
        )

    async def credit_solana_mainnet_deposit(
        self,
        deposit_id: int,
        *,
        settings: Settings,
    ) -> FinancialJournal:
        return await self.credit_evm_mainnet_deposit(
            deposit_id,
            settings=settings,
            network_key=SOLANA_MAINNET_NETWORK_KEY,
        )

    @staticmethod
    def _is_solana_signature(value: object) -> bool:
        if not isinstance(value, str) or not value:
            return False
        try:
            decoded = base58.b58decode(value)
        except ValueError:
            return False
        return (
            len(decoded) == 64
            and base58.b58encode(decoded).decode("ascii") == value
        )

    async def credit_evm_mainnet_deposit(
        self,
        deposit_id: int,
        *,
        settings: Settings,
        network_key: str,
    ) -> FinancialJournal:
        is_solana = network_key == SOLANA_MAINNET_NETWORK_KEY
        if not is_solana and evm_mainnet_identity(network_key) is None:
            raise FinancialLedgerConflict("Unsupported Mainnet network")
        financial_execution.assert_financial_execution_allowed(
            "Solana Mainnet deposit ledger credit"
            if is_solana
            else "EVM Mainnet deposit ledger credit"
        )
        async with self.session.begin_nested():
            await self._require_read_committed()
            deposit = await self.session.scalar(
                select(Deposit)
                .where(Deposit.id == deposit_id)
                .with_for_update()
            )
            if deposit is None:
                raise LookupError("EVM Mainnet deposit was not found")
            transaction = await self.session.scalar(
                select(Transaction)
                .where(Transaction.id == deposit.transaction_id)
                .with_for_update()
            )
            if transaction is None:
                raise FinancialLedgerConflict(
                    "EVM Mainnet deposit transaction is missing"
                )
            network = await self.session.scalar(
                select(SupportedNetwork)
                .where(SupportedNetwork.id == transaction.network_id)
                .with_for_update()
            )
            if network is None:
                raise LookupError("Mainnet deposit network was not found")
            if (
                network.key != network_key
                or not (
                    is_solana_mainnet_network(network)
                    if is_solana
                    else is_evm_mainnet_network(network)
                )
                or not network.is_active
                or network.confirmations <= 0
                or transaction.direction != TxDirection.DEPOSIT
                or transaction.status != TxStatus.CONFIRMED
                or transaction.network_id != network.id
                or transaction.wallet_id is None
                or transaction.token_id is None
                or transaction.tx_hash is None
                or transaction.block_number is None
                or transaction.block_hash is None
                or transaction.event_index < -1
                or transaction.confirmations < network.confirmations
                or not (
                    (
                        isinstance(transaction.tx_hash, str)
                        and transaction.tx_hash.startswith("0x")
                        and re.fullmatch(
                            r"0x[0-9a-fA-F]{64}",
                            transaction.tx_hash,
                        )
                    )
                    if not is_solana
                    else self._is_solana_signature(transaction.tx_hash)
                )
                or not re.fullmatch(r"[0-9a-fA-F]{64}", transaction.block_hash)
            ):
                raise FinancialLedgerConflict(
                    "Mainnet deposit lacks a confirmed chain identity"
                )

            token = await self._lock_token(network.id, transaction.token_id)
            address = await self.session.scalar(
                select(WalletAddress)
                .where(
                    WalletAddress.wallet_id == transaction.wallet_id,
                    WalletAddress.network_id == network.id,
                    WalletAddress.address == transaction.to_address,
                )
                .with_for_update()
            )
            wallet = await self.session.scalar(
                select(Wallet)
                .where(
                    Wallet.id == transaction.wallet_id,
                    Wallet.user_id == transaction.user_id,
                )
                .with_for_update()
            )
            user = (
                await self.session.get(User, transaction.user_id)
                if wallet is not None
                else None
            )
            if (
                address is None
                or wallet is None
                or user is None
                or not wallet.is_active
                or wallet.status != "active"
                or wallet.wallet_type != "custodial"
                or wallet.mode.value != "custodial"
                or user.status != UserStatus.ACTIVE
            ):
                raise FinancialLedgerConflict(
                    "Mainnet deposit recipient is not an active owned custodial wallet"
                )
            if wallet.network_id is not None and (
                wallet.network_id != network.id
                or wallet.asset_token_id != token.id
            ):
                raise FinancialLedgerConflict(
                    "Mainnet deposit asset does not match the scoped wallet"
                )
            if (
                not token.is_active
                or token.symbol.upper() != transaction.asset_symbol.upper()
                or token.decimals < 0
                or token.decimals > 18
            ):
                raise FinancialLedgerConflict(
                    "Mainnet deposit token identity is inactive or mismatched"
                )
            if is_solana and (
                token.symbol.upper() != "USDT" or token.kind == AssetKind.NATIVE
            ):
                raise FinancialLedgerConflict(
                    "Only USDT deposits can be credited to customer wallets"
                )
            if token.kind == AssetKind.NATIVE:
                if (
                    token.symbol.upper() != network.native_symbol.upper()
                    or deposit.contract_address is not None
                ):
                    raise FinancialLedgerConflict(
                        "EVM Mainnet native deposit identity is invalid"
                    )
                if is_solana and not asset_route_matches(
                    asset_route_for(network_key, token.symbol, settings),
                    kind=token.kind,
                    contract_address=None,
                    decimals=token.decimals,
                ):
                    raise FinancialLedgerConflict(
                        "Solana Mainnet native route is not production-ready"
                    )
            elif token.kind == AssetKind.ERC20:
                if is_solana:
                    raise FinancialLedgerConflict(
                        "Solana Mainnet deposits require SPL token identity"
                    )
                network_identity = evm_mainnet_identity(network.key)
                if network_identity is None:
                    raise FinancialLedgerConflict("Unsupported EVM Mainnet network")
                registered = {
                    asset.symbol.upper(): asset
                    for asset in assets_for_network(network_identity[0], settings)
                }.get(token.symbol.upper())
                if (
                    registered is None
                    or registered.kind != "token"
                    or not registered.contract_or_mint
                    or not token.contract_address
                    or deposit.contract_address is None
                    or registered.contract_or_mint.lower()
                    != token.contract_address.lower()
                    or token.contract_address.lower()
                    != deposit.contract_address.lower()
                    or token.decimals != registered.decimals
                ):
                    raise FinancialLedgerConflict(
                        "EVM Mainnet token deposit does not match "
                        "the configured asset registry"
                    )
            elif token.kind == AssetKind.SPL and is_solana:
                registered = {
                    asset.symbol.upper(): asset
                    for asset in assets_for_network(network.key, settings)
                }.get(token.symbol.upper())
                if (
                    registered is None
                    or not registered.production_ready
                    or registered.kind != "token"
                    or not registered.contract_or_mint
                    or not token.contract_address
                    or deposit.contract_address != token.contract_address
                    or registered.contract_or_mint != token.contract_address
                    or token.decimals != registered.decimals
                ):
                    raise FinancialLedgerConflict(
                        "Solana Mainnet SPL deposit does not match "
                        "the configured asset registry"
                    )
            else:
                raise FinancialLedgerConflict(
                    "Mainnet deposit token standard is unsupported"
                )

            amount = Decimal(str(transaction.amount))
            if (
                not amount.is_finite()
                or amount <= 0
                or amount.scaleb(token.decimals)
                != amount.scaleb(token.decimals).to_integral_value()
                or amount >= Decimal("1e18")
            ):
                raise FinancialLedgerConflict(
                    "Mainnet deposit amount is invalid for its token precision"
                )
            existing = await self.session.scalar(
                select(FinancialJournal)
                .where(
                    FinancialJournal.deposit_id == deposit.id,
                    FinancialJournal.journal_type == "deposit",
                )
                .with_for_update()
            )
            wallet_account = await self._get_or_create_account(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network.id,
                asset_token_id=token.id,
                token_locked=True,
            )
            clearing_account = await self._get_or_create_account(
                account_type="deposit_clearing",
                wallet_id=None,
                network_id=network.id,
                asset_token_id=token.id,
                token_locked=True,
            )
            expected = (
                (clearing_account.id, "debit", amount),
                (wallet_account.id, "credit", amount),
            )
            if existing is not None:
                if deposit.ledger_state != "credited":
                    raise FinancialLedgerConflict(
                        "A Mainnet deposit journal exists without credited state"
                    )
                await self._assert_journal(existing, expected=expected)
                return existing
            if deposit.ledger_state != "pending":
                raise FinancialLedgerConflict(
                    "Only a pending confirmed Mainnet deposit may be credited"
                )
            journal = await self._post_journal(
                operation_id=None,
                journal_type="deposit",
                idempotency_key=(
                    f"ethereum-mainnet-deposit:{deposit.id}"
                    if network.key == "ethereum_mainnet"
                    else f"{network.key}-deposit:{deposit.id}"
                ),
                postings=expected,
                deposit_id=deposit.id,
            )
            deposit.ledger_state = "credited"
            deposit.credited_at = datetime.now(UTC)
            deposit.credit_error_code = None
            await self.session.flush()
            return journal

    async def reverse_ethereum_mainnet_deposit(
        self,
        deposit_id: int,
        *,
        old_block_hash: str,
        canonical_block_hash: str,
    ) -> FinancialJournal:
        return await self.reverse_evm_mainnet_deposit(
            deposit_id,
            old_block_hash=old_block_hash,
            canonical_block_hash=canonical_block_hash,
            network_key="ethereum_mainnet",
        )

    async def reverse_solana_mainnet_deposit(
        self,
        deposit_id: int,
        *,
        old_block_hash: str,
        canonical_block_hash: str,
    ) -> FinancialJournal:
        return await self.reverse_evm_mainnet_deposit(
            deposit_id,
            old_block_hash=old_block_hash,
            canonical_block_hash=canonical_block_hash,
            network_key=SOLANA_MAINNET_NETWORK_KEY,
        )

    async def reverse_evm_mainnet_deposit(
        self,
        deposit_id: int,
        *,
        old_block_hash: str,
        canonical_block_hash: str,
        network_key: str,
    ) -> FinancialJournal:
        is_solana = network_key == SOLANA_MAINNET_NETWORK_KEY
        if not is_solana and evm_mainnet_identity(network_key) is None:
            raise FinancialLedgerConflict("Unsupported Mainnet network")
        if (
            not re.fullmatch(r"[0-9a-fA-F]{64}", old_block_hash)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", canonical_block_hash)
            or old_block_hash.lower() == canonical_block_hash.lower()
        ):
            raise FinancialLedgerConflict(
                "EVM Mainnet reorganization evidence is invalid"
            )
        async with self.session.begin_nested():
            await self._require_read_committed()
            deposit = await self.session.scalar(
                select(Deposit)
                .where(Deposit.id == deposit_id)
                .with_for_update()
            )
            if deposit is None:
                raise LookupError("EVM Mainnet deposit was not found")
            transaction = await self.session.scalar(
                select(Transaction)
                .where(Transaction.id == deposit.transaction_id)
                .with_for_update()
            )
            if transaction is None:
                raise FinancialLedgerConflict(
                    "Reorganized EVM Mainnet deposit transaction is missing"
                )
            network = await self.session.get(
                SupportedNetwork,
                transaction.network_id,
            )
            if network is None:
                raise LookupError("Mainnet deposit network was not found")
            if (
                network.key != network_key
                or not (
                    is_solana_mainnet_network(network)
                    if is_solana
                    else is_evm_mainnet_network(network)
                )
                or not network.is_active
                or transaction.direction != TxDirection.DEPOSIT
                or transaction.network_id != network.id
                or transaction.block_hash is None
                or transaction.block_hash.lower() != old_block_hash.lower()
                or deposit.ledger_state
                not in {"credited", "review_required", "reversed"}
            ):
                raise FinancialLedgerConflict(
                    "Only the matching credited Mainnet deposit can be reversed"
                )
            original = await self.session.scalar(
                select(FinancialJournal)
                .where(
                    FinancialJournal.deposit_id == deposit.id,
                    FinancialJournal.journal_type == "deposit",
                )
                .with_for_update()
            )
            if original is None:
                raise FinancialLedgerConflict(
                    "Credited Mainnet deposit has no original ledger journal"
                )
            original_postings = await self._journal_postings(original.id)
            if len(original_postings) != 2:
                raise FinancialLedgerConflict(
                    "Mainnet deposit journal cannot be safely reversed"
                )
            inverse = tuple(
                (
                    posting.account_id,
                    "credit" if posting.side == "debit" else "debit",
                    Decimal(posting.amount),
                )
                for posting in original_postings
            )
            existing = await self.session.scalar(
                select(FinancialJournal)
                .where(
                    FinancialJournal.deposit_id == deposit.id,
                    FinancialJournal.journal_type == "deposit_reversal",
                )
                .with_for_update()
            )
            if existing is not None:
                if deposit.ledger_state != "reversed":
                    raise FinancialLedgerConflict(
                        "A Mainnet reversal journal exists without reversed state"
                    )
                await self._assert_journal(existing, expected=inverse)
                return existing
            if deposit.ledger_state not in {"credited", "review_required"}:
                raise FinancialLedgerConflict(
                    "Mainnet deposit is not in a reversible credited state"
                )
            debit_account_ids = {
                posting.account_id
                for posting in original_postings
                if posting.side == "credit"
            }
            locked_accounts = list(
                await self.session.scalars(
                    select(FinancialAccount)
                    .where(FinancialAccount.id.in_(debit_account_ids))
                    .order_by(FinancialAccount.id)
                    .with_for_update()
                )
            )
            account_ids = {account.id for account in locked_accounts}
            if account_ids != debit_account_ids:
                raise FinancialLedgerConflict(
                    "Mainnet deposit wallet account is missing"
                )
            for posting in original_postings:
                if posting.side == "credit" and await self._account_balance(
                    posting.account_id
                ) < Decimal(posting.amount):
                    raise FinancialLedgerConflict(
                        "Mainnet deposit funds are not available for safe reorg reversal"
                    )
            if deposit.ledger_state == "review_required":
                deposit.ledger_state = "credited"
                await self.session.flush([deposit])
            journal = await self._post_journal(
                operation_id=None,
                journal_type="deposit_reversal",
                idempotency_key=(
                    f"ethereum-mainnet-deposit-reversal:{deposit.id}"
                    if network.key == "ethereum_mainnet"
                    else f"{network.key}-deposit-reversal:{deposit.id}"
                ),
                postings=inverse,
                reversal_of_id=original.id,
                deposit_id=deposit.id,
            )
            deposit.ledger_state = "reversed"
            deposit.reversed_at = datetime.now(UTC)
            deposit.credit_error_code = "reorg_detected"
            transaction.status = TxStatus.FAILED
            transaction.error_message = (
                "Deposit block was removed by a Mainnet reorganization"
            )
            await self.session.flush()
            return journal

    async def credit_tron_deposit(self, observation_id: UUID) -> FinancialJournal:
        financial_execution.assert_financial_execution_allowed(
            "TRON deposit ledger credit"
        )
        async with self.session.begin_nested():
            await self._require_read_committed()
            source = await self.session.execute(
                select(
                    TronDepositObservation.network_id,
                    TronDepositObservation.token_id,
                    TronDepositObservation.wallet_address_id,
                ).where(TronDepositObservation.id == observation_id)
            )
            source_row = source.one_or_none()
            if source_row is None:
                raise LookupError("TRON deposit observation was not found")
            network_id, token_id, wallet_address_id = source_row
            token = await self._lock_token(network_id, token_id)
            address = await self.session.scalar(
                select(WalletAddress)
                .where(WalletAddress.id == wallet_address_id)
                .with_for_update()
            )
            if address is None or address.network_id != network_id:
                raise FinancialLedgerConflict(
                    "TRON deposit is not bound to a wallet address on its observed network"
                )
            wallet = await self.session.scalar(
                select(Wallet).where(Wallet.id == address.wallet_id).with_for_update()
            )
            if (
                wallet is None
                or not wallet.is_active
                or wallet.status != "active"
            ):
                raise FinancialLedgerConflict(
                    "TRON deposit cannot credit an inactive or archived wallet"
                )
            user = await self.session.get(User, wallet.user_id)
            if user is None or user.status != UserStatus.ACTIVE:
                raise FinancialLedgerConflict(
                    "TRON deposit cannot credit a wallet owned by an inactive user"
                )
            observation = await self.session.scalar(
                select(TronDepositObservation)
                .where(TronDepositObservation.id == observation_id)
                .with_for_update()
            )
            if (
                observation is None
                or observation.network_id != network_id
                or observation.token_id != token_id
                or observation.wallet_address_id != wallet_address_id
            ):
                raise FinancialLedgerConflict(
                    "TRON deposit identity changed while being locked"
                )
            network = await self.session.get(SupportedNetwork, network_id)
            if network is None:
                raise LookupError("TRON Mainnet network identity was not found")
            token_decimals = _validate_tron_deposit_asset(
                network,
                token,
                observation,
            )
            if address.address != observation.recipient_address:
                raise FinancialLedgerConflict(
                    "TRON deposit recipient does not match the registered wallet"
                )
            if (
                observation.state not in {"CREDIT_PENDING", "CREDITED"}
                or (
                    observation.state == "CREDIT_PENDING"
                    and (
                        network.confirmations < 1
                        or observation.confirmations < network.confirmations
                    )
                )
                or not observation.provider_agreement
                or observation.evidence_hash is None
                or observation.confirmed_at is None
                or observation.solidified_block_number is None
                or observation.solidified_block_number < observation.block_number
            ):
                raise FinancialLedgerConflict(
                    "TRON deposit credit requires matching solidified-provider confirmation"
                )

            amount_base_units = Decimal(str(observation.amount_base_units))
            if (
                amount_base_units <= 0
                or amount_base_units != amount_base_units.to_integral_value()
            ):
                raise FinancialLedgerConflict("TRON deposit base-unit amount is invalid")
            amount = amount_base_units.scaleb(-token_decimals)
            if amount >= Decimal("1e18"):
                raise FinancialLedgerConflict(
                    "TRON deposit exceeds the supported financial journal precision"
                )

            existing = await self.session.scalar(
                select(FinancialJournal)
                .where(
                    FinancialJournal.deposit_observation_id == observation.id,
                    FinancialJournal.journal_type == "deposit",
                )
                .with_for_update()
            )
            wallet_account = await self._get_or_create_account(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network_id,
                asset_token_id=token_id,
                token_locked=True,
            )
            clearing_account = await self._get_or_create_account(
                account_type="deposit_clearing",
                wallet_id=None,
                network_id=network_id,
                asset_token_id=token_id,
                token_locked=True,
            )
            expected_postings = (
                (clearing_account.id, "debit", amount),
                (wallet_account.id, "credit", amount),
            )
            if existing is not None:
                if observation.state != "CREDITED":
                    raise FinancialLedgerConflict(
                        "A deposit journal exists without its credited observation state"
                    )
                await self._assert_journal(existing, expected=expected_postings)
                return existing
            if observation.state != "CREDIT_PENDING":
                raise FinancialLedgerConflict(
                    "Only a confirmed TRON deposit in CREDIT_PENDING can be credited"
                )

            journal = await self._post_journal(
                operation_id=None,
                journal_type="deposit",
                idempotency_key=_tron_deposit_idempotency_key(observation),
                postings=expected_postings,
                deposit_observation_id=observation.id,
            )
            confirmation_audit = await self.session.scalar(
                select(TronDepositAuditEvent)
                .where(
                    TronDepositAuditEvent.observation_id == observation.id,
                    TronDepositAuditEvent.to_state == "CONFIRMED",
                )
                .order_by(TronDepositAuditEvent.created_at.desc())
                .limit(1)
            )
            if confirmation_audit is None:
                raise FinancialLedgerConflict(
                    "TRON deposit confirmation audit evidence is missing"
                )
            self.session.add(
                TronDepositAuditEvent(
                    observation_id=observation.id,
                    from_state="CREDIT_PENDING",
                    to_state="CREDITED",
                    actor="financial-ledger",
                    evidence_hash=observation.evidence_hash,
                    primary_provider_id=confirmation_audit.primary_provider_id,
                    secondary_provider_id=confirmation_audit.secondary_provider_id,
                )
            )
            await self.session.flush()
            observation.state = "CREDITED"
            observation.credited_at = datetime.now(UTC)
            await self.session.flush()
            return journal

    async def reverse_tron_deposit(
        self,
        observation_id: UUID,
        *,
        reorg_evidence_hash: str | None = None,
    ) -> FinancialJournal | None:
        financial_execution.assert_financial_execution_allowed(
            "TRON deposit reorganization reversal"
        )
        async with self.session.begin_nested():
            await self._require_read_committed()
            source = await self.session.execute(
                select(
                    TronDepositObservation.network_id,
                    TronDepositObservation.token_id,
                    TronDepositObservation.wallet_address_id,
                ).where(TronDepositObservation.id == observation_id)
            )
            source_row = source.one_or_none()
            if source_row is None:
                raise LookupError("TRON deposit observation was not found")
            network_id, token_id, wallet_address_id = source_row
            token = await self._lock_token(network_id, token_id)
            address = await self.session.scalar(
                select(WalletAddress)
                .where(WalletAddress.id == wallet_address_id)
                .with_for_update()
            )
            if address is None or address.network_id != network_id:
                raise FinancialLedgerConflict(
                    "TRON reorg observation has no matching wallet address"
                )
            wallet = await self.session.scalar(
                select(Wallet).where(Wallet.id == address.wallet_id).with_for_update()
            )
            if wallet is None:
                raise FinancialLedgerConflict("TRON reorg wallet is missing")
            observation = await self.session.scalar(
                select(TronDepositObservation)
                .where(TronDepositObservation.id == observation_id)
                .with_for_update()
            )
            if (
                observation is None
                or observation.network_id != network_id
                or observation.token_id != token_id
                or observation.wallet_address_id != wallet_address_id
                or observation.recipient_address != address.address
            ):
                raise FinancialLedgerConflict("TRON reorg observation identity changed")
            network = await self.session.get(SupportedNetwork, network_id)
            if network is None:
                raise LookupError("TRON Mainnet network identity was not found")
            token_decimals = _validate_tron_deposit_asset(
                network,
                token,
                observation,
            )
            if observation.state == "REVERSED":
                return await self.session.scalar(
                    select(FinancialJournal).where(
                        FinancialJournal.deposit_observation_id == observation.id,
                        FinancialJournal.journal_type == "deposit_reversal",
                    )
                )
            if observation.reorg_detected_at is None:
                raise FinancialLedgerConflict(
                    "TRON deposit reversal requires recorded reorganization evidence"
                )
            previous_state = observation.state
            if reorg_evidence_hash is not None:
                if (
                    observation.state != "REORG_DETECTED"
                    or not re.fullmatch(r"[0-9a-f]{64}", reorg_evidence_hash)
                    or observation.evidence_hash != reorg_evidence_hash
                ):
                    raise FinancialLedgerConflict(
                    "TRON automatic reversal evidence does not match the recorded "
                    "reorganization"
                )
                latest_review = await self.session.scalar(
                    select(TronDepositAuditEvent)
                    .where(
                        TronDepositAuditEvent.observation_id == observation.id,
                        TronDepositAuditEvent.to_state == "REORG_DETECTED",
                        TronDepositAuditEvent.actor == "tron-mainnet-observer",
                        TronDepositAuditEvent.evidence_hash == reorg_evidence_hash,
                        TronDepositAuditEvent.primary_provider_id.is_not(None),
                        TronDepositAuditEvent.secondary_provider_id.is_not(None),
                        TronDepositAuditEvent.primary_provider_id
                        != TronDepositAuditEvent.secondary_provider_id,
                    )
                    .order_by(TronDepositAuditEvent.created_at.desc())
                    .limit(1)
                )
                if latest_review is None:
                    raise FinancialLedgerConflict(
                        "TRON automatic reversal requires independent provider evidence"
                    )
            else:
                if observation.state != "MANUALLY_REVIEWED":
                    raise FinancialLedgerConflict(
                        "TRON deposit reorganization requires completed manual review"
                    )
                reviewer_count = await self.session.scalar(
                    select(func.count(func.distinct(TronDepositAuditEvent.actor))).where(
                        TronDepositAuditEvent.observation_id == observation.id,
                        TronDepositAuditEvent.to_state == "MANUALLY_REVIEWED",
                        TronDepositAuditEvent.actor.notin_(
                            ("tron-mainnet-observer", "financial-ledger")
                        ),
                    )
                )
                if reviewer_count is None or reviewer_count < 2:
                    raise FinancialLedgerConflict(
                        "TRON deposit reversal requires two distinct manual reviewers"
                    )
                latest_review = await self.session.scalar(
                    select(TronDepositAuditEvent)
                    .where(
                        TronDepositAuditEvent.observation_id == observation.id,
                        TronDepositAuditEvent.to_state == "MANUALLY_REVIEWED",
                    )
                    .order_by(TronDepositAuditEvent.created_at.desc())
                    .limit(1)
                )
            original = await self.session.scalar(
                select(FinancialJournal)
                .where(
                    FinancialJournal.deposit_observation_id == observation.id,
                    FinancialJournal.journal_type == "deposit",
                )
                .with_for_update()
            )
            if latest_review is None:
                raise FinancialLedgerConflict("TRON deposit reorganization audit is missing")
            if original is None:
                observation.state = "REVERSED"
                observation.reversed_at = datetime.now(UTC)
                self.session.add(
                    TronDepositAuditEvent(
                        observation_id=observation.id,
                        from_state=previous_state,
                        to_state="REVERSED",
                        actor="financial-ledger",
                        evidence_hash=observation.evidence_hash
                        or latest_review.evidence_hash,
                        primary_provider_id=latest_review.primary_provider_id,
                        secondary_provider_id=latest_review.secondary_provider_id,
                    )
                )
                await self.session.flush()
                return None
            if original.status != "posted":
                raise FinancialLedgerConflict(
                    "TRON deposit reversal requires a posted original credit journal"
                )

            amount_base_units = Decimal(str(observation.amount_base_units))
            if (
                amount_base_units <= 0
                or amount_base_units != amount_base_units.to_integral_value()
            ):
                raise FinancialLedgerConflict("TRON deposit base-unit amount is invalid")
            amount = amount_base_units.scaleb(-token_decimals)
            if amount >= Decimal("1e18"):
                raise FinancialLedgerConflict(
                    "TRON deposit exceeds the supported financial journal precision"
                )
            wallet_account = await self._get_account(
                account_type="customer_wallet",
                wallet_id=wallet.id,
                network_id=network_id,
                asset_token_id=token_id,
            )
            clearing_account = await self._get_account(
                account_type="deposit_clearing",
                wallet_id=None,
                network_id=network_id,
                asset_token_id=token_id,
            )
            if wallet_account is None or clearing_account is None:
                raise FinancialLedgerConflict(
                    "TRON deposit reversal accounts are missing"
                )
            wallet_balance = await self.session.scalar(
                select(
                    func.coalesce(
                        func.sum(
                            case(
                                (FinancialPosting.side == "credit", FinancialPosting.amount),
                                else_=-FinancialPosting.amount,
                            )
                        ),
                        _ZERO,
                    )
                )
                .join(
                    FinancialJournal,
                    FinancialJournal.id == FinancialPosting.journal_id,
                )
                .where(
                    FinancialPosting.account_id == wallet_account.id,
                    FinancialJournal.status == "posted",
                )
            )
            if Decimal(str(wallet_balance or _ZERO)) < amount:
                raise FinancialLedgerConflict(
                    "TRON deposit funds have been spent; manual reconciliation is required"
                )
            reversal = await self._post_journal(
                operation_id=None,
                journal_type="deposit_reversal",
                idempotency_key=_tron_deposit_idempotency_key(
                    observation,
                    reversal=True,
                ),
                postings=(
                    (wallet_account.id, "debit", amount),
                    (clearing_account.id, "credit", amount),
                ),
                reversal_of_id=original.id,
                deposit_observation_id=observation.id,
            )
            observation.state = "REVERSED"
            observation.reversed_at = datetime.now(UTC)
            self.session.add(
                TronDepositAuditEvent(
                    observation_id=observation.id,
                    from_state=previous_state,
                    to_state="REVERSED",
                    actor="financial-ledger",
                    evidence_hash=observation.evidence_hash or latest_review.evidence_hash,
                    primary_provider_id=latest_review.primary_provider_id,
                    secondary_provider_id=latest_review.secondary_provider_id,
                )
            )
            await self.session.flush()
            return reversal

    async def register_bingx_payout_destination(
        self,
        *,
        address: str,
        verification_evidence_hash: str,
        verified_by: str,
        idempotency_key: str,
    ) -> BingxPayoutDestinationVersion:
        del address, verification_evidence_hash, verified_by, idempotency_key
        raise FinancialLedgerConflict(
            "Direct destination activation is disabled; use the two-administrator approval workflow"
        )

    async def queue_fee_payout(
        self,
        fee_assessment_id: UUID,
    ) -> FeePayout:
        assessment_ref = await self.session.scalar(
            select(FeeAssessment.operation_id).where(
                FeeAssessment.id == fee_assessment_id
            )
        )
        if assessment_ref is None:
            raise LookupError("Fee assessment was not found")
        key = f"fee-payout:{fee_assessment_id}"

        try:
            async with self.session.begin_nested():
                await self._require_read_committed()
                operation, quote, fee_token = await self._load_operation(
                    assessment_ref,
                    lock=True,
                )
                assessment = await self._get_assessment(operation.id, lock=True)
                if assessment is None or assessment.id != fee_assessment_id:
                    raise FinancialLedgerConflict(
                        "Fee assessment does not match the originating operation"
                    )
                existing = await self.session.scalar(
                    select(FeePayout)
                    .where(FeePayout.fee_assessment_id == fee_assessment_id)
                    .with_for_update()
                )
                if existing is not None:
                    if (
                        existing.idempotency_key != key
                        or existing.amount_base_units != _USDT_BASE_UNITS
                        or existing.fee_policy_version != quote.policy_version
                        or existing.intent_fingerprint is None
                    ):
                        raise FinancialLedgerConflict(
                            "Existing payout does not match its fee assessment"
                        )
                    return existing
                if operation.status != "succeeded" or assessment.status != "accrued":
                    raise FinancialLedgerConflict(
                        "Payout requires an accrued fee for a succeeded operation"
                    )
                self._validate_quote(quote, fee_token)
                self._validate_assessment(assessment, quote)

                network = await self.session.scalar(
                    select(SupportedNetwork)
                    .where(SupportedNetwork.key == TRON_MAINNET_NETWORK_KEY)
                    .with_for_update()
                )
                if network is None:
                    raise FeePayoutDestinationUnavailable(
                        "TRON Mainnet metadata is not provisioned"
                    )
                if network.is_active:
                    raise FeePayoutDestinationUnavailable(
                        "TRON Mainnet must remain inactive for fee payout accounting"
                    )
                destination_ref = await self.session.scalar(
                    select(BingxPayoutDestinationVersion)
                    .join(
                        SupportedToken,
                        SupportedToken.id
                        == BingxPayoutDestinationVersion.asset_token_id,
                    )
                    .where(
                        BingxPayoutDestinationVersion.network_id == network.id,
                        BingxPayoutDestinationVersion.status == "active",
                        SupportedToken.network_id == network.id,
                        SupportedToken.symbol == _USDT,
                        SupportedToken.decimals == _USDT_DECIMALS,
                        SupportedToken.kind == AssetKind.TRC20,
                    )
                )
                if destination_ref is None:
                    raise FeePayoutDestinationUnavailable(
                        "No approved active BingX Mainnet payout destination is configured"
                    )
                destination_token = await self._lock_token(
                    destination_ref.network_id,
                    destination_ref.asset_token_id,
                )
                destination = await self.session.scalar(
                    select(BingxPayoutDestinationVersion)
                    .where(
                        BingxPayoutDestinationVersion.id == destination_ref.id,
                        BingxPayoutDestinationVersion.status == "active",
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if destination is None:
                    raise FeePayoutDestinationUnavailable(
                        "BingX payout destination changed while being locked"
                    )
                if (
                    destination.exchange != "bingx"
                    or destination_token.symbol.upper() != _USDT
                    or destination_token.decimals != _USDT_DECIMALS
                    or destination_token.kind != AssetKind.TRC20
                    or not destination_token.contract_address
                ):
                    raise FeePayoutDestinationUnavailable(
                        "Active payout destination is not canonical TRON Mainnet USDT TRC-20"
                    )
                try:
                    canonical_destination = validate_tron_address(
                        destination.destination_address
                    )
                except ValueError as exc:
                    raise FeePayoutDestinationUnavailable(
                        "Active payout destination is not a canonical TRON address"
                    ) from exc
                if canonical_destination != destination.destination_address:
                    raise FeePayoutDestinationUnavailable(
                        "Active payout destination is not a canonical TRON address"
                    )
                try:
                    validate_mainnet_usdt_identity(
                        network_key=network.key,
                        network_family=network.network_family,
                        chain_id=network.chain_id,
                        is_testnet=network.is_testnet,
                        network_active=network.is_active,
                        token_symbol=destination_token.symbol,
                        token_kind=destination_token.kind.value,
                        token_contract_address=destination_token.contract_address,
                        token_decimals=destination_token.decimals,
                        token_active=destination_token.is_active,
                    )
                except ValueError as exc:
                    raise FeePayoutDestinationUnavailable(
                        "Payout token must be the inactive official TRON Mainnet USDT identity"
                    ) from exc
                try:
                    await BingxDestinationApprovalService(
                        self.session
                    ).require_current_approvals(destination, lock=True)
                except BingxDestinationApprovalError as exc:
                    raise FeePayoutDestinationUnavailable(str(exc)) from exc
                base_units = PLATFORM_FEE_USDT * Decimal(10**_USDT_DECIMALS)
                if (
                    base_units != base_units.to_integral_value()
                    or int(base_units) != _USDT_BASE_UNITS
                ):
                    raise FinancialLedgerConflict(
                        "Approved USDT fee cannot be represented in base units"
                    )

                payout_id = uuid4()
                intent_fingerprint = compute_fee_payout_intent_fingerprint(
                    payout_id=payout_id,
                    operation=operation,
                    quote=quote,
                    assessment=assessment,
                    fee_token=fee_token,
                    destination=destination,
                    network=network,
                    destination_token=destination_token,
                    amount_base_units=int(base_units),
                    fee_policy_version=quote.policy_version,
                )
                payout = FeePayout(
                    id=payout_id,
                    fee_assessment_id=assessment.id,
                    destination_version_id=destination.id,
                    amount_base_units=int(base_units),
                    fee_policy_version=quote.policy_version,
                    intent_fingerprint=intent_fingerprint,
                    idempotency_key=key,
                    status="queued",
                    created_by="financial_ledger_service",
                )
                self.session.add(payout)
                await self.session.flush()
                return payout
        except IntegrityError:
            existing = await self.session.scalar(
                select(FeePayout).where(
                    FeePayout.fee_assessment_id == fee_assessment_id
                )
            )
            if existing is None:
                raise
            if existing.idempotency_key != key:
                raise FinancialLedgerConflict(
                    "Concurrent payout creation produced a mismatched intent"
                ) from None
            return existing

    async def cancel_fee_payout(
        self,
        fee_assessment_id: UUID,
        *,
        reason: str,
        actor_identity: str,
        idempotency_key: str,
    ) -> FeePayout:
        key = self._validated_key(idempotency_key)
        normalized_reason = reason.strip()
        actor = actor_identity.strip()
        if not normalized_reason or len(normalized_reason) > 2000:
            raise ValueError("Payout cancellation reason must be 1 to 2000 characters")
        if not actor or len(actor) > 128:
            raise ValueError("Payout cancellation actor must be 1 to 128 characters")
        assessment_ref = await self.session.scalar(
            select(FeeAssessment.operation_id).where(
                FeeAssessment.id == fee_assessment_id
            )
        )
        if assessment_ref is None:
            raise LookupError("Fee assessment was not found")

        async with self.session.begin_nested():
            await self._require_read_committed()
            operation, _, _ = await self._load_operation(assessment_ref, lock=True)
            assessment = await self._get_assessment(operation.id, lock=True)
            if assessment is None or assessment.id != fee_assessment_id:
                raise FinancialLedgerConflict(
                    "Fee assessment does not match the originating operation"
                )
            payout = await self.session.scalar(
                select(FeePayout)
                .where(FeePayout.fee_assessment_id == fee_assessment_id)
                .with_for_update()
            )
            if payout is None:
                raise LookupError("Fee payout was not found")
            if payout.status == "cancelled":
                if (
                    payout.cancellation_idempotency_key != key
                    or payout.cancellation_reason != normalized_reason
                    or payout.cancelled_by != actor
                ):
                    raise FinancialLedgerConflict(
                        "Payout cancellation idempotency key is bound to another request"
                    )
                return payout
            outbox = await self.session.scalar(
                select(FeePayoutOutbox)
                .where(FeePayoutOutbox.payout_id == payout.id)
                .with_for_update()
            )
            if outbox is None:
                raise FinancialLedgerConflict("Payout outbox record is missing")
            if outbox.status not in {"blocked", "pending"}:
                raise FinancialLedgerConflict(
                    "A claimed or completed payout cannot be cancelled automatically"
                )

            payout.status = "cancelled"
            payout.cancelled_at = datetime.now(UTC)
            payout.cancelled_by = actor
            payout.cancellation_reason = normalized_reason
            payout.cancellation_idempotency_key = key
            await self.session.flush()
            return payout

    async def claim_fee_payout_outbox(
        self,
        *,
        worker_identity: str,
        limit: int = 10,
        lease_seconds: int = 60,
    ) -> tuple[UUID, ...]:
        worker = worker_identity.strip()
        if not worker or len(worker) > 128:
            raise ValueError("Outbox worker identity must be 1 to 128 characters")
        if isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("Outbox claim limit must be between 1 and 100")
        if isinstance(lease_seconds, bool) or not 1 <= lease_seconds <= 3600:
            raise ValueError("Outbox lease must be between 1 and 3600 seconds")
        now = datetime.now(UTC)
        async with self.session.begin_nested():
            await self._require_read_committed()
            rows = list(
                (
                    await self.session.scalars(
                        select(FeePayoutOutbox)
                        .join(FeePayout, FeePayout.id == FeePayoutOutbox.payout_id)
                        .where(
                            FeePayout.status == "queued",
                            FeePayoutOutbox.release_evidence_hash.is_not(None),
                            (
                                (
                                    FeePayoutOutbox.status == "pending"
                                )
                                & (
                                    FeePayoutOutbox.attempt_count
                                    < _MAX_OUTBOX_ATTEMPTS
                                )
                            )
                            | (
                                (FeePayoutOutbox.status == "processing")
                                & (FeePayoutOutbox.lease_expires_at <= now)
                            ),
                        )
                        .order_by(FeePayoutOutbox.created_at, FeePayoutOutbox.payout_id)
                        .limit(limit)
                        .with_for_update(skip_locked=True, of=FeePayoutOutbox)
                    )
                ).all()
            )
            lease_expiration = now + timedelta(seconds=lease_seconds)
            claimed: list[UUID] = []
            for row in rows:
                if row.attempt_count >= _MAX_OUTBOX_ATTEMPTS:
                    row.status = "failed"
                    row.block_reason = "retries_exhausted"
                    row.lease_owner = None
                    row.lease_expires_at = None
                    row.last_error = "lease_attempt_limit_reached"
                    continue
                row.status = "processing"
                row.lease_owner = worker
                row.lease_expires_at = lease_expiration
                row.attempt_count += 1
                claimed.append(row.payout_id)
            await self.session.flush()
            return tuple(claimed)

    async def complete_fee_payout_outbox_claim(
        self,
        *,
        payout_id: UUID,
        worker_identity: str,
    ) -> FeePayoutOutbox:
        worker = worker_identity.strip()
        if not worker or len(worker) > 128:
            raise ValueError("Outbox worker identity must be 1 to 128 characters")
        async with self.session.begin_nested():
            outbox = await self.session.scalar(
                select(FeePayoutOutbox)
                .where(FeePayoutOutbox.payout_id == payout_id)
                .with_for_update()
            )
            if (
                outbox is None
                or outbox.status != "processing"
                or outbox.lease_owner != worker
            ):
                raise FinancialLedgerConflict(
                    "Outbox completion does not own the active payout lease"
                )
            outbox.status = "completed"
            outbox.block_reason = None
            outbox.lease_owner = None
            outbox.lease_expires_at = None
            outbox.completed_at = datetime.now(UTC)
            outbox.last_error = None
            await self.session.flush()
            return outbox

    async def fail_fee_payout_outbox_claim(
        self,
        *,
        payout_id: UUID,
        worker_identity: str,
        error_code: str,
    ) -> FeePayoutOutbox:
        worker = worker_identity.strip()
        error = error_code.strip()
        if not worker or len(worker) > 128:
            raise ValueError("Outbox worker identity must be 1 to 128 characters")
        if not error or len(error) > 64:
            raise ValueError("Outbox error code must be 1 to 64 characters")
        async with self.session.begin_nested():
            outbox = await self.session.scalar(
                select(FeePayoutOutbox)
                .where(FeePayoutOutbox.payout_id == payout_id)
                .with_for_update()
            )
            if (
                outbox is None
                or outbox.status != "processing"
                or outbox.lease_owner != worker
            ):
                raise FinancialLedgerConflict(
                    "Outbox failure does not own the active payout lease"
                )
            outbox.last_error = error
            outbox.lease_owner = None
            outbox.lease_expires_at = None
            outbox.completed_at = None
            if outbox.attempt_count >= _MAX_OUTBOX_ATTEMPTS:
                outbox.status = "failed"
                outbox.block_reason = "retries_exhausted"
            else:
                outbox.status = "pending"
                outbox.block_reason = None
            await self.session.flush()
            return outbox

    async def reserve_fee(
        self,
        operation_id: UUID,
        *,
        idempotency_key: str,
        allow_reviewed_withdrawal_fee: bool = False,
    ) -> FeeAssessment:
        key = self._operation_key("reserve", operation_id, idempotency_key)
        try:
            async with self.session.begin_nested():
                await self._require_read_committed()
                operation, quote, fee_token = await self._load_operation(operation_id)
                self._validate_quote(
                    quote,
                    fee_token,
                    allow_reviewed_withdrawal_fee=allow_reviewed_withdrawal_fee,
                )
                assessment = await self._get_assessment(operation_id, lock=True)
                wallet_account = await self._get_or_create_account(
                    account_type="customer_wallet",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=quote.fee_token_id,
                )
                reserved_account = await self._get_or_create_account(
                    account_type="customer_reserved",
                    wallet_id=quote.wallet_id,
                    network_id=quote.network_id,
                    asset_token_id=quote.fee_token_id,
                )
                existing = await self._get_journal(operation_id, "reservation")
                if assessment is not None or existing is not None:
                    if assessment is None or existing is None:
                        raise FinancialLedgerConflict(
                            "Fee reservation history is incomplete"
                        )
                    self._validate_assessment(assessment, quote)
                    await self._assert_journal(
                        existing,
                        expected=(
                            (wallet_account.id, "debit", Decimal(quote.platform_fee_amount)),
                            (reserved_account.id, "credit", Decimal(quote.platform_fee_amount)),
                        ),
                    )
                    return assessment

                if operation.status not in {"reserved", "uncertain"}:
                    raise FinancialLedgerConflict(
                        "A fee can only be reserved for a reserved or uncertain operation"
                    )
                assessment = FeeAssessment(
                    operation_id=operation.id,
                    network_id=quote.network_id,
                    fee_token_id=quote.fee_token_id,
                    fee_amount=quote.platform_fee_amount,
                    fee_usd_amount=quote.platform_fee_usd,
                    status="reserved",
                )
                self.session.add(assessment)
                await self.session.flush()
                await self._post_journal(
                    operation_id=operation.id,
                    journal_type="reservation",
                    idempotency_key=key,
                    postings=(
                        (wallet_account.id, "debit", Decimal(quote.platform_fee_amount)),
                        (reserved_account.id, "credit", Decimal(quote.platform_fee_amount)),
                    ),
                )
                return assessment
        except IntegrityError:
            assessment = await self._get_assessment(operation_id)
            journal = await self._get_journal(operation_id, "reservation")
            if assessment is None or journal is None:
                raise
            _, quote, fee_token = await self._load_operation(operation_id)
            self._validate_assessment(assessment, quote)
            self._validate_quote(
                quote,
                fee_token,
                allow_reviewed_withdrawal_fee=allow_reviewed_withdrawal_fee,
            )
            wallet_account = await self._get_account(
                account_type="customer_wallet",
                wallet_id=quote.wallet_id,
                network_id=quote.network_id,
                asset_token_id=quote.fee_token_id,
            )
            reserved_account = await self._get_account(
                account_type="customer_reserved",
                wallet_id=quote.wallet_id,
                network_id=quote.network_id,
                asset_token_id=quote.fee_token_id,
            )
            if wallet_account is None or reserved_account is None:
                raise
            await self._assert_journal(
                journal,
                expected=(
                    (wallet_account.id, "debit", Decimal(quote.platform_fee_amount)),
                    (reserved_account.id, "credit", Decimal(quote.platform_fee_amount)),
                ),
            )
            return assessment

    async def accrue_fee(
        self,
        operation_id: UUID,
        *,
        idempotency_key: str,
        allow_reviewed_withdrawal_fee: bool = False,
    ) -> FinancialJournal:
        key = self._operation_key("accrue", operation_id, idempotency_key)
        journal: FinancialJournal
        payout_assessment_id: UUID | None = None
        async with self.session.begin_nested():
            await self._require_read_committed()
            operation, quote, fee_token = await self._load_operation(operation_id)
            self._validate_quote(
                quote,
                fee_token,
                allow_reviewed_withdrawal_fee=allow_reviewed_withdrawal_fee,
            )
            assessment = await self._get_assessment(operation_id, lock=True)
            existing = await self._get_journal(operation_id, "accrual")
            reserved_account = await self._get_or_create_account(
                account_type="customer_reserved",
                wallet_id=quote.wallet_id,
                network_id=quote.network_id,
                asset_token_id=quote.fee_token_id,
            )
            payable_account = await self._get_or_create_account(
                account_type="platform_fee_payable",
                wallet_id=None,
                network_id=quote.network_id,
                asset_token_id=quote.fee_token_id,
            )
            expected = (
                (reserved_account.id, "debit", Decimal(quote.platform_fee_amount)),
                (payable_account.id, "credit", Decimal(quote.platform_fee_amount)),
            )
            if existing is not None:
                if assessment is None:
                    raise FinancialLedgerConflict("Accrual exists without its fee assessment")
                self._validate_assessment(assessment, quote)
                await self._assert_journal(existing, expected=expected)
                journal = existing
                if assessment.status == "accrued" and operation.status == "succeeded":
                    payout_assessment_id = assessment.id
            else:
                if (
                    assessment is None
                    or assessment.status != "reserved"
                    or operation.status != "succeeded"
                ):
                    raise FinancialLedgerConflict(
                        "Accrual requires a reserved fee and a succeeded operation"
                    )
                self._validate_assessment(assessment, quote)
                journal = await self._post_journal(
                    operation_id=operation.id,
                    journal_type="accrual",
                    idempotency_key=key,
                    postings=expected,
                )
                assessment.status = "accrued"
                await self.session.flush()
                payout_assessment_id = assessment.id

        if payout_assessment_id is not None:
            try:
                await self.queue_fee_payout(payout_assessment_id)
            except FeePayoutDestinationUnavailable as exc:
                get_logger(__name__).info(
                    "fee_payout_creation_deferred",
                    fee_assessment_id=str(payout_assessment_id),
                    reason=str(exc),
                )
        return journal

    async def release_fee(
        self,
        operation_id: UUID,
        *,
        idempotency_key: str,
        allow_reviewed_withdrawal_fee: bool = False,
    ) -> FinancialJournal:
        key = self._operation_key("release", operation_id, idempotency_key)
        async with self.session.begin_nested():
            await self._require_read_committed()
            operation, quote, fee_token = await self._load_operation(operation_id)
            self._validate_quote(
                quote,
                fee_token,
                allow_reviewed_withdrawal_fee=allow_reviewed_withdrawal_fee,
            )
            assessment = await self._get_assessment(operation_id, lock=True)
            existing = await self._get_journal(operation_id, "release")
            reserved_account = await self._get_or_create_account(
                account_type="customer_reserved",
                wallet_id=quote.wallet_id,
                network_id=quote.network_id,
                asset_token_id=quote.fee_token_id,
            )
            wallet_account = await self._get_or_create_account(
                account_type="customer_wallet",
                wallet_id=quote.wallet_id,
                network_id=quote.network_id,
                asset_token_id=quote.fee_token_id,
            )
            expected = (
                (reserved_account.id, "debit", Decimal(quote.platform_fee_amount)),
                (wallet_account.id, "credit", Decimal(quote.platform_fee_amount)),
            )
            if existing is not None:
                if assessment is None:
                    raise FinancialLedgerConflict("Release exists without its fee assessment")
                self._validate_assessment(assessment, quote)
                await self._assert_journal(existing, expected=expected)
                return existing
            if (
                assessment is None
                or assessment.status != "reserved"
                or operation.status not in {"failed", "cancelled"}
            ):
                raise FinancialLedgerConflict(
                    "Release requires a reserved fee and a failed or cancelled operation"
                )
            self._validate_assessment(assessment, quote)
            journal = await self._post_journal(
                operation_id=operation.id,
                journal_type="release",
                idempotency_key=key,
                postings=expected,
            )
            assessment.status = "released"
            await self.session.flush()
            return journal

    async def reverse_accrual(
        self,
        operation_id: UUID,
        *,
        idempotency_key: str,
    ) -> FinancialJournal:
        key = self._operation_key("reverse", operation_id, idempotency_key)
        async with self.session.begin_nested():
            await self._require_read_committed()
            operation, quote, fee_token = await self._load_operation(operation_id)
            self._validate_quote(quote, fee_token)
            assessment = await self._get_assessment(operation_id, lock=True)
            original = await self._get_journal(operation_id, "accrual")
            if assessment is None or original is None:
                raise FinancialLedgerConflict("A posted accrual is required before reversal")
            payout = await self.session.scalar(
                select(FeePayout)
                .where(FeePayout.fee_assessment_id == assessment.id)
                .with_for_update()
            )
            clearing: TreasuryCrossNetworkClearing | None = None
            if payout is not None:
                clearing = await self.session.scalar(
                    select(TreasuryCrossNetworkClearing)
                    .where(
                        TreasuryCrossNetworkClearing.source_fee_assessment_id
                        == assessment.id
                    )
                    .with_for_update()
                )
                if payout.status != "cancelled":
                    can_reverse = await self._prepare_payout_for_fee_reversal(
                        payout=payout,
                        assessment=assessment,
                        idempotency_key=key,
                    )
                    if not can_reverse:
                        if clearing is not None:
                            from app.services.treasury_clearing import (
                                TreasuryClearingService,
                            )

                            await TreasuryClearingService(self.session)._mark_manual(
                                clearing,
                                "source_fee_reversed_after_signing_or_broadcast",
                                actor_identity="financial-ledger-reversal",
                            )
            if original.status != "posted":
                raise FinancialLedgerConflict("Only a posted accrual can be reversed")
            reversal = await self.session.scalar(
                select(FinancialJournal)
                .where(FinancialJournal.reversal_of_id == original.id)
                .with_for_update()
            )
            if reversal is not None:
                self._validate_assessment(assessment, quote)
                if assessment.status != "reversed":
                    raise FinancialLedgerConflict(
                        "Existing reversal does not match the fee assessment state"
                    )
                await self._assert_exact_reversal(original, reversal)
                return reversal
            if (
                operation.status != "succeeded"
                or assessment.status != "accrued"
            ):
                raise FinancialLedgerConflict(
                    "Only an accrued fee for a succeeded operation can be reversed"
                )
            settled = await self.session.scalar(
                select(TreasurySettlementItem.id)
                .join(
                    FeeAssessment,
                    TreasurySettlementItem.fee_assessment_id == FeeAssessment.id,
                )
                .where(FeeAssessment.operation_id == operation_id)
                .limit(1)
            )
            if settled is not None:
                raise FinancialLedgerConflict(
                    "A fee assigned to a Treasury settlement cannot be reversed"
                )
            self._validate_assessment(assessment, quote)
            original_postings = await self._journal_postings(original.id)
            reversed_postings = tuple(
                (
                    posting.account_id,
                    "credit" if posting.side == "debit" else "debit",
                    Decimal(posting.amount),
                )
                for posting in original_postings
            )
            journal = await self._post_journal(
                operation_id=operation.id,
                journal_type="reversal",
                idempotency_key=key,
                postings=reversed_postings,
                reversal_of_id=original.id,
            )
            assessment.status = "reversed"
            await self.session.flush()
            if clearing is not None and clearing.reconciliation_status != "MANUAL_REVIEW":
                from app.services.treasury_clearing import TreasuryClearingService

                await TreasuryClearingService(self.session)._transition(
                    clearing=clearing,
                    status="REVERSED",
                    event_type="reversed",
                    actor_identity="financial-ledger-reversal",
                    idempotency_key=f"fee-reversal:{key}",
                    details={
                        "fee_assessment_id": str(assessment.id),
                        "reversal_journal_id": str(journal.id),
                    },
                )
            return journal

    async def _prepare_payout_for_fee_reversal(
        self,
        *,
        payout: FeePayout,
        assessment: FeeAssessment,
        idempotency_key: str,
    ) -> bool:
        """Cancel only an unbroadcast payout; later states require manual review."""
        from app.services.treasury_intent_service import TreasuryIntentService
        from app.services.treasury_liquidity import TreasuryLiquidityService
        from app.services.tron_treasury_payout import (
            TreasuryTronPayoutLifecycleService,
        )

        outbox = await self.session.scalar(
            select(FeePayoutOutbox)
            .where(FeePayoutOutbox.payout_id == payout.id)
            .with_for_update()
        )
        execution = await self.session.scalar(
            select(TreasuryTronPayoutExecution)
            .where(TreasuryTronPayoutExecution.fee_payout_id == payout.id)
            .with_for_update()
        )
        if outbox is None:
            raise FinancialLedgerConflict("Fee payout outbox record is missing")
        if execution is None:
            if outbox.status not in {"blocked", "pending"}:
                return False
            await self.cancel_fee_payout(
                assessment.id,
                reason="Source fee assessment reversed",
                actor_identity="financial-ledger-reversal",
                idempotency_key=f"fee-reversal:{idempotency_key}",
            )
            self._cancel_blocked_outbox(outbox)
            return True

        if execution.broadcast_attempt_count > 0 or execution.status in {
            "submitted",
            "uncertain",
            "chain_confirmed",
            "exchange_pending",
            "exchange_chain_confirmed",
            "failed",
        }:
            return False

        if (
            execution.status not in {"awaiting_approval", "approved"}
            or outbox.status not in {"blocked", "pending"}
        ):
            if outbox.status == "pending":
                self._cancel_blocked_outbox(outbox)
            return False

        intent = await self.session.scalar(
            select(TreasurySettlementIntent)
            .where(TreasurySettlementIntent.id == execution.treasury_intent_id)
            .with_for_update()
        )
        if intent is None:
            raise FinancialLedgerConflict("Treasury approval intent is missing")
        intent_service = TreasuryIntentService(self.session)
        if intent.status == "approved":
            approvals = await self.session.scalars(
                select(TreasurySettlementApproval)
                .where(TreasurySettlementApproval.intent_id == intent.id)
                .with_for_update()
            )
            for approval in approvals:
                if approval.status == "granted":
                    await intent_service.revoke_approval(
                        intent_id=intent.id,
                        actor_identity=approval.actor_identity,
                        operator_identity="financial-ledger-reversal",
                    )
        if intent.status == "awaiting_approval":
            await intent_service.cancel_intent(
                intent_id=intent.id,
                actor_identity="financial-ledger-reversal",
                reason="Source fee assessment reversed",
            )
        if execution.status == "approved":
            await TreasuryLiquidityService(self.session).release_payout(
                execution_id=execution.id
            )
        await TreasuryLiquidityService(self.session).release_trx_network_fee(
            execution_id=execution.id
        )
        previous = execution.status
        execution.status = "cancelled"
        await self.session.flush()
        await TreasuryTronPayoutLifecycleService(self.session)._audit(
            execution=execution,
            from_state=previous,
            to_state="cancelled",
            event_type="source_cancelled",
            actor="financial-ledger-reversal",
            evidence={
                "reason": "Source fee assessment reversed",
                "fee_assessment_id": str(assessment.id),
            },
            idempotency_key=f"fee-reversal:{idempotency_key}",
        )
        await self.cancel_fee_payout(
            assessment.id,
            reason="Source fee assessment reversed",
            actor_identity="financial-ledger-reversal",
            idempotency_key=f"fee-reversal:{idempotency_key}",
        )
        self._cancel_blocked_outbox(outbox)
        return True

    @staticmethod
    def _cancel_blocked_outbox(outbox: FeePayoutOutbox) -> None:
        if outbox.status not in {"blocked", "pending"}:
            raise FinancialLedgerConflict(
                "A claimed or completed fee payout cannot be cancelled automatically"
            )
        outbox.status = "cancelled"
        outbox.release_evidence_hash = None
        outbox.lease_owner = None
        outbox.lease_expires_at = None
        outbox.completed_at = None

    async def ensure_treasury_account(
        self,
        *,
        network_id: int,
        asset_token_id: int,
    ) -> TreasuryAccount:
        async with self.session.begin_nested():
            await self._require_read_committed()
            await self._lock_token(network_id, asset_token_id)
            treasury = await self.session.scalar(
                select(TreasuryAccount)
                .where(
                    TreasuryAccount.network_id == network_id,
                    TreasuryAccount.asset_token_id == asset_token_id,
                )
                .with_for_update()
            )
            if treasury is not None:
                financial_account = await self.session.get(
                    FinancialAccount,
                    treasury.financial_account_id,
                )
                if (
                    financial_account is None
                    or financial_account.account_type != "treasury"
                    or financial_account.network_id != network_id
                    or financial_account.asset_token_id != asset_token_id
                ):
                    raise FinancialLedgerConflict(
                        "Treasury metadata does not match its financial account"
                    )
                return treasury
            account = await self._get_or_create_account(
                account_type="treasury",
                wallet_id=None,
                network_id=network_id,
                asset_token_id=asset_token_id,
                token_locked=True,
            )
            treasury = TreasuryAccount(
                financial_account_id=account.id,
                network_id=network_id,
                asset_token_id=asset_token_id,
                status="unconfigured",
            )
            self.session.add(treasury)
            await self.session.flush()
            return treasury

    async def queue_settlement(
        self,
        fee_assessment_ids: tuple[UUID, ...],
        *,
        idempotency_key: str,
    ) -> TreasurySettlement:
        key = self._validated_key(idempotency_key)
        assessment_ids = tuple(sorted(fee_assessment_ids, key=str))
        if not assessment_ids or len(set(assessment_ids)) != len(assessment_ids):
            raise ValueError("Settlement must contain distinct fee assessments")
        try:
            async with self.session.begin_nested():
                await self._require_read_committed()
                existing = await self.session.scalar(
                    select(TreasurySettlement)
                    .where(TreasurySettlement.idempotency_key == key)
                    .with_for_update()
                )
                if existing is not None:
                    await self._assert_settlement_items(existing.id, assessment_ids)
                    return existing

                unlocked_assessments = list(
                    (
                        await self.session.scalars(
                            select(FeeAssessment)
                            .where(FeeAssessment.id.in_(assessment_ids))
                            .order_by(FeeAssessment.id)
                        )
                    ).all()
                )
                if len(unlocked_assessments) != len(assessment_ids):
                    raise LookupError("One or more fee assessments were not found")
                for operation_id in sorted(
                    {item.operation_id for item in unlocked_assessments},
                    key=str,
                ):
                    await self.session.scalar(
                        select(FinancialOperation)
                        .where(FinancialOperation.id == operation_id)
                        .with_for_update()
                    )

                assessments = list(
                    (
                        await self.session.scalars(
                            select(FeeAssessment)
                            .where(FeeAssessment.id.in_(assessment_ids))
                            .order_by(FeeAssessment.id)
                            .with_for_update()
                        )
                    ).all()
                )
                if len(assessments) != len(assessment_ids):
                    raise LookupError("One or more fee assessments were not found")
                network_ids = {item.network_id for item in assessments}
                token_ids = {item.fee_token_id for item in assessments}
                if len(network_ids) != 1 or len(token_ids) != 1:
                    raise ValueError("A Treasury settlement must use one network and asset")
                network_id = assessments[0].network_id
                asset_token_id = assessments[0].fee_token_id
                token = await self._lock_token(network_id, asset_token_id)
                if token.symbol.upper() != _USDT or token.decimals != _USDT_DECIMALS:
                    raise FinancialLedgerConflict("Treasury fee settlements require USDT")

                for assessment in assessments:
                    operation, quote, fee_token = await self._load_operation(
                        assessment.operation_id,
                        lock=False,
                    )
                    self._validate_quote(quote, fee_token)
                    if (
                        operation.status != "succeeded"
                        or assessment.status != "accrued"
                        or assessment.fee_token_id != asset_token_id
                        or assessment.network_id != network_id
                    ):
                        raise FinancialLedgerConflict(
                            "Only accrued fees for succeeded operations can be settled"
                        )
                    self._validate_assessment(assessment, quote)

                linked_items = list(
                    (
                        await self.session.scalars(
                            select(TreasurySettlementItem).where(
                                TreasurySettlementItem.fee_assessment_id.in_(assessment_ids)
                            )
                        )
                    ).all()
                )
                if linked_items:
                    linked_ids = {item.fee_assessment_id for item in linked_items}
                    settlement_ids = {item.settlement_id for item in linked_items}
                    if linked_ids == set(assessment_ids) and len(settlement_ids) == 1:
                        linked_settlement = await self.session.get(
                            TreasurySettlement,
                            next(iter(settlement_ids)),
                        )
                        if linked_settlement is not None:
                            await self._assert_settlement_items(
                                linked_settlement.id,
                                assessment_ids,
                            )
                            return linked_settlement
                    raise FinancialLedgerConflict(
                        "A fee assessment is already assigned to another settlement"
                    )

                treasury = await self.ensure_treasury_account(
                    network_id=network_id,
                    asset_token_id=asset_token_id,
                )
                expected_amount = sum(
                    (Decimal(item.fee_amount) for item in assessments),
                    start=_ZERO,
                )
                expected_usd_amount = sum(
                    (Decimal(item.fee_usd_amount) for item in assessments),
                    start=_ZERO,
                )
                settlement = TreasurySettlement(
                    treasury_account_id=treasury.id,
                    network_id=network_id,
                    asset_token_id=asset_token_id,
                    idempotency_key=key,
                    expected_amount=expected_amount,
                    expected_usd_amount=expected_usd_amount,
                    status="queued",
                )
                self.session.add(settlement)
                await self.session.flush()
                self.session.add_all(
                    [
                        TreasurySettlementItem(
                            settlement_id=settlement.id,
                            fee_assessment_id=item.id,
                            amount=item.fee_amount,
                        )
                        for item in assessments
                    ]
                )
                await self.session.flush()
                return settlement
        except IntegrityError as exc:
            existing = await self.session.scalar(
                select(TreasurySettlement).where(
                    TreasurySettlement.idempotency_key == key
                )
            )
            if existing is not None:
                await self._assert_settlement_items(existing.id, assessment_ids)
                return existing
            linked = list(
                (
                    await self.session.scalars(
                        select(TreasurySettlementItem).where(
                            TreasurySettlementItem.fee_assessment_id.in_(assessment_ids)
                        )
                    )
                ).all()
            )
            if linked:
                raise FinancialLedgerConflict(
                    "A fee assessment is already assigned to another settlement"
                ) from exc
            raise

    async def record_reconciliation(
        self,
        settlement_id: UUID,
        *,
        transaction_hash: str,
        amount: Decimal,
        network_id: int,
        asset_token_id: int,
    ) -> TreasurySettlement:
        tx_hash = transaction_hash.strip()
        if not tx_hash or len(tx_hash) > 128:
            raise ValueError("Transaction evidence must contain a valid transaction hash")
        if not amount.is_finite() or amount <= 0:
            raise ValueError("Reconciled amount must be finite and positive")
        async with self.session.begin_nested():
            await self._require_read_committed()
            settlement = await self.session.scalar(
                select(TreasurySettlement)
                .where(TreasurySettlement.id == settlement_id)
                .with_for_update()
            )
            if settlement is None:
                raise LookupError("Treasury settlement was not found")
            evidence_matches = (
                tx_hash == settlement.external_tx_hash
                and amount == Decimal(settlement.expected_amount)
                and network_id == settlement.network_id
                and asset_token_id == settlement.asset_token_id
            )
            if settlement.status == "reconciled":
                if evidence_matches:
                    journal = await self.session.scalar(
                        select(FinancialJournal).where(
                            FinancialJournal.settlement_id == settlement.id,
                            FinancialJournal.journal_type == "settlement",
                        )
                    )
                    if journal is None or journal.status != "posted":
                        raise FinancialLedgerConflict(
                            "Reconciled settlement is missing its posted accounting journal"
                        )
                    return settlement
                raise FinancialLedgerConflict(
                    "Reconciliation is immutable and the supplied evidence differs"
                )
            if (
                settlement.status not in {"queued", "exception"}
                or amount != Decimal(settlement.expected_amount)
                or network_id != settlement.network_id
                or asset_token_id != settlement.asset_token_id
            ):
                raise FinancialLedgerConflict(
                    "Reconciliation evidence does not match the queued settlement"
                )
            journal = await self.session.scalar(
                select(FinancialJournal).where(
                    FinancialJournal.settlement_id == settlement.id,
                    FinancialJournal.journal_type == "settlement",
                )
            )
            if journal is not None and journal.status != "posted":
                raise FinancialLedgerConflict("Settlement accounting journal is not posted")
            items = list(
                (
                    await self.session.scalars(
                        select(TreasurySettlementItem)
                        .where(TreasurySettlementItem.settlement_id == settlement.id)
                        .order_by(TreasurySettlementItem.fee_assessment_id)
                    )
                ).all()
            )
            if not items:
                raise FinancialLedgerConflict("Settlement has no fee items")
            assessments = list(
                (
                    await self.session.scalars(
                        select(FeeAssessment)
                        .where(
                            FeeAssessment.id.in_(
                                [item.fee_assessment_id for item in items]
                            )
                        )
                        .order_by(FeeAssessment.id)
                        .with_for_update()
                    )
                ).all()
            )
            if len(assessments) != len(items) or any(
                item.status not in {"accrued", "reconciled"}
                for item in assessments
            ):
                raise FinancialLedgerConflict(
                    "Settlement fee assessments are not in a reconcilable state"
                )
            treasury = await self.session.scalar(
                select(TreasuryAccount)
                .where(TreasuryAccount.id == settlement.treasury_account_id)
                .with_for_update()
            )
            if treasury is None:
                raise FinancialLedgerConflict("Settlement Treasury account is missing")
            treasury_financial = await self.session.get(
                FinancialAccount,
                treasury.financial_account_id,
            )
            if treasury_financial is None:
                raise FinancialLedgerConflict("Treasury financial account is missing")
            payable_account = await self._get_or_create_account(
                account_type="platform_fee_payable",
                wallet_id=None,
                network_id=settlement.network_id,
                asset_token_id=settlement.asset_token_id,
                token_locked=True,
            )
            expected_postings = (
                (payable_account.id, "debit", Decimal(settlement.expected_amount)),
                (treasury_financial.id, "credit", Decimal(settlement.expected_amount)),
            )
            if journal is None:
                await self._post_journal(
                    operation_id=None,
                    journal_type="settlement",
                    idempotency_key=self._settlement_journal_key(
                        settlement.idempotency_key
                    ),
                    settlement_id=settlement.id,
                    settlement_network_id=settlement.network_id,
                    settlement_asset_token_id=settlement.asset_token_id,
                    postings=expected_postings,
                )
            else:
                await self._assert_journal(journal, expected=expected_postings)
            settlement.external_tx_hash = tx_hash
            settlement.reconciled_amount = amount
            settlement.reconciled_at = datetime.now(UTC)
            settlement.evidence_network_id = network_id
            settlement.evidence_asset_token_id = asset_token_id
            settlement.evidence_amount = amount
            settlement.status = "reconciled"
            for assessment in assessments:
                assessment.status = "reconciled"
            await self.session.flush()
            return settlement

    async def settle_treasury_fee_payout(
        self,
        *,
        execution_id: UUID,
        transaction_id: str,
        amount_base_units: int,
        block_number: int,
        block_id: str,
        evidence_hash: str,
        actual_fee_sun: int,
        fee_evidence_hash: str,
    ) -> tuple[FinancialJournal, FinancialJournal]:
        if (
            type(amount_base_units) is not int
            or amount_base_units != _USDT_BASE_UNITS
            or type(actual_fee_sun) is not int
            or actual_fee_sun < 0
            or re.fullmatch(r"[0-9a-f]{64}", transaction_id) is None
            or type(block_number) is not int
            or block_number < 0
            or re.fullmatch(r"[0-9a-f]{64}", block_id) is None
            or re.fullmatch(r"[0-9a-f]{64}", evidence_hash) is None
            or re.fullmatch(r"[0-9a-f]{64}", fee_evidence_hash) is None
        ):
            raise FinancialLedgerConflict(
                "Treasury payout settlement identity or amount is invalid"
            )
        amount = Decimal(amount_base_units).scaleb(-_USDT_DECIMALS)
        async with self.session.begin_nested():
            await self._require_read_committed()
            execution = await self.session.scalar(
                select(TreasuryTronPayoutExecution)
                .where(TreasuryTronPayoutExecution.id == execution_id)
                .with_for_update()
            )
            if (
                execution is None
                or execution.transaction_id != transaction_id
                or execution.status not in {
                    "submitted",
                    "uncertain",
                    "chain_confirmed",
                }
            ):
                raise FinancialLedgerConflict(
                    "Treasury payout is not eligible for chain settlement"
                )
            payout = await self.session.scalar(
                select(FeePayout)
                .where(FeePayout.id == execution.fee_payout_id)
                .with_for_update()
            )
            if payout is None or payout.status != "queued":
                raise FinancialLedgerConflict(
                    "Treasury payout accounting source is not queued"
                )
            outbox = await self.session.scalar(
                select(FeePayoutOutbox)
                .where(FeePayoutOutbox.payout_id == payout.id)
                .with_for_update()
            )
            if (
                outbox is None
                or outbox.status not in {"pending", "processing"}
                or outbox.release_evidence_hash is None
            ):
                raise FinancialLedgerConflict(
                    "Treasury payout accounting requires a released outbox"
                )
            assessment = await self.session.scalar(
                select(FeeAssessment)
                .where(FeeAssessment.id == payout.fee_assessment_id)
                .with_for_update()
            )
            if assessment is None:
                raise FinancialLedgerConflict("Payout fee assessment is missing")
            operation, quote, source_token = await self._load_operation(
                assessment.operation_id,
                lock=True,
            )
            if (
                operation.status != "succeeded"
                or assessment.status not in {"accrued", "reconciled"}
                or assessment.network_id != quote.network_id
                or assessment.fee_token_id != quote.fee_token_id
                or source_token.symbol.upper() != _USDT
                or source_token.decimals != _USDT_DECIMALS
                or Decimal(str(assessment.fee_amount)) != amount
                or payout.amount_base_units != amount_base_units
                or payout.intent_fingerprint is None
            ):
                raise FinancialLedgerConflict(
                    "Treasury payout no longer matches its accrued USDT fee"
                )
            source_network = await self.session.get(
                SupportedNetwork,
                assessment.network_id,
            )
            source_assessment = await self._get_assessment(
                operation.id,
                lock=True,
            )
            if (
                source_network is None
                or source_assessment is None
                or source_assessment.id != assessment.id
                or source_assessment.status not in {"accrued", "reconciled"}
            ):
                raise FinancialLedgerConflict(
                    "Treasury payout source network or assessment is invalid"
                )
            destination = await self.session.get(
                BingxPayoutDestinationVersion,
                payout.destination_version_id,
            )
            if destination is None:
                raise FinancialLedgerConflict(
                    "Treasury payout destination version is missing"
                )
            destination_network = await self.session.get(
                SupportedNetwork,
                destination.network_id,
            )
            destination_token = await self.session.get(
                SupportedToken,
                destination.asset_token_id,
            )
            if (
                destination_network is None
                or destination_token is None
                or destination_token.contract_address is None
            ):
                raise FinancialLedgerConflict(
                    "Treasury payout destination asset metadata is missing"
                )
            try:
                validate_mainnet_usdt_identity(
                    network_key=destination_network.key,
                    network_family=destination_network.network_family,
                    chain_id=destination_network.chain_id,
                    is_testnet=destination_network.is_testnet,
                    network_active=destination_network.is_active,
                    token_symbol=destination_token.symbol,
                    token_kind=destination_token.kind.value,
                    token_contract_address=destination_token.contract_address,
                    token_decimals=destination_token.decimals,
                    token_active=destination_token.is_active,
                )
            except ValueError as exc:
                raise FinancialLedgerConflict(
                    "Treasury payout destination is not inactive official Mainnet USDT"
                ) from exc
            if (
                destination.id != payout.destination_version_id
                or destination_token.symbol.upper() != _USDT
                or destination_token.decimals != _USDT_DECIMALS
            ):
                raise FinancialLedgerConflict(
                    "Treasury payout destination is not the bound USDT asset"
                )
            linked_settlement = await self.session.scalar(
                select(TreasurySettlementItem.id).where(
                    TreasurySettlementItem.fee_assessment_id == assessment.id
                )
            )
            if linked_settlement is not None:
                raise FinancialLedgerConflict(
                    "Fee assessment is already assigned to a separate Treasury settlement"
                )
            accrual = await self._get_journal(operation.id, "accrual")
            if accrual is None or accrual.status != "posted":
                raise FinancialLedgerConflict(
                    "Treasury payout requires its posted fee-accrual journal"
                )

            existing_journals = list(
                (
                    await self.session.scalars(
                        select(FinancialJournal)
                        .where(
                            FinancialJournal.treasury_payout_execution_id
                            == execution.id
                        )
                        .order_by(FinancialJournal.treasury_payout_leg)
                        .with_for_update()
                    )
                ).all()
            )
            payable_account = await self._get_or_create_account(
                account_type="platform_fee_payable",
                wallet_id=None,
                network_id=assessment.network_id,
                asset_token_id=assessment.fee_token_id,
                token_locked=True,
            )
            source_bridge = await self._get_or_create_account(
                account_type="treasury_bridge_clearing",
                wallet_id=None,
                network_id=assessment.network_id,
                asset_token_id=assessment.fee_token_id,
                token_locked=True,
            )
            destination_bridge = await self._get_or_create_account(
                account_type="treasury_bridge_clearing",
                wallet_id=None,
                network_id=destination.network_id,
                asset_token_id=destination.asset_token_id,
                token_locked=True,
            )
            payout_clearing = await self._get_or_create_account(
                account_type="treasury_payout_clearing",
                wallet_id=None,
                network_id=destination.network_id,
                asset_token_id=destination.asset_token_id,
                token_locked=True,
            )
            treasury_actual_asset = await self._get_or_create_account(
                account_type="treasury_actual_asset",
                wallet_id=None,
                network_id=destination.network_id,
                asset_token_id=destination.asset_token_id,
                token_locked=True,
            )
            treasury_account = await self.session.scalar(
                select(TreasuryAccount)
                .where(
                    TreasuryAccount.network_id == destination.network_id,
                    TreasuryAccount.asset_token_id == destination.asset_token_id,
                )
                .with_for_update()
            )
            if treasury_account is None:
                raise FinancialLedgerConflict("TRON Treasury account is missing")
            estimate = execution.resource_estimate
            sender_trx_balance_sun = (
                estimate.get("sender_trx_balance_sun")
                if isinstance(estimate, dict)
                else None
            )
            maximum_fee_sun = (
                estimate.get("maximum_fee_sun")
                if isinstance(estimate, dict)
                else None
            )
            chain_parameters_hash = (
                estimate.get("chain_parameters_hash")
                if isinstance(estimate, dict)
                else None
            )
            if (
                not isinstance(estimate, dict)
                or estimate.get("transaction_fingerprint")
                != execution.unsigned_transaction_hash
                or type(sender_trx_balance_sun) is not int
                or type(maximum_fee_sun) is not int
                or sender_trx_balance_sun < maximum_fee_sun
                or not isinstance(chain_parameters_hash, str)
                or re.fullmatch(r"[0-9a-f]{64}", chain_parameters_hash) is None
            ):
                raise FinancialLedgerConflict(
                    "Treasury payout has incomplete or contradictory network-cost evidence"
                )
            try:
                await TreasuryLiquidityService(self.session).require_reserved(
                    execution_id=execution.id,
                    treasury_account_id=treasury_account.id,
                    network_id=destination.network_id,
                    asset_token_id=destination.asset_token_id,
                    amount_base_units=amount_base_units,
                    lock=True,
                )
            except RuntimeError as exc:
                raise FinancialLedgerConflict(
                    "Treasury payout has no exact verified-liquidity reservation"
                ) from exc
            expected_postings = {
                "source": (
                    (payable_account.id, "debit", amount),
                    (source_bridge.id, "credit", amount),
                ),
                "destination": (
                    (destination_bridge.id, "debit", amount),
                    (payout_clearing.id, "credit", amount),
                ),
                "asset": (
                    (payout_clearing.id, "debit", amount),
                    (treasury_actual_asset.id, "credit", amount),
                ),
            }
            trx_token = await self.session.scalar(
                select(SupportedToken).where(
                    SupportedToken.network_id == destination.network_id,
                    SupportedToken.symbol == "TRX",
                )
            )
            if actual_fee_sun > 0:
                if trx_token is None or trx_token.decimals != 6:
                    raise FinancialLedgerConflict(
                        "TRON network fee asset is not configured with six decimals"
                    )
                trx_expense = await self._get_or_create_account(
                    account_type="treasury_network_expense",
                    wallet_id=None,
                    network_id=destination.network_id,
                    asset_token_id=trx_token.id,
                    token_locked=True,
                )
                trx_actual_asset = await self._get_or_create_account(
                    account_type="treasury_actual_asset",
                    wallet_id=None,
                    network_id=destination.network_id,
                    asset_token_id=trx_token.id,
                    token_locked=True,
                )
                expected_postings["network_fee"] = (
                    (trx_expense.id, "debit", Decimal(actual_fee_sun).scaleb(-6)),
                    (trx_actual_asset.id, "credit", Decimal(actual_fee_sun).scaleb(-6)),
                )
            current_fee_evidence = (
                estimate.get("actual_fee_sun"),
                estimate.get("actual_fee_evidence_hash"),
            )
            if current_fee_evidence not in {
                (None, None),
                (actual_fee_sun, fee_evidence_hash),
            }:
                raise FinancialLedgerConflict(
                    "Treasury actual network-fee evidence changed after recording"
                )
            try:
                await TreasuryLiquidityService(
                    self.session
                ).settle_trx_network_fee(
                    execution_id=execution.id,
                    actual_fee_sun=actual_fee_sun,
                    evidence_hash=fee_evidence_hash,
                )
            except TreasuryLiquidityError as exc:
                raise FinancialLedgerConflict(
                    "Treasury actual TRX fee does not match its verified reserve"
                ) from exc
            if existing_journals:
                if (
                    len(existing_journals) != 3 + int(actual_fee_sun > 0)
                    or assessment.status != "reconciled"
                    or execution.status != "chain_confirmed"
                ):
                    raise FinancialLedgerConflict(
                        "Treasury payout has incomplete or inconsistent settlement journals"
                    )
                source_journal = next(
                    (
                        journal
                        for journal in existing_journals
                        if journal.treasury_payout_leg == "source"
                    ),
                    None,
                )
                destination_journal = next(
                    (
                        journal
                        for journal in existing_journals
                        if journal.treasury_payout_leg == "destination"
                    ),
                    None,
                )
                asset_journal = next(
                    (
                        journal
                        for journal in existing_journals
                        if journal.treasury_payout_leg == "asset"
                    ),
                    None,
                )
                network_fee_journal = next(
                    (
                        journal
                        for journal in existing_journals
                        if journal.treasury_payout_leg == "network_fee"
                    ),
                    None,
                )
                if (
                    source_journal is None
                    or destination_journal is None
                    or asset_journal is None
                    or (actual_fee_sun > 0 and network_fee_journal is None)
                    or (actual_fee_sun == 0 and network_fee_journal is not None)
                ):
                    raise FinancialLedgerConflict(
                        "Treasury payout settlement is missing an accounting leg"
                    )
                for (
                    leg,
                    journal,
                    journal_type,
                    network_id,
                    token_id,
                ) in (
                    (
                        "source",
                        source_journal,
                        "treasury_payout_source",
                        assessment.network_id,
                        assessment.fee_token_id,
                    ),
                    (
                        "destination",
                        destination_journal,
                        "treasury_payout_dest",
                        destination.network_id,
                        destination.asset_token_id,
                    ),
                    (
                        "asset",
                        asset_journal,
                        "treasury_payout_asset",
                        destination.network_id,
                        destination.asset_token_id,
                    ),
                ):
                    if (
                        journal.journal_type != journal_type
                        or journal.treasury_payout_network_id != network_id
                        or journal.treasury_payout_asset_token_id != token_id
                        or (
                            leg in {"source", "destination"}
                            and Decimal(str(journal.treasury_payout_bridge_rate))
                            != Decimal("1")
                        )
                        or (
                            leg == "asset"
                            and journal.treasury_payout_bridge_rate is not None
                        )
                    ):
                        raise FinancialLedgerConflict(
                            "Treasury payout bridge journal identity is inconsistent"
                        )
                    await self._assert_journal(
                        journal,
                        expected=expected_postings[leg],
                    )
                if network_fee_journal is not None:
                    if (
                        trx_token is None
                        or network_fee_journal.journal_type != "treasury_network_fee"
                        or network_fee_journal.treasury_payout_network_id
                        != destination.network_id
                        or network_fee_journal.treasury_payout_asset_token_id
                        != trx_token.id
                    ):
                        raise FinancialLedgerConflict(
                            "Treasury network-fee journal identity is inconsistent"
                        )
                    await self._assert_journal(
                        network_fee_journal,
                        expected=expected_postings["network_fee"],
                    )
                estimate["actual_fee_sun"] = actual_fee_sun
                estimate["actual_fee_evidence_hash"] = fee_evidence_hash
                estimate.setdefault(
                    "actual_fee_recorded_at",
                    datetime.now(UTC).isoformat(),
                )
                execution.resource_estimate = estimate
                try:
                    await TreasuryLiquidityService(self.session).settle_payout(
                        execution_id=execution.id,
                        amount_base_units=amount_base_units,
                        block_number=block_number,
                        block_id=block_id,
                        evidence_hash=evidence_hash,
                    )
                except RuntimeError as exc:
                    raise FinancialLedgerConflict(
                        "Treasury liquidity settlement evidence is inconsistent"
                    ) from exc
                return source_journal, destination_journal
            if assessment.status != "accrued":
                raise FinancialLedgerConflict(
                    "Treasury payout fee assessment has already been reconciled"
                )
            source_journal = await self._post_journal(
                operation_id=None,
                journal_type="treasury_payout_source",
                idempotency_key=f"treasury-payout:{execution.id}:source",
                postings=expected_postings["source"],
                treasury_payout_execution_id=execution.id,
                treasury_payout_leg="source",
                treasury_payout_network_id=assessment.network_id,
                treasury_payout_asset_token_id=assessment.fee_token_id,
                treasury_payout_bridge_rate=Decimal("1"),
            )
            destination_journal = await self._post_journal(
                operation_id=None,
                journal_type="treasury_payout_dest",
                idempotency_key=f"treasury-payout:{execution.id}:destination",
                postings=expected_postings["destination"],
                treasury_payout_execution_id=execution.id,
                treasury_payout_leg="destination",
                treasury_payout_network_id=destination.network_id,
                treasury_payout_asset_token_id=destination.asset_token_id,
                treasury_payout_bridge_rate=Decimal("1"),
            )
            await self._post_journal(
                operation_id=None,
                journal_type="treasury_payout_asset",
                idempotency_key=f"treasury-payout:{execution.id}:asset",
                postings=expected_postings["asset"],
                treasury_payout_execution_id=execution.id,
                treasury_payout_leg="asset",
                treasury_payout_network_id=destination.network_id,
                treasury_payout_asset_token_id=destination.asset_token_id,
            )
            if actual_fee_sun > 0:
                if trx_token is None:
                    raise FinancialLedgerConflict(
                        "TRON network fee asset is missing"
                    )
                await self._post_journal(
                    operation_id=None,
                    journal_type="treasury_network_fee",
                    idempotency_key=f"treasury-payout:{execution.id}:network-fee",
                    postings=expected_postings["network_fee"],
                    treasury_payout_execution_id=execution.id,
                    treasury_payout_leg="network_fee",
                    treasury_payout_network_id=destination.network_id,
                    treasury_payout_asset_token_id=trx_token.id,
                )
            estimate["actual_fee_sun"] = actual_fee_sun
            estimate["actual_fee_evidence_hash"] = fee_evidence_hash
            estimate["actual_fee_recorded_at"] = datetime.now(UTC).isoformat()
            execution.resource_estimate = estimate
            try:
                await TreasuryLiquidityService(self.session).settle_payout(
                    execution_id=execution.id,
                    amount_base_units=amount_base_units,
                    block_number=block_number,
                    block_id=block_id,
                    evidence_hash=evidence_hash,
                )
            except RuntimeError as exc:
                raise FinancialLedgerConflict(
                    "Treasury liquidity settlement evidence is inconsistent"
                ) from exc
            assessment.status = "reconciled"
            await self.session.flush()
            return source_journal, destination_journal

    async def expected_treasury_balance(
        self,
        *,
        network_id: int,
        asset_token_id: int,
    ) -> Decimal:
        treasury = await self.session.scalar(
            select(TreasuryAccount).where(
                TreasuryAccount.network_id == network_id,
                TreasuryAccount.asset_token_id == asset_token_id,
            )
        )
        if treasury is None:
            return _ZERO
        result = await self.session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (FinancialPosting.side == "credit", FinancialPosting.amount),
                            else_=-FinancialPosting.amount,
                        )
                    ),
                    _ZERO,
                )
            )
            .join(
                FinancialJournal,
                FinancialJournal.id == FinancialPosting.journal_id,
            )
            .where(
                FinancialPosting.account_id == treasury.financial_account_id,
                FinancialJournal.status == "posted",
            )
        )
        return Decimal(str(result or 0))

    async def refresh_verified_treasury_liquidity(
        self,
        *,
        treasury_account_id: UUID,
        provider: TronTreasuryLiquidityProvider,
    ) -> tuple[int, int]:
        async with self.session.begin_nested():
            refresh = await TreasuryLiquidityService(self.session).refresh_from_provider(
                treasury_account_id=treasury_account_id,
                provider=provider,
            )
            for event in refresh.funding_events:
                existing = await self.session.scalar(
                    select(FinancialJournal)
                    .where(FinancialJournal.treasury_liquidity_event_id == event.id)
                    .with_for_update()
                )
                position = await self.session.get(
                    TreasuryLiquidityPosition,
                    event.position_id,
                )
                treasury = (
                    await self.session.get(
                        TreasuryAccount,
                        position.treasury_account_id,
                    )
                    if position is not None
                    else None
                )
                token = (
                    await self.session.get(SupportedToken, position.asset_token_id)
                    if position is not None
                    else None
                )
                if position is None or treasury is None or token is None:
                    raise FinancialLedgerConflict(
                        "Treasury funding asset identity is missing"
                    )
                actual_asset = await self._get_or_create_account(
                    account_type="treasury_actual_asset",
                    wallet_id=None,
                    network_id=treasury.network_id,
                    asset_token_id=treasury.asset_token_id,
                    token_locked=True,
                )
                funding_clearing = await self._get_or_create_account(
                    account_type="treasury_funding_clearing",
                    wallet_id=None,
                    network_id=treasury.network_id,
                    asset_token_id=treasury.asset_token_id,
                    token_locked=True,
                )
                amount_base_units = Decimal(str(event.amount_base_units or 0))
                if (
                    not amount_base_units.is_finite()
                    or amount_base_units != amount_base_units.to_integral_value()
                ):
                    raise FinancialLedgerConflict(
                        "Treasury liquidity funding amount is not integer base units"
                    )
                amount = abs(amount_base_units).scaleb(-token.decimals)
                is_inflow = event.direction == "in"
                postings = (
                    (
                        actual_asset.id if is_inflow else funding_clearing.id,
                        "debit",
                        amount,
                    ),
                    (
                        funding_clearing.id if is_inflow else actual_asset.id,
                        "credit",
                        amount,
                    ),
                )
                if existing is not None:
                    await self._assert_journal(existing, expected=postings)
                else:
                    await self._post_journal(
                        operation_id=None,
                        journal_type="treasury_liquidity_funding",
                        idempotency_key=f"treasury-liquidity:{event.id}",
                        postings=postings,
                        treasury_liquidity_event_id=event.id,
                    )
            return (
                refresh.usdt_balance_base_units,
                refresh.trx_balance_sun,
            )

    async def _load_operation(
        self,
        operation_id: UUID,
        *,
        lock: bool = True,
    ) -> tuple[FinancialOperation, TransferQuote, SupportedToken]:
        statement = select(FinancialOperation).where(
            FinancialOperation.id == operation_id
        )
        if lock:
            statement = statement.with_for_update()
        operation = await self.session.scalar(statement)
        if operation is None:
            raise LookupError("Financial operation was not found")
        quote = await self.session.scalar(
            select(TransferQuote).where(TransferQuote.id == operation.quote_id)
        )
        if quote is None or quote.operation_type != operation.operation_type:
            raise FinancialLedgerConflict("Financial operation does not match its quote")
        fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
        if fee_token is None:
            raise FinancialLedgerConflict("Quote fee asset was not found")
        return operation, quote, fee_token

    def _validate_quote(
        self,
        quote: TransferQuote,
        fee_token: SupportedToken,
        *,
        allow_reviewed_withdrawal_fee: bool = False,
    ) -> None:
        if allow_reviewed_withdrawal_fee:
            fee_policy = quote.price_provenance.get("fee_policy")
            fee_mode = fee_policy.get("mode") if isinstance(fee_policy, dict) else None
            fee_amount = Decimal(str(quote.platform_fee_amount))
            fee_usd = Decimal(str(quote.platform_fee_usd))
            valid_fee = (
                fee_mode == "legacy_fixed_usdt"
                and fee_amount == PLATFORM_FEE_USDT
                and fee_usd > 0
            ) or (
                fee_mode == "admin_rule"
                and (
                    fee_policy.get("enabled") is True
                    or (fee_amount == _ZERO and fee_usd == _ZERO)
                )
            )
            if (
                quote.status != "confirmed"
                or quote.operation_type != "withdrawal"
                or quote.policy_version != POLICY_VERSION
                or Decimal(str(quote.amount_usd)) < MINIMUM_TRANSFER_USD
                or fee_token.network_id != quote.network_id
                or fee_token.id != quote.fee_token_id
                or fee_token.symbol.upper() != _USDT
                or fee_token.decimals != _USDT_DECIMALS
                or quote.asset_token_id == quote.fee_token_id
                or fee_amount < 0
                or fee_usd < 0
                or not valid_fee
            ):
                raise FinancialLedgerConflict(
                    "Accounting requires a reviewed withdrawal quote with a valid USDT fee snapshot"
                )
            return

        if (
            quote.status != "confirmed"
            or quote.policy_version != POLICY_VERSION
            or Decimal(str(quote.amount_usd)) < MINIMUM_TRANSFER_USD
            or fee_token.network_id != quote.network_id
            or fee_token.symbol.upper() != _USDT
            or fee_token.decimals != _USDT_DECIMALS
            or Decimal(str(quote.platform_fee_amount)) != PLATFORM_FEE_USDT
            or Decimal(str(quote.platform_fee_usd)) <= 0
        ):
            raise FinancialLedgerConflict(
                "Accounting requires a confirmed quote matching the approved fee policy"
            )

    @staticmethod
    def _validate_assessment(
        assessment: FeeAssessment,
        quote: TransferQuote,
    ) -> None:
        if (
            assessment.operation_id is None
            or assessment.network_id != quote.network_id
            or assessment.fee_token_id != quote.fee_token_id
            or Decimal(str(assessment.fee_amount))
            != Decimal(str(quote.platform_fee_amount))
            or Decimal(str(assessment.fee_usd_amount))
            != Decimal(str(quote.platform_fee_usd))
        ):
            raise FinancialLedgerConflict(
                "Fee assessment does not match its immutable quote"
            )

    async def _get_assessment(
        self,
        operation_id: UUID,
        *,
        lock: bool = False,
    ) -> FeeAssessment | None:
        statement = select(FeeAssessment).where(
            FeeAssessment.operation_id == operation_id
        )
        if lock:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def _get_journal(
        self,
        operation_id: UUID,
        journal_type: str,
    ) -> FinancialJournal | None:
        journals = list(
            (
                await self.session.scalars(
                    select(FinancialJournal)
                    .where(
                        FinancialJournal.operation_id == operation_id,
                        FinancialJournal.journal_type == journal_type,
                    )
                    .order_by(FinancialJournal.created_at)
                    .limit(2)
                    .with_for_update()
                )
            ).all()
        )
        if len(journals) > 1:
            raise FinancialLedgerConflict(
                f"Multiple {journal_type} journals exist for one operation"
            )
        return journals[0] if journals else None

    async def _get_account(
        self,
        *,
        account_type: str,
        wallet_id: int | None,
        network_id: int,
        asset_token_id: int,
    ) -> FinancialAccount | None:
        return await self.session.scalar(
            select(FinancialAccount).where(
                FinancialAccount.account_type == account_type,
                FinancialAccount.wallet_id == wallet_id,
                FinancialAccount.network_id == network_id,
                FinancialAccount.asset_token_id == asset_token_id,
            )
        )

    async def _get_or_create_account(
        self,
        *,
        account_type: str,
        wallet_id: int | None,
        network_id: int,
        asset_token_id: int,
        token_locked: bool = False,
    ) -> FinancialAccount:
        if not token_locked:
            await self._lock_token(network_id, asset_token_id)
        if wallet_id is not None:
            await self.session.execute(
                select(Wallet.id).where(Wallet.id == wallet_id).with_for_update()
            )
        account = await self._get_account(
            account_type=account_type,
            wallet_id=wallet_id,
            network_id=network_id,
            asset_token_id=asset_token_id,
        )
        if account is not None:
            return account
        account = FinancialAccount(
            account_type=account_type,
            wallet_id=wallet_id,
            network_id=network_id,
            asset_token_id=asset_token_id,
            is_active=True,
        )
        self.session.add(account)
        await self.session.flush()
        return account

    async def _lock_token(
        self,
        network_id: int,
        asset_token_id: int,
    ) -> SupportedToken:
        token = await self.session.scalar(
            select(SupportedToken)
            .where(
                SupportedToken.id == asset_token_id,
                SupportedToken.network_id == network_id,
            )
            .with_for_update()
        )
        if token is None:
            raise LookupError("Supported asset was not found on the requested network")
        return token

    async def _post_journal(
        self,
        *,
        operation_id: UUID | None,
        journal_type: str,
        idempotency_key: str,
        postings: tuple[tuple[UUID, str, Decimal], ...],
        reversal_of_id: UUID | None = None,
        deposit_observation_id: UUID | None = None,
        deposit_id: int | None = None,
        settlement_id: UUID | None = None,
        settlement_network_id: int | None = None,
        settlement_asset_token_id: int | None = None,
        treasury_payout_execution_id: UUID | None = None,
        treasury_payout_leg: str | None = None,
        treasury_payout_network_id: int | None = None,
        treasury_payout_asset_token_id: int | None = None,
        treasury_payout_bridge_rate: Decimal | None = None,
        treasury_liquidity_event_id: UUID | None = None,
    ) -> FinancialJournal:
        if len(postings) < 2:
            raise ValueError("A posted journal requires at least two postings")
        journal = FinancialJournal(
            operation_id=operation_id,
            settlement_id=settlement_id,
            deposit_observation_id=deposit_observation_id,
            deposit_id=deposit_id,
            settlement_network_id=settlement_network_id,
            settlement_asset_token_id=settlement_asset_token_id,
            treasury_payout_execution_id=treasury_payout_execution_id,
            treasury_payout_leg=treasury_payout_leg,
            treasury_payout_network_id=treasury_payout_network_id,
            treasury_payout_asset_token_id=treasury_payout_asset_token_id,
            treasury_payout_bridge_rate=treasury_payout_bridge_rate,
            treasury_liquidity_event_id=treasury_liquidity_event_id,
            journal_type=journal_type,
            idempotency_key=idempotency_key,
            status="draft",
            reversal_of_id=reversal_of_id,
        )
        self.session.add(journal)
        await self.session.flush()
        self.session.add_all(
            [
                FinancialPosting(
                    journal_id=journal.id,
                    account_id=account_id,
                    side=side,
                    amount=amount,
                )
                for account_id, side, amount in postings
            ]
        )
        await self.session.flush()
        journal.status = "posted"
        journal.posted_at = datetime.now(UTC)
        await self.session.flush()
        return journal

    async def _journal_postings(
        self,
        journal_id: UUID,
    ) -> list[FinancialPosting]:
        return list(
            (
                await self.session.scalars(
                    select(FinancialPosting)
                    .where(FinancialPosting.journal_id == journal_id)
                    .order_by(FinancialPosting.id)
                )
            ).all()
        )

    async def _assert_journal(
        self,
        journal: FinancialJournal,
        *,
        expected: tuple[tuple[UUID, str, Decimal], ...],
    ) -> None:
        if journal.status != "posted":
            raise FinancialLedgerConflict("Existing accounting journal is not posted")
        actual = [
            (item.account_id, item.side, Decimal(item.amount))
            for item in await self._journal_postings(journal.id)
        ]
        if sorted(actual, key=str) != sorted(expected, key=str):
            raise FinancialLedgerConflict(
                "Existing accounting journal does not match the requested transition"
            )

    async def _assert_exact_reversal(
        self,
        original: FinancialJournal,
        reversal: FinancialJournal,
    ) -> None:
        if (
            reversal.status != "posted"
            or reversal.journal_type != "reversal"
            or reversal.operation_id != original.operation_id
            or reversal.reversal_of_id != original.id
        ):
            raise FinancialLedgerConflict("Existing reversal journal is inconsistent")
        original_postings = await self._journal_postings(original.id)
        expected = sorted(
            [
                (
                    posting.account_id,
                    "credit" if posting.side == "debit" else "debit",
                    Decimal(posting.amount),
                )
                for posting in original_postings
            ],
            key=str,
        )
        actual = sorted(
            [
                (
                    posting.account_id,
                    posting.side,
                    Decimal(posting.amount),
                )
                for posting in await self._journal_postings(reversal.id)
            ],
            key=str,
        )
        if actual != expected:
            raise FinancialLedgerConflict("Existing reversal does not exactly reverse accrual")

    async def _assert_settlement_items(
        self,
        settlement_id: UUID,
        assessment_ids: tuple[UUID, ...],
    ) -> None:
        settlement = await self.session.get(TreasurySettlement, settlement_id)
        if settlement is None:
            raise FinancialLedgerConflict("Idempotency key refers to a missing settlement")
        actual = tuple(
            sorted(
                (
                    await self.session.scalars(
                        select(TreasurySettlementItem.fee_assessment_id).where(
                            TreasurySettlementItem.settlement_id == settlement_id
                        )
                    )
                ).all(),
                key=str,
            )
        )
        if actual != assessment_ids:
            raise FinancialLedgerConflict(
                "Settlement idempotency key is already bound to another fee set"
            )

    async def _require_read_committed(self) -> None:
        isolation = await self.session.scalar(text("SHOW transaction_isolation"))
        if isolation != "read committed":
            raise FinancialLedgerConflict(
                "Financial ledger writes require READ COMMITTED isolation"
            )

    @staticmethod
    def _validated_key(key: str) -> str:
        normalized = key.strip()
        if not normalized or len(normalized) > 128:
            raise ValueError("Idempotency key must be 1 to 128 characters")
        return normalized

    @classmethod
    def _operation_key(
        cls,
        action: str,
        operation_id: UUID,
        key: str,
    ) -> str:
        normalized = cls._validated_key(key)
        digest = hashlib.sha256(
            f"{action}:{operation_id}:{normalized}".encode()
        ).hexdigest()
        return f"stage254:{action}:{digest}"

    @staticmethod
    def _settlement_journal_key(key: str) -> str:
        return "stage254:settlement:" + hashlib.sha256(key.encode("utf-8")).hexdigest()

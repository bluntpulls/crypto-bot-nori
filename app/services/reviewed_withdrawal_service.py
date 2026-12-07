"""Reserve quote-bound testnet withdrawals for an authorized admin decision."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.blockchain.services.registry import AdapterRegistry
from app.core import financial_execution
from app.core.config import Settings
from app.core.mainnet_networks import (
    evm_mainnet_identity,
    is_evm_mainnet_network,
)
from app.database.enums import CheckStatus, TxStatus
from app.database.models import (
    EthereumWithdrawalExecution,
    FinancialOperation,
    PaymentCheck,
    PaymentCheckClaim,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    Wallet,
    WithdrawalReviewDecision,
)
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.mainnet_asset_registry import (
    asset_route_for,
    asset_route_matches,
)
from app.services.price_service import PriceService
from app.services.transaction_service import (
    BroadcastOutcomeUncertainError,
    TransactionService,
)


class ReviewedWithdrawalService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        adapters: AdapterRegistry,
        prices: PriceService,
    ) -> None:
        self.session = session
        self.settings = settings
        self.adapters = adapters
        self.ledger = FinancialLedgerService(session)
        self.transactions = TransactionService(session, settings, adapters, prices)

    async def request_review(
        self,
        *,
        quote_id: UUID,
        user_id: int,
        idempotency_key: str,
        commit: bool = True,
    ) -> tuple[FinancialOperation, TransferQuote]:
        if self.settings.is_testnet:
            financial_execution.assert_testnet_execution_enabled(self.settings)
        else:
            financial_execution.assert_financial_execution_allowed(
                "Mainnet withdrawal review request"
            )
        return await self.ledger.reserve_reviewed_withdrawal(
            quote_id=quote_id,
            user_id=user_id,
            idempotency_key=idempotency_key,
            expected_is_testnet=self.settings.is_testnet,
            execution_settings=self.settings,
            commit=commit,
        )

    async def approve(
        self,
        *,
        quote_id: UUID,
        actor: str,
        idempotency_key: str,
        reason: str | None = None,
    ) -> Transaction:
        operation, quote = await self._record_decision(
            quote_id=quote_id,
            action="approved",
            actor=actor,
            idempotency_key=idempotency_key,
            reason=reason,
        )
        return await self._execute_approved(operation, quote)

    async def reject(
        self,
        *,
        quote_id: UUID,
        actor: str,
        idempotency_key: str,
        reason: str | None = None,
    ) -> FinancialOperation:
        operation, _ = await self._record_decision(
            quote_id=quote_id,
            action="rejected",
            actor=actor,
            idempotency_key=idempotency_key,
            reason=reason,
        )
        return operation

    async def _record_decision(
        self,
        *,
        quote_id: UUID,
        action: str,
        actor: str,
        idempotency_key: str,
        reason: str | None,
    ) -> tuple[FinancialOperation, TransferQuote]:
        if action not in {"approved", "rejected"}:
            raise ValueError("Unsupported withdrawal review decision")
        actor = actor.strip()
        idempotency_key = idempotency_key.strip()
        if not actor or len(actor) > 128:
            raise ValueError("A valid review actor is required")
        if not idempotency_key or len(idempotency_key) > 128:
            raise ValueError("A valid review idempotency key is required")
        if reason is not None:
            reason = reason.strip() or None
            if reason is not None and len(reason) > 512:
                raise ValueError("Review reason must be at most 512 characters")

        async with self.session.begin_nested():
            check_claim = await self.session.scalar(
                select(PaymentCheckClaim).where(
                    PaymentCheckClaim.quote_id == quote_id
                )
            )
            check = (
                await self.session.scalar(
                    select(PaymentCheck)
                    .where(PaymentCheck.id == check_claim.payment_check_id)
                    .with_for_update()
                )
                if check_claim is not None
                else None
            )
            operation = await self.session.scalar(
                select(FinancialOperation)
                .where(
                    FinancialOperation.quote_id == quote_id,
                    FinancialOperation.operation_type == "withdrawal",
                )
                .with_for_update()
            )
            quote = await self.session.scalar(
                select(TransferQuote)
                .where(
                    TransferQuote.id == quote_id,
                    TransferQuote.operation_type == "withdrawal",
                )
                .with_for_update()
            )
            if operation is None or quote is None:
                raise LookupError("Reviewed withdrawal was not found")

            decision = await self.session.scalar(
                select(WithdrawalReviewDecision)
                .where(WithdrawalReviewDecision.operation_id == operation.id)
                .with_for_update()
            )
            if decision is not None:
                if (
                    decision.action != action
                    or decision.idempotency_key != idempotency_key
                    or operation.review_status != action
                ):
                    raise FinancialLedgerConflict(
                        "Withdrawal already has a different review decision"
                    )
            else:
                if (
                    operation.review_status != "pending_review"
                    or operation.status != "reserved"
                    or quote.status != "confirmed"
                ):
                    raise FinancialLedgerConflict(
                        "Withdrawal is not awaiting an admin review decision"
                    )
                if action == "approved":
                    if check_claim is not None:
                        db_now = await self.session.scalar(
                            select(func.statement_timestamp())
                        )
                        if (
                            check is None
                            or check.status != CheckStatus.ACTIVE
                            or db_now is None
                            or (
                                check.expires_at is not None
                                and check.expires_at <= db_now
                            )
                        ):
                            raise FinancialLedgerConflict(
                                "Expired or inactive payment-check claims cannot be approved"
                            )
                    network = await self.session.get(
                        SupportedNetwork,
                        quote.network_id,
                    )
                    mainnet_evm = (
                        network is not None
                        and is_evm_mainnet_network(network)
                        and not self.settings.is_testnet
                    )
                    testnet = (
                        network is not None
                        and network.is_testnet
                        and self.settings.is_testnet
                        and (
                            network.network_family in {"evm", "solana"}
                            or (
                                network.key == "tron_shasta"
                                and network.network_family == "tron"
                            )
                        )
                    )
                    if (
                        network is None
                        or not network.is_active
                        or not (mainnet_evm or testnet)
                    ):
                        raise FinancialLedgerConflict(
                            "Only supported active withdrawal networks can be approved"
                        )
                    if mainnet_evm:
                        network_identity = evm_mainnet_identity(network.key)
                        if network_identity is None:
                            raise FinancialLedgerConflict(
                                "Unsupported EVM Mainnet network"
                            )
                        asset = await self.session.get(
                            SupportedToken,
                            quote.asset_token_id,
                        )
                        fee_token = await self.session.get(
                            SupportedToken,
                            quote.fee_token_id,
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
                            asset is None
                            or fee_token is None
                            or network_fee_token is None
                            or not asset_route_matches(
                                asset_route_for(
                                    network_identity[0],
                                    asset.symbol,
                                    self.settings,
                                ),
                                kind=asset.kind,
                                contract_address=asset.contract_address,
                                decimals=asset.decimals,
                            )
                            or not asset_route_matches(
                                asset_route_for(
                                    network_identity[0],
                                    fee_token.symbol,
                                    self.settings,
                                ),
                                kind=fee_token.kind,
                                contract_address=fee_token.contract_address,
                                decimals=fee_token.decimals,
                            )
                            or not asset_route_matches(
                                asset_route_for(
                                    network_identity[0],
                                    network_fee_token.symbol,
                                    self.settings,
                                ),
                                kind=network_fee_token.kind,
                                contract_address=network_fee_token.contract_address,
                                decimals=network_fee_token.decimals,
                            )
                            or network_fee_token.symbol.upper()
                            != network.native_symbol.upper()
                        ):
                            raise FinancialLedgerConflict(
                                "EVM Mainnet assets or fees are not configured"
                            )
                        financial_execution.assert_financial_execution_allowed(
                            "EVM Mainnet withdrawal approval"
                        )
                    else:
                        financial_execution.assert_testnet_execution_allowed(
                            self.settings,
                            network_key=network.key,
                            network_is_testnet=network.is_testnet,
                            chain_id=network.chain_id,
                        )

                operation.review_status = action
                decision = WithdrawalReviewDecision(
                    operation_id=operation.id,
                    action=action,
                    actor=actor,
                    idempotency_key=idempotency_key,
                    reason=reason,
                )
                self.session.add(decision)
                await self.session.flush()
                if action == "rejected":
                    await self.ledger.settle_reviewed_withdrawal(
                        quote_id=quote.id,
                        succeeded=False,
                    )

        await self.session.commit()
        return operation, quote

    async def _execute_approved(
        self,
        operation: FinancialOperation,
        quote: TransferQuote,
    ) -> Transaction:
        if operation.review_status not in {"approved", "legacy_confirmed"}:
            raise FinancialLedgerConflict(
                "Withdrawal has not been approved by an administrator"
            )
        transaction_key = f"reviewed-withdrawal:{quote.id}"
        existing = await self.transactions.txs.get_by_idempotency(transaction_key)
        if existing is None:
            existing = await self.session.scalar(
                select(Transaction).where(
                    Transaction.transfer_quote_id == quote.id
                )
            )
        if existing is not None:
            if (
                existing.transfer_quote_id != quote.id
                or existing.user_id != quote.user_id
                or existing.wallet_id != quote.wallet_id
                or existing.network_id != quote.network_id
                or existing.token_id != quote.asset_token_id
                or existing.direction.value != "withdrawal"
                or Decimal(str(existing.amount)) != Decimal(str(quote.amount))
                or existing.to_address != quote.recipient_address
            ):
                raise FinancialLedgerConflict(
                    "Withdrawal transaction identity conflicts with its quote"
                )
            if existing.status == TxStatus.CONFIRMED:
                await self.ledger.settle_reviewed_withdrawal(
                    quote_id=quote.id,
                    succeeded=True,
                )
                await self.session.commit()
            elif existing.status in {TxStatus.FAILED, TxStatus.CANCELLED}:
                await self.ledger.settle_reviewed_withdrawal(
                    quote_id=quote.id,
                    succeeded=False,
                )
                await self.session.commit()
            return existing
        if operation.status != "reserved":
            raise FinancialLedgerConflict(
                "Unresolved withdrawal has no persisted transaction identity"
            )

        if self.settings.is_testnet:
            financial_execution.assert_testnet_execution_enabled(self.settings)
        else:
            financial_execution.assert_financial_execution_allowed(
                "Mainnet reviewed withdrawal execution"
            )
        wallet = await self.session.scalar(
            select(Wallet)
            .where(Wallet.id == quote.wallet_id, Wallet.user_id == quote.user_id)
            .options(selectinload(Wallet.addresses))
        )
        if wallet is None:
            await self.ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=False,
            )
            await self.session.commit()
            raise FinancialLedgerConflict("Reviewed withdrawal wallet was not found")
        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        if network is None or token is None or quote.recipient_address is None:
            await self.ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=False,
            )
            await self.session.commit()
            raise FinancialLedgerConflict(
                "Reviewed withdrawal quote references incomplete transaction details"
            )

        try:
            transaction = await self.transactions.create_and_broadcast(
                user_id=quote.user_id,
                wallet=wallet,
                network_key=network.key,
                symbol=token.symbol,
                to_address=quote.recipient_address,
                amount=Decimal(str(quote.amount)),
                idempotency_key=transaction_key,
                block_other_pending_withdrawals=True,
                transfer_quote_id=quote.id,
                financial_operation_id=operation.id,
            )
        except BroadcastOutcomeUncertainError as exc:
            await self.ledger.mark_reviewed_withdrawal_uncertain(quote.id)
            existing = await self.transactions.txs.get_by_idempotency(transaction_key)
            if existing is None:
                raise FinancialLedgerConflict(
                    "Uncertain broadcast has no persisted transaction identity"
                ) from exc
            return existing
        except PermissionError:
            await self.ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=False,
            )
            await self.session.commit()
            raise
        except ValueError:
            existing = await self.transactions.txs.get_by_idempotency(transaction_key)
            if existing is not None and existing.tx_hash is not None:
                execution = (
                    await self.session.scalar(
                        select(EthereumWithdrawalExecution).where(
                            EthereumWithdrawalExecution.operation_id
                            == operation.id
                        )
                    )
                    if is_evm_mainnet_network(network)
                    else None
                )
                if (
                    not is_evm_mainnet_network(network)
                    or (
                        execution is not None
                        and execution.broadcast_attempt_count == 1
                    )
                ):
                    await self.ledger.mark_reviewed_withdrawal_uncertain(quote.id)
                    return existing
            await self.ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=False,
            )
            await self.session.commit()
            raise

        if transaction.status == TxStatus.CONFIRMED:
            await self.ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=True,
            )
            await self.session.commit()
        elif transaction.status in {TxStatus.FAILED, TxStatus.CANCELLED}:
            await self.ledger.settle_reviewed_withdrawal(
                quote_id=quote.id,
                succeeded=False,
            )
            await self.session.commit()
        return transaction

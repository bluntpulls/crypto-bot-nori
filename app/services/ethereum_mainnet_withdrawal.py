from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from web3 import Web3

from app.blockchain.adapters.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalAdapter,
)
from app.core import financial_execution
from app.core.config import Settings
from app.core.mainnet_networks import (
    evm_mainnet_identity,
    is_evm_mainnet_network,
)
from app.database.enums import (
    AssetKind,
    TxDirection,
    TxStatus,
    UserStatus,
    WalletMode,
)
from app.database.models import (
    EthereumWithdrawalExecution,
    FinancialOperation,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    User,
    Wallet,
    WalletAddress,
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
from app.services.wallet_service import WalletService
from app.blockchain.adapters.base import BroadcastResult

_UNSIGNED_RECOVERY_GRACE = timedelta(minutes=5)


class EthereumMainnetWithdrawalBroadcaster:
    """Broadcast only a persisted, approved, fully reserved EVM withdrawal."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        wallets: WalletService,
    ) -> None:
        self.session = session
        self.settings = settings
        self.wallets = wallets

    async def broadcast(
        self,
        *,
        quote_id: UUID,
        operation_id: UUID,
        transaction_id: int,
        adapter: EthereumMainnetWithdrawalAdapter,
        on_signed: Callable[[str, int | None, str | None], Awaitable[None]],
    ) -> BroadcastResult:
        financial_execution.assert_financial_execution_allowed(
            "EVM Mainnet reviewed withdrawal"
        )
        transaction = await self.session.scalar(
            select(Transaction)
            .where(Transaction.id == transaction_id)
            .with_for_update()
        )
        operation = await self.session.scalar(
            select(FinancialOperation)
            .where(
                FinancialOperation.id == operation_id,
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
        if transaction is None or operation is None or quote is None:
            raise LookupError("EVM Mainnet withdrawal intent was not found")
        decision = await self.session.scalar(
            select(WithdrawalReviewDecision).where(
                WithdrawalReviewDecision.operation_id == operation.id,
                WithdrawalReviewDecision.action == "approved",
            )
        )
        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        fee_token = await self.session.get(
            SupportedToken,
            quote.network_fee_token_id,
        ) if quote.network_fee_token_id is not None else None
        wallet = await self.session.scalar(
            select(Wallet)
            .where(
                Wallet.id == quote.wallet_id,
                Wallet.user_id == quote.user_id,
            )
            .with_for_update()
        )
        user = (
            await self.session.get(User, quote.user_id)
            if quote is not None
            else None
        )
        if (
            decision is None
            or operation.review_status != "approved"
            or operation.status != "reserved"
            or quote.status != "confirmed"
            or transaction.transfer_quote_id != quote.id
            or transaction.direction != TxDirection.WITHDRAWAL
            or transaction.status != TxStatus.PENDING
            or transaction.tx_hash is not None
            or transaction.user_id != quote.user_id
            or transaction.wallet_id != quote.wallet_id
            or transaction.network_id != quote.network_id
            or transaction.token_id != quote.asset_token_id
            or network is None
            or not is_evm_mainnet_network(network)
            or not network.is_active
            or token is None
            or not token.is_active
            or token.network_id != network.id
            or quote.network_fee_token_id is None
            or fee_token is None
            or fee_token.network_id != network.id
            or fee_token.symbol.upper() != network.native_symbol.upper()
            or fee_token.kind != AssetKind.NATIVE
            or fee_token.decimals != 18
            or quote.maximum_network_fee is None
            or wallet is None
            or wallet.mode != WalletMode.CUSTODIAL
            or wallet.wallet_type != "custodial"
            or wallet.status != "active"
            or not wallet.is_active
            or user is None
            or user.status != UserStatus.ACTIVE
        ):
            raise FinancialLedgerConflict(
                "EVM Mainnet withdrawal is not an approved executable intent"
            )

        network_identity = evm_mainnet_identity(network.key)
        if network_identity is None:
            raise FinancialLedgerConflict("Unsupported EVM Mainnet network")
        route = asset_route_for(network_identity[0], token.symbol, self.settings)
        if not asset_route_matches(
            route,
            kind=token.kind,
            contract_address=token.contract_address,
            decimals=token.decimals,
        ):
            raise FinancialLedgerConflict(
                "EVM Mainnet asset is not enabled in the validated registry"
            )

        address = await self.session.scalar(
            select(WalletAddress).where(
                WalletAddress.wallet_id == wallet.id,
                WalletAddress.network_id == network.id,
            )
        )
        if address is None:
            raise FinancialLedgerConflict(
                "Approved EVM Mainnet wallet address is missing"
            )
        self.wallets.validate_wallet_route(
            wallet,
            network_id=network.id,
            asset_token_id=token.id,
        )
        sender = adapter.validate_address(address.address)
        recipient = adapter.validate_address(quote.recipient_address or "")
        amount = Decimal(str(quote.amount))
        estimated_fee = Decimal(str(quote.maximum_network_fee))
        if (
            transaction.from_address is None
            or adapter.validate_address(transaction.from_address) != sender
            or transaction.to_address != recipient
            or Decimal(str(transaction.amount)) != amount
            or transaction.asset_symbol.upper() != token.symbol.upper()
            or not amount.is_finite()
            or amount <= 0
            or not estimated_fee.is_finite()
            or estimated_fee < 0
        ):
            raise FinancialLedgerConflict(
                "Persisted EVM Mainnet transaction differs from its approved quote"
            )

        await FinancialLedgerService(
            self.session
        ).assert_reviewed_withdrawal_reservation(
            operation_id=operation.id,
            quote_id=quote.id,
        )
        if (
            hasattr(adapter, "signing_provider")
            and adapter.signing_provider is None
        ):
            if (
                not self.settings.custodial_enabled
                or not self.settings.mainnet_broadcast_enabled
            ):
                raise FinancialLedgerConflict(
                    "EVM Mainnet signing requires a configured signer or custodial broadcast"
                )
            from app.services.ethereum_signing_provider import (
                LocalCustodialSigningProvider,
            )

            adapter.signing_provider = LocalCustodialSigningProvider(
                self.wallets.unlock_private_key(wallet)
            )
        financial_execution.assert_mainnet_broadcast_allowed(
            "EVM Mainnet reviewed withdrawal"
        )
        await adapter.verify_network_identity()
        locked_network = await self.session.scalar(
            select(SupportedNetwork)
            .where(SupportedNetwork.id == network.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            locked_network is None
            or not is_evm_mainnet_network(locked_network)
            or not locked_network.is_active
        ):
            raise FinancialLedgerConflict(
                "EVM Mainnet network is no longer executable"
            )
        unresolved_sender_execution = await self.session.scalar(
            select(EthereumWithdrawalExecution.id)
            .where(
                EthereumWithdrawalExecution.network_id == network.id,
                EthereumWithdrawalExecution.operation_id != operation.id,
                func.lower(EthereumWithdrawalExecution.sender_address)
                == sender.lower(),
                EthereumWithdrawalExecution.recovery_status.not_in(
                    ("confirmed", "failed")
                ),
            )
            .limit(1)
            .with_for_update()
        )
        if unresolved_sender_execution is not None:
            raise FinancialLedgerConflict(
                "Another EVM Mainnet withdrawal for this sender is unresolved"
            )

        execution = await self.session.scalar(
            select(EthereumWithdrawalExecution)
            .where(EthereumWithdrawalExecution.operation_id == operation.id)
            .with_for_update()
        )
        if execution is None:
            execution = EthereumWithdrawalExecution(
                operation_id=operation.id,
                quote_id=quote.id,
                transaction_id=transaction.id,
                network_id=network.id,
                sender_address=sender,
                chain_id=network.chain_id,
                recovery_status="awaiting_signature",
            )
            self.session.add(execution)
            await self.session.flush()
        elif (
            execution.quote_id != quote.id
            or execution.transaction_id != transaction.id
            or execution.sender_address.lower() != sender.lower()
            or execution.chain_id != network.chain_id
            or execution.broadcast_attempt_count != 0
            or execution.signed_transaction_hash is not None
            or execution.recovery_status != "awaiting_signature"
        ):
            raise FinancialLedgerConflict(
                "EVM Mainnet withdrawal already has a signing or broadcast identity"
            )
        execution.recovery_status = "signing"
        await self.session.commit()

        async def persist_broadcast_attempt(start_block: int) -> None:
            persisted = await self.session.scalar(
                select(EthereumWithdrawalExecution)
                .where(EthereumWithdrawalExecution.id == execution.id)
                .with_for_update()
            )
            if (
                persisted is None
                or persisted.broadcast_attempt_count != 0
                or persisted.signed_transaction_hash is None
                or persisted.nonce is None
                or persisted.recovery_status != "prepared"
            ):
                raise FinancialLedgerConflict(
                    "EVM broadcast attempt is not authorized by its persisted signature"
                )
            persisted.broadcast_attempt_count = 1
            persisted.broadcast_status = "started"
            persisted.broadcast_attempted_at = datetime.now(UTC)
            persisted.broadcast_start_block = start_block
            persisted.recovery_status = "broadcast_uncertain"
            await self.session.commit()

        try:
            result = await adapter.send_transaction(
                operation_id=operation.id,
                from_address=sender,
                to_address=recipient,
                value=amount,
                token_contract=token.contract_address
                if token.kind == AssetKind.ERC20
                else None,
                token_decimals=token.decimals,
                maximum_fee_native=estimated_fee,
                on_signed=on_signed,
                on_broadcast_attempt=persist_broadcast_attempt,
                execution_settings=self.settings,
            )
        except Exception:
            persisted = await self.session.scalar(
                select(EthereumWithdrawalExecution)
                .where(EthereumWithdrawalExecution.id == execution.id)
                .with_for_update()
            )
            if persisted is not None:
                if persisted.broadcast_attempt_count == 1:
                    persisted.broadcast_status = "uncertain"
                    persisted.broadcast_finished_at = datetime.now(UTC)
                    persisted.recovery_status = "broadcast_uncertain"
                else:
                    persisted.recovery_status = "failed"
                await self.session.commit()
            raise

        persisted = await self.session.scalar(
            select(EthereumWithdrawalExecution)
            .where(EthereumWithdrawalExecution.id == execution.id)
            .with_for_update()
        )
        if (
            persisted is None
            or persisted.broadcast_attempt_count != 1
            or persisted.broadcast_status != "started"
        ):
            raise FinancialLedgerConflict(
                "EVM broadcast result has no persisted one-shot attempt"
            )
        persisted.broadcast_status = "accepted"
        persisted.broadcast_finished_at = datetime.now(UTC)
        persisted.broadcast_response_hash = result.tx_hash
        persisted.recovery_status = "pending"
        await self.session.commit()
        return result


class EthereumMainnetWithdrawalRecoveryService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
    ) -> None:
        self.session = session
        self.settings = settings

    async def reconcile(
        self,
        *,
        transaction: Transaction,
        adapter: EthereumMainnetWithdrawalAdapter,
    ) -> bool:
        if transaction.transfer_quote_id is None:
            return False
        execution = await self.session.scalar(
            select(EthereumWithdrawalExecution)
            .where(EthereumWithdrawalExecution.transaction_id == transaction.id)
            .with_for_update()
        )
        if execution is None or execution.recovery_status in {
            "confirmed",
            "failed",
            "manual_review",
        }:
            return transaction.status == TxStatus.FAILED

        operation = await self.session.scalar(
            select(FinancialOperation)
            .where(
                FinancialOperation.id == execution.operation_id,
                FinancialOperation.quote_id == transaction.transfer_quote_id,
            )
            .with_for_update()
        )
        quote = await self.session.get(TransferQuote, execution.quote_id)
        network = (
            await self.session.get(SupportedNetwork, quote.network_id)
            if quote is not None
            else None
        )
        if (
            operation is None
            or quote is None
            or network is None
            or not is_evm_mainnet_network(network)
            or execution.network_id != network.id
            or execution.chain_id != network.chain_id
            or operation.review_status != "approved"
            or operation.status not in {"reserved", "uncertain"}
            or quote.status != "confirmed"
        ):
            execution.recovery_status = "manual_review"
            execution.recovery_error = (
                "Persisted operation approval or quote state is invalid"
            )
            execution.recovery_last_checked_at = datetime.now(UTC)
            return False

        now = datetime.now(UTC)
        if execution.broadcast_attempt_count == 0:
            created_at = execution.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            if now - created_at >= _UNSIGNED_RECOVERY_GRACE:
                transaction.status = TxStatus.FAILED
                transaction.error_message = (
                    "Ethereum transaction was not broadcast; no attempt was persisted"
                )
                execution.recovery_status = "failed"
                execution.recovery_error = None
                execution.recovery_last_checked_at = now
                await FinancialLedgerService(
                    self.session
                ).settle_reviewed_withdrawal(
                    quote_id=quote.id,
                    succeeded=False,
                )
                return True
            return False

        if (
            execution.nonce is None
            or execution.signed_transaction_hash is None
            or transaction.tx_hash is None
            or execution.sender_address.lower()
            != (transaction.from_address or "").lower()
            or execution.signed_transaction_hash.lower()
            not in {
                transaction.tx_hash.lower(),
                (execution.replacement_tx_hash or "").lower(),
            }
        ):
            execution.recovery_status = "manual_review"
            execution.recovery_error = "Persisted sender, nonce, or hash identity conflicts"
            execution.recovery_last_checked_at = now
            return False

        observation = await adapter.observe_withdrawal(
            sender=execution.sender_address,
            nonce=execution.nonce,
            signed_transaction_hash=execution.signed_transaction_hash,
            broadcast_start_block=execution.broadcast_start_block,
        )
        execution.recovery_last_checked_at = now
        if observation.original_transaction is not None:
            observed = observation.original_transaction
            if not self._matches_execution_identity(
                observed,
                sender=execution.sender_address,
                nonce=execution.nonce,
                tx_hash=execution.signed_transaction_hash,
            ):
                execution.recovery_status = "manual_review"
                execution.recovery_error = (
                    "Ethereum RPC transaction identity conflicts with persisted signature"
                )
                return False
            observed_hash = self._transaction_hash(observed)
            if (
                execution.broadcast_response_hash is not None
                and execution.broadcast_response_hash.lower()
                != (observed_hash or "").lower()
            ):
                execution.recovery_status = "manual_review"
                execution.recovery_error = (
                    "Ethereum RPC transaction hash conflicts with the persisted broadcast response"
                )
                return False
            if execution.broadcast_status in {"started", "uncertain"}:
                execution.broadcast_status = "accepted"
                execution.broadcast_finished_at = (
                    execution.broadcast_finished_at or now
                )
                execution.broadcast_response_hash = observed_hash
            execution.recovery_status = "pending"
            execution.recovery_error = None
            return False

        replacement = observation.replacement_transaction
        if replacement is not None:
            replacement_hash = self._transaction_hash(replacement)
            token = await self.session.get(SupportedToken, quote.asset_token_id)
            if (
                replacement_hash is None
                or token is None
                or network is None
                or execution.network_id != network.id
                or quote.maximum_network_fee is None
                or not self._matches_execution_identity(
                    replacement,
                    sender=execution.sender_address,
                    nonce=execution.nonce,
                    tx_hash=replacement_hash,
                )
                or not self._matches_approved_replacement(
                    replacement,
                    recipient=quote.recipient_address or "",
                    amount=Decimal(str(quote.amount)),
                    maximum_fee=Decimal(str(quote.maximum_network_fee)),
                    asset=token,
                    chain_id=network.chain_id,
                )
            ):
                execution.recovery_status = "manual_review"
                execution.recovery_error = (
                    "Ethereum sender/nonce was consumed by an unapproved replacement"
                )
                return False
            if (
                execution.replacement_tx_hash is not None
                and execution.replacement_tx_hash.lower()
                != replacement_hash.lower()
            ):
                execution.recovery_status = "manual_review"
                execution.recovery_error = (
                    "More than one Ethereum replacement hash was observed"
                )
                return False
            execution.replacement_tx_hash = replacement_hash
            transaction.tx_hash = replacement_hash
            execution.recovery_status = "replaced"
            execution.recovery_error = None
            return False

        if observation.nonce_consumed:
            execution.recovery_status = "manual_review"
            execution.recovery_error = (
                "Ethereum sender nonce was consumed but no matching transaction was found"
                if observation.replacement_scan_complete
                else "Ethereum replacement scan exceeded its configured block range"
            )
            return False

        attempted_at = execution.broadcast_attempted_at
        if attempted_at is not None and attempted_at.tzinfo is None:
            attempted_at = attempted_at.replace(tzinfo=UTC)
        if (
            observation.absent_from_all_configured_mempools
            and attempted_at is not None
            and now - attempted_at
            >= timedelta(
                seconds=self.settings.ethereum_withdrawal_drop_timeout_seconds
            )
        ):
            execution.recovery_status = "dropped"
            execution.recovery_error = (
                "Transaction is absent from every configured provider; "
                "reservation retained pending verified outcome"
            )
            return False
        execution.recovery_status = "broadcast_uncertain"
        execution.recovery_error = None
        return False

    @staticmethod
    def _transaction_hash(transaction: dict[str, object]) -> str | None:
        value = transaction.get("hash")
        if isinstance(value, str) and value.startswith("0x"):
            return value
        if isinstance(value, (bytes, bytearray)):
            return Web3.to_hex(value)
        return None

    @classmethod
    def _matches_execution_identity(
        cls,
        transaction: dict[str, object],
        *,
        sender: str,
        nonce: int,
        tx_hash: str,
    ) -> bool:
        observed_sender = transaction.get("from")
        observed_nonce = transaction.get("nonce")
        observed_hash = cls._transaction_hash(transaction)
        return (
            isinstance(observed_sender, str)
            and observed_sender.lower() == sender.lower()
            and observed_nonce == nonce
            and observed_hash is not None
            and observed_hash.lower() == tx_hash.lower()
        )

    @staticmethod
    def _matches_approved_replacement(
        transaction: dict[str, object],
        *,
        recipient: str,
        amount: Decimal,
        maximum_fee: Decimal,
        asset: SupportedToken,
        chain_id: int,
    ) -> bool:
        if transaction.get("chainId") != chain_id or not recipient or maximum_fee <= 0:
            return False
        scaled_amount = amount.scaleb(asset.decimals)
        if (
            not scaled_amount.is_finite()
            or scaled_amount <= 0
            or scaled_amount != scaled_amount.to_integral_value()
        ):
            return False
        try:
            amount_base_units = int(scaled_amount)
            transaction_to = transaction.get("to")
            transaction_value = int(transaction.get("value", 0))
            tx_input = transaction.get("input", transaction.get("data", b""))
            if isinstance(tx_input, str):
                tx_input = bytes.fromhex(tx_input.removeprefix("0x"))
            if not isinstance(tx_input, (bytes, bytearray)):
                return False
            if asset.kind == AssetKind.NATIVE:
                expected_to = recipient.lower()
                expected_value = amount_base_units
                expected_input = b""
            elif asset.kind == AssetKind.ERC20 and asset.contract_address:
                recipient_bytes = bytes.fromhex(
                    Web3.to_checksum_address(recipient)[2:]
                )
                expected_input = (
                    bytes.fromhex("a9059cbb")
                    + b"\x00" * 12
                    + recipient_bytes
                    + amount_base_units.to_bytes(32, "big")
                )
                expected_to = asset.contract_address.lower()
                expected_value = 0
            else:
                return False
            gas = int(transaction.get("gas", 0))
            fee_per_gas = int(
                transaction.get(
                    "maxFeePerGas",
                    transaction.get("gasPrice", 0),
                )
            )
            priority_fee = int(transaction.get("maxPriorityFeePerGas", 0))
            if (
                not isinstance(transaction_to, str)
                or transaction_to.lower() != expected_to
                or transaction_value != expected_value
                or bytes(tx_input) != expected_input
                or gas <= 0
                or fee_per_gas <= 0
                or priority_fee > fee_per_gas
            ):
                return False
            maximum_fee_base_units = int(maximum_fee * Decimal(10**18))
            return gas * fee_per_gas <= maximum_fee_base_units
        except (OverflowError, TypeError, ValueError):
            return False

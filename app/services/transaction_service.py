"""Create and broadcast real withdrawals with idempotency and limits."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.services.registry import AdapterRegistry
from app.core import financial_execution
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.mainnet_networks import (
    evm_mainnet_identity,
    is_evm_mainnet_network,
    is_solana_mainnet_network,
)
from app.database.enums import AssetKind, TxDirection, TxStatus
from app.database.models import (
    EthereumWithdrawalExecution,
    FinancialOperation,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    User,
    Wallet,
    Withdrawal,
    WithdrawalRequest,
    WithdrawalReviewDecision,
)
from app.database.repositories import AuditRepository, NetworkRepository, TransactionRepository
from app.services.financial_ledger_service import (
    FinancialLedgerConflict,
    FinancialLedgerService,
)
from app.services.limits_service import LimitsService
from app.services.mainnet_asset_registry import (
    asset_route_for,
    asset_route_identity_matches,
    asset_route_matches,
)
from app.services.price_service import PriceService
from app.services.transfer_quote_service import (
    TransferQuoteIntegrityError,
    TransferQuoteService,
)
from app.services.wallet_service import WalletService

logger = get_logger(__name__)


class BroadcastOutcomeUncertainError(ValueError):
    """The transaction may have reached the network and must not be resent."""


class TransactionService:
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
        self.prices = prices
        self.networks = NetworkRepository(session)
        self.txs = TransactionRepository(session)
        self.wallets = WalletService(session, settings, adapters)
        self.limits = LimitsService(session, settings)
        self.audit = AuditRepository(session)

    @staticmethod
    def validate_wallet_route(
        wallet: Wallet,
        network: SupportedNetwork,
        token: SupportedToken,
        *,
        owner_id: int,
    ) -> None:
        if wallet.user_id != owner_id:
            raise PermissionError("Wallet does not belong to the authenticated user")
        WalletService.validate_wallet_route(
            wallet,
            network_id=network.id,
            asset_token_id=token.id,
        )
        if not wallet.is_active or wallet.status != "active":
            raise PermissionError("Wallet is not active")

    async def estimate_withdrawal(
        self,
        wallet: Wallet,
        network_key: str,
        symbol: str,
        to_address: str,
        amount: Decimal,
    ):
        TransferQuoteService._validate_amount(amount)
        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Unknown network")
        if is_solana_mainnet_network(network):
            raise ValueError(
                "Solana Mainnet withdrawals require the dedicated secure-signing lifecycle"
            )
        mainnet_identity = evm_mainnet_identity(network.key)
        if mainnet_identity is not None:
            mainnet_quote_preview = (
                is_evm_mainnet_network(network)
                and not network.is_active
                and self.settings.is_testnet
            )
            if (
                not is_evm_mainnet_network(network)
                or not mainnet_quote_preview
                and (not network.is_active or self.settings.is_testnet)
            ):
                raise ValueError(
                    f"{network.name} is unavailable in the configured network mode"
                )
        elif network.network_family != "tron" and (
            not network.is_active
            or network.is_testnet != self.settings.is_testnet
        ):
            raise ValueError("Network is unavailable in the configured network mode")
        if network.network_family == "tron":
            if (
                network.key != "tron_shasta"
                or not self.settings.is_testnet
                or not network.is_testnet
                or not network.is_active
                or network.chain_id is not None
            ):
                raise ValueError("TRON withdrawals are available only on active Shasta testnet")
        token = await self.networks.get_token(network.id, symbol)
        if token is None:
            raise ValueError("Unknown asset")
        if (
            isinstance(getattr(token, "decimals", None), bool)
            or not isinstance(getattr(token, "decimals", None), int)
        ):
            raise ValueError("Unknown asset")
        TransferQuoteService._validate_token_precision(amount, token)
        if mainnet_identity is not None:
            route = asset_route_for(
                mainnet_identity[0],
                token.symbol,
                self.settings,
            )
            route_matches = (
                asset_route_identity_matches
                if not network.is_active and self.settings.is_testnet
                else asset_route_matches
            )
            if not route_matches(
                route,
                kind=token.kind,
                contract_address=token.contract_address,
                decimals=token.decimals,
            ):
                raise ValueError(
                    "EVM Mainnet asset is disabled or incomplete in its registry"
                )
        if network.network_family == "tron":
            if token.kind == AssetKind.NATIVE:
                if (
                    token.symbol.upper() != "TRX"
                    or token.decimals != 6
                    or token.contract_address is not None
                ):
                    raise ValueError("Only native TRX is supported for native Shasta transfers")
            elif token.kind == AssetKind.TRC20:
                if (
                    token.symbol.upper() != "USDT"
                    or token.decimals != 6
                    or not token.contract_address
                ):
                    raise ValueError(
                        "Only configured six-decimal USDT TRC-20 is supported on Shasta"
                    )
            else:
                raise ValueError("Unsupported TRON asset standard")
        if token.kind == AssetKind.ERC20 and not token.contract_address:
            raise ValueError("Token contract is not configured for this network")
        if token.kind == AssetKind.ERC20 and network.network_family != "evm":
            raise ValueError("ERC-20 withdrawals require an EVM network")
        from_address = self.wallets.address_for_network(wallet, network.id)
        if not from_address:
            raise ValueError("No address for this network")

        adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
        checksum = adapter.validate_address(to_address)
        fee = await adapter.estimate_fee(
            from_address=from_address,
            to_address=checksum,
            value=amount,
            token_contract=(
                token.contract_address
                if token.kind in {AssetKind.ERC20, AssetKind.TRC20}
                else None
            ),
            token_decimals=token.decimals,
        )
        return network, token, from_address, checksum, fee

    async def estimate_solana_mainnet_withdrawal(
        self,
        wallet: Wallet,
        symbol: str,
        to_address: str,
        amount: Decimal,
    ):
        TransferQuoteService._validate_amount(amount)
        network = await self.networks.get_by_key("solana_mainnet")
        if (
            network is None
            or not is_solana_mainnet_network(network)
            or self.settings.is_testnet
        ):
            raise ValueError("Solana Mainnet withdrawal quote is unavailable")
        token = await self.networks.get_token(network.id, symbol.upper())
        if token is None or token.network_id != network.id:
            raise ValueError("Unknown Solana Mainnet asset")
        route = asset_route_for("solana_mainnet", token.symbol, self.settings)
        if not asset_route_identity_matches(
            route,
            kind=token.kind,
            contract_address=token.contract_address,
            decimals=token.decimals,
        ) or token.kind not in {AssetKind.NATIVE, AssetKind.SPL}:
            raise ValueError("Solana Mainnet asset identity is not configured")
        TransferQuoteService._validate_token_precision(amount, token)
        from_address = self.wallets.address_for_network(wallet, network.id)
        if not from_address:
            raise ValueError("No address for this Solana wallet")
        adapter = self.adapters.get(
            network.key,
            network.chain_id,
            network.native_symbol,
        )
        checksum = adapter.validate_address(to_address)
        fee = await adapter.estimate_fee(
            from_address=from_address,
            to_address=checksum,
            value=amount,
            token_contract=(
                token.contract_address if token.kind == AssetKind.SPL else None
            ),
            token_decimals=token.decimals,
        )
        return network, token, from_address, checksum, fee

    async def get_existing_withdrawal(
        self,
        *,
        idempotency_key: str,
        user_id: int,
        wallet: Wallet,
        network_key: str,
        symbol: str,
        to_address: str,
        amount: Decimal,
    ) -> Transaction | None:
        existing = await self.txs.get_by_idempotency(idempotency_key)
        if existing is None:
            return None

        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Unknown network")
        token = await self.networks.get_token(network.id, symbol.upper())
        if token is None:
            raise ValueError("Unknown asset")
        adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
        checksum = adapter.validate_address(to_address)
        if (
            existing.user_id != user_id
            or existing.wallet_id != wallet.id
            or existing.network_id != network.id
            or existing.token_id != token.id
            or existing.to_address != checksum
            or Decimal(str(existing.amount)) != amount
            or existing.direction != TxDirection.WITHDRAWAL
        ):
            raise ValueError("Idempotency key is already bound to another withdrawal")
        return existing

    async def create_and_broadcast(
        self,
        *,
        user_id: int,
        wallet: Wallet,
        network_key: str,
        symbol: str,
        to_address: str,
        amount: Decimal,
        idempotency_key: str,
        block_other_pending_withdrawals: bool = True,
        transfer_quote_id: UUID | None = None,
        financial_operation_id: UUID | None = None,
    ) -> Transaction:
        if self.settings.is_testnet:
            financial_execution.assert_testnet_execution_enabled(self.settings)
        else:
            financial_execution.assert_financial_execution_allowed(
                "Mainnet reviewed withdrawal"
            )
        self.wallets.validate_financial_wallet(wallet, user_id=user_id)

        if transfer_quote_id is None or financial_operation_id is None:
            raise ValueError(
                "This withdrawal requires a reviewed quote and ledger reservation"
            )
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("A non-empty idempotency key is required")
        if len(idempotency_key) > 128:
            raise ValueError("Idempotency key must be at most 128 characters")
        key = idempotency_key
        reviewed_quote, financial_operation = await self._validate_reviewed_quote(
            transfer_quote_id=transfer_quote_id,
            financial_operation_id=financial_operation_id,
            user_id=user_id,
            wallet=wallet,
            network_key=network_key,
            symbol=symbol,
            to_address=to_address,
            amount=amount,
            idempotency_key=key,
        )
        existing = await self.get_existing_withdrawal(
            idempotency_key=key,
            user_id=user_id,
            wallet=wallet,
            network_key=network_key,
            symbol=symbol,
            to_address=to_address,
            amount=amount,
        )
        if existing:
            if existing.transfer_quote_id != reviewed_quote.id:
                raise ValueError("Idempotency key is bound to another reviewed quote")
            return existing

        existing_for_quote = await self.session.scalar(
            select(Transaction).where(
                Transaction.transfer_quote_id == reviewed_quote.id
            )
        )
        if existing_for_quote is not None:
            if (
                existing_for_quote.user_id != user_id
                or existing_for_quote.wallet_id != wallet.id
                or existing_for_quote.network_id != reviewed_quote.network_id
                or existing_for_quote.token_id != reviewed_quote.asset_token_id
                or existing_for_quote.direction != TxDirection.WITHDRAWAL
                or Decimal(str(existing_for_quote.amount)) != amount
                or existing_for_quote.to_address != reviewed_quote.recipient_address
            ):
                raise ValueError(
                    "Persisted transaction identity does not match its reviewed quote"
                )
            return existing_for_quote
        if financial_operation.status != "reserved":
            raise ValueError(
                "An uncertain withdrawal cannot be submitted again"
            )

        network, token, from_address, checksum, fee = await self.estimate_withdrawal(
            wallet, network_key, symbol, to_address, amount
        )
        if not self.settings.is_testnet:
            financial_execution.assert_mainnet_broadcast_allowed(
                "Mainnet reviewed withdrawal"
            )
        elif is_evm_mainnet_network(network):
            financial_execution.assert_financial_execution_allowed(
                "EVM Mainnet reviewed withdrawal"
            )
        else:
            financial_execution.assert_testnet_execution_allowed(
                self.settings,
                network_key=network.key,
                network_is_testnet=network.is_testnet,
                chain_id=network.chain_id,
            )
        amount_usd = Decimal(str(reviewed_quote.amount_usd))
        maximum_network_fee = Decimal(str(reviewed_quote.maximum_network_fee))
        if fee.estimated_fee_native > maximum_network_fee:
            raise ValueError(
                "Current network fee exceeds the approved quote maximum"
            )
        if amount_usd <= 0:
            raise ValueError("Calculated USD amount must be positive")

        await self.session.execute(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        existing = await self.get_existing_withdrawal(
            idempotency_key=key,
            user_id=user_id,
            wallet=wallet,
            network_key=network_key,
            symbol=symbol,
            to_address=to_address,
            amount=amount,
        )
        if existing:
            if existing.transfer_quote_id != reviewed_quote.id:
                raise ValueError("Idempotency key is bound to another reviewed quote")
            return existing
        if block_other_pending_withdrawals:
            pending = await self.txs.get_unresolved_withdrawal_for_user(
                user_id=user_id,
                exclude_idempotency_key=key,
            )
            if pending is not None:
                raise ValueError(
                    "Another withdrawal is awaiting reconciliation; do not retry with a new key"
                )
        unresolved = await self.txs.get_unresolved_withdrawal(
            user_id=user_id,
            wallet_id=wallet.id,
            network_id=network.id,
            token_id=token.id,
            to_address=checksum,
            amount=amount,
        )
        if unresolved is not None:
            raise ValueError(
                "A matching withdrawal is still pending reconciliation; do not retry"
            )
        await self.limits.assert_can_withdraw(
            user_id=user_id,
            to_address=to_address,
            amount=amount,
            amount_usd=amount_usd,
        )

        # Balance checks
        adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
        if token.kind == AssetKind.NATIVE:
            balance = await adapter.get_balance(from_address)
            if balance < amount + fee.estimated_fee_native:
                raise ValueError("Insufficient balance for amount + network fee")
        else:
            assert token.contract_address
            balance = await adapter.get_token_balance(
                from_address, token.contract_address, token.decimals
            )
            if balance < amount:
                raise ValueError("Insufficient token balance")
            native = await adapter.get_balance(from_address)
            if native < fee.estimated_fee_native:
                raise ValueError("Insufficient native token for gas")

        request = WithdrawalRequest(
            user_id=user_id,
            wallet_id=wallet.id,
            network_id=network.id,
            token_id=token.id,
            to_address=checksum,
            amount=amount,
            amount_usd=amount_usd,
            status=TxStatus.PENDING,
            idempotency_key=key,
            estimated_fee=fee.estimated_fee_native,
        )
        self.session.add(request)
        await self.session.flush()

        tx = Transaction(
            user_id=user_id,
            wallet_id=wallet.id,
            network_id=network.id,
            token_id=token.id,
            direction=TxDirection.WITHDRAWAL,
            status=TxStatus.CREATED,
            amount=amount,
            amount_usd=amount_usd,
            fee_amount=fee.estimated_fee_native,
            network_fee_usd=Decimal(str(reviewed_quote.estimated_network_fee_usd)),
            transfer_quote_id=reviewed_quote.id,
            service_fee_token_id=reviewed_quote.fee_token_id,
            service_fee_amount=Decimal(str(reviewed_quote.platform_fee_amount)),
            service_fee_usd=Decimal(str(reviewed_quote.platform_fee_usd)),
            asset_symbol=token.symbol,
            from_address=from_address,
            to_address=checksum,
            confirmations=0,
            idempotency_key=key,
        )
        await self.txs.add(tx)
        self.session.add(Withdrawal(transaction_id=tx.id, request_id=request.id))
        await self.session.commit()

        private_key = ""
        signed_hash_persisted = False
        async def persist_signed_hash(
            tx_hash: str,
            expiration_or_nonce: int | None = None,
            signer_id: str | None = None,
        ) -> None:
            nonlocal signed_hash_persisted
            current_status = await self.session.scalar(
                select(Transaction.status)
                .where(Transaction.id == tx.id)
                .with_for_update()
            )
            if current_status not in {
                TxStatus.CREATED,
                TxStatus.PENDING,
                TxStatus.SIGNED,
            }:
                raise RuntimeError(
                    "Withdrawal is no longer pending and cannot be broadcast"
                )
            tx.status = TxStatus.SIGNED
            if is_evm_mainnet_network(network):
                if (
                    isinstance(expiration_or_nonce, bool)
                    or not isinstance(expiration_or_nonce, int)
                    or expiration_or_nonce < 0
                    or not isinstance(signer_id, str)
                    or not signer_id.strip()
                ):
                    raise ValueError(
                        "Signed EVM transaction metadata is invalid"
                    )
                execution = await self.session.scalar(
                    select(EthereumWithdrawalExecution)
                    .where(
                        EthereumWithdrawalExecution.operation_id
                        == financial_operation.id
                    )
                    .with_for_update()
                )
                if (
                    execution is None
                    or execution.transaction_id != tx.id
                    or execution.sender_address.lower()
                    != (tx.from_address or "").lower()
                    or execution.chain_id != network.chain_id
                    or execution.signed_transaction_hash is not None
                    or execution.nonce is not None
                    or execution.recovery_status != "signing"
                ):
                    raise FinancialLedgerConflict(
                        "EVM signed transaction has no matching persisted intent"
                    )
                execution.nonce = expiration_or_nonce
                execution.signed_transaction_hash = tx_hash
                execution.signer_id = signer_id.strip()
                execution.recovery_status = "prepared"
            elif expiration_or_nonce is not None and (
                isinstance(expiration_or_nonce, bool)
                or not isinstance(expiration_or_nonce, int)
                or expiration_or_nonce <= 0
            ):
                raise ValueError("Signed transaction expiration is invalid")
            tx.tx_hash = tx_hash
            tx.tx_expiration_ms = (
                None if is_evm_mainnet_network(network) else expiration_or_nonce
            )
            await self.session.commit()
            signed_hash_persisted = True

        try:
            if is_evm_mainnet_network(network):
                from app.services.ethereum_mainnet_withdrawal import (
                    EthereumMainnetWithdrawalBroadcaster,
                )

                result = await EthereumMainnetWithdrawalBroadcaster(
                    self.session,
                    self.settings,
                    self.wallets,
                ).broadcast(
                    quote_id=reviewed_quote.id,
                    operation_id=financial_operation.id,
                    transaction_id=tx.id,
                    adapter=adapter,
                    on_signed=persist_signed_hash,
                )
            elif network.network_family == "tron":
                private_key = self.wallets.unlock_tron_key(wallet)
            elif network.network_family == "solana":
                private_key = self.wallets.unlock_solana_key(wallet)
            else:
                private_key = self.wallets.unlock_private_key(wallet)
            if not is_evm_mainnet_network(network):
                send_args = {
                    "private_key": private_key,
                    "to_address": checksum,
                    "value": amount,
                    "token_contract": token.contract_address
                    if token.kind in {AssetKind.ERC20, AssetKind.TRC20}
                    else None,
                    "token_decimals": token.decimals,
                    "on_signed": persist_signed_hash,
                    "execution_settings": self.settings,
                }
                send_args["maximum_fee_native"] = maximum_network_fee
                if network.network_family == "tron":
                    result = await adapter.send_transaction(
                        from_address=from_address,
                        **send_args,
                    )
                else:
                    get_pending_nonce = getattr(adapter, "get_pending_nonce", None)
                    if network.network_family == "evm" and callable(get_pending_nonce):
                        from app.services.evm_nonce_service import EvmNonceService

                        tx.status = TxStatus.PENDING
                        await self.session.flush()
                        rpc_nonce = await get_pending_nonce(from_address)
                        send_args["nonce"] = await EvmNonceService(self.session).reserve(
                            network_id=network.id,
                            sender_address=from_address,
                            rpc_pending_nonce=rpc_nonce,
                        )
                    result = await adapter.send_transaction(**send_args)
            if tx.tx_hash is not None and tx.tx_hash.lower() != result.tx_hash.lower():
                raise RuntimeError("Broadcast transaction hash changed after signing")
        except Exception as exc:
            uncertain_broadcast = signed_hash_persisted
            if is_evm_mainnet_network(network):
                execution = await self.session.scalar(
                    select(EthereumWithdrawalExecution)
                    .where(
                        EthereumWithdrawalExecution.operation_id
                        == financial_operation.id
                    )
                )
                if (
                    execution is not None
                    and execution.broadcast_attempt_count == 0
                    and execution.recovery_status in {"signing", "prepared"}
                ):
                    await self.audit.add(
                        user_id,
                        "withdrawal_signing_already_in_progress",
                        f"tx_id={tx.id}",
                    )
                    await self.session.commit()
                    return tx
                uncertain_broadcast = (
                    execution is not None
                    and execution.broadcast_attempt_count == 1
                )
            if uncertain_broadcast:
                tx.status = TxStatus.PENDING
                tx.error_message = (
                    "EVM Mainnet broadcast outcome is uncertain; reconcile by hash"
                    if is_evm_mainnet_network(network)
                    else f"Broadcast outcome uncertain: {str(exc)[:420]}"
                )
                request.status = TxStatus.PENDING
                action = "withdrawal_broadcast_uncertain"
                message = "Broadcast outcome uncertain; do not retry"
            else:
                tx.status = TxStatus.FAILED
                tx.error_message = (
                    "EVM Mainnet broadcast was not started"
                    if is_evm_mainnet_network(network)
                    else f"Broadcast was not started: {str(exc)[:420]}"
                )
                request.status = TxStatus.FAILED
                action = "withdrawal_broadcast_not_started"
                message = "Transaction was not broadcast; create a new quote to retry"
            await self.audit.add(user_id, action, f"tx_id={tx.id}")
            await self.session.commit()
            error_type = (
                BroadcastOutcomeUncertainError
                if uncertain_broadcast
                else ValueError
            )
            raise error_type(f"{message}: {self._humanize_error(exc)}") from exc
        finally:
            private_key = ""  # noqa: F841 — drop reference ASAP

        tx.tx_hash = result.tx_hash
        tx.status = TxStatus.BROADCASTED
        request.status = TxStatus.CONFIRMING
        await self.audit.add(user_id, "withdrawal_broadcast", f"tx_hash={result.tx_hash}")
        await self.session.commit()
        logger.info("withdrawal_broadcast", tx_id=tx.id, network=network_key)
        return tx

    async def _validate_reviewed_quote(
        self,
        *,
        transfer_quote_id: UUID,
        financial_operation_id: UUID,
        user_id: int,
        wallet: Wallet,
        network_key: str,
        symbol: str,
        to_address: str,
        amount: Decimal,
        idempotency_key: str,
    ) -> tuple[TransferQuote, FinancialOperation]:
        quote = await self.session.scalar(
            select(TransferQuote).where(
                TransferQuote.id == transfer_quote_id,
                TransferQuote.user_id == user_id,
            )
        )
        if quote is None:
            raise ValueError("Reviewed withdrawal quote was not found")
        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
        network_fee_token = (
            await self.session.get(
                SupportedToken,
                quote.network_fee_token_id,
            )
            if quote.network_fee_token_id is not None
            else None
        )
        if network is None or token is None or fee_token is None:
            raise ValueError("Reviewed withdrawal quote references missing assets")
        try:
            TransferQuoteService.validate_quote_snapshot(
                quote,
                network=network,
                token=token,
                fee_token=fee_token,
                network_fee_token=network_fee_token,
            )
        except TransferQuoteIntegrityError as exc:
            raise ValueError("Reviewed withdrawal quote failed integrity validation") from exc

        operation = await self.session.scalar(
            select(FinancialOperation).where(
                FinancialOperation.id == financial_operation_id,
                FinancialOperation.quote_id == quote.id,
                FinancialOperation.operation_type == "withdrawal",
                FinancialOperation.status.in_(("reserved", "uncertain")),
                FinancialOperation.review_status == "approved",
            )
        )
        supported_review_network = (
            network is not None
            and network.network_family in {"evm", "solana"}
        ) or (
            network is not None
            and network.key == "tron_shasta"
            and network.network_family == "tron"
        )
        network_mode_matches = (
            network is not None
            and (
                (
                    is_evm_mainnet_network(network)
                    and not self.settings.is_testnet
                )
                or (
                    not is_evm_mainnet_network(network)
                    and network.is_testnet
                    and self.settings.is_testnet
                )
            )
        )
        adapter = self.adapters.get(
            network.key,
            network.chain_id,
            network.native_symbol,
        )
        if (
            operation is None
            or quote.operation_type != "withdrawal"
            or quote.status != "confirmed"
            or quote.wallet_id != wallet.id
            or not supported_review_network
            or not network.is_active
            or not network_mode_matches
            or network.key != network_key
            or token.symbol.upper() != symbol.upper()
            or fee_token.symbol.upper() != "USDT"
            or fee_token.decimals != 6
            or (
                network.key == "tron_shasta"
                and (
                    token.kind != AssetKind.TRC20
                    or token.symbol.upper() != "USDT"
                    or token.decimals != 6
                    or not token.contract_address
                )
            )
            or Decimal(str(quote.amount)) != amount
            or quote.recipient_address != adapter.validate_address(to_address)
            or idempotency_key != f"reviewed-withdrawal:{quote.id}"
            or quote.maximum_network_fee is None
        ):
            raise ValueError("Withdrawal request does not match its approved quote")
        decision = await self.session.scalar(
            select(WithdrawalReviewDecision.id).where(
                WithdrawalReviewDecision.operation_id == financial_operation_id,
                WithdrawalReviewDecision.action == "approved",
            )
        )
        if decision is None:
            raise ValueError("An approved admin review decision is required")
        try:
            await FinancialLedgerService(
                self.session
            ).assert_reviewed_withdrawal_reservation(
                operation_id=financial_operation_id,
                quote_id=quote.id,
            )
        except FinancialLedgerConflict as exc:
            raise ValueError(
                "A valid principal and fee ledger reservation is required"
            ) from exc
        return quote, operation

    @staticmethod
    def _humanize_error(exc: Exception) -> str:
        text = str(exc).lower()
        if "insufficient" in text and ("gas" in text or "native" in text):
            return "Не хватает монеты сети на комиссию"
        if "insufficient funds" in text or "insufficient" in text:
            return "Недостаточно средств для этой операции"
        if "nonce" in text:
            return "Сеть ещё обрабатывает предыдущую отправку. Подождите немного и повторите"
        if "gas" in text:
            return "Не удалось рассчитать комиссию сети. Проверьте баланс и повторите"
        if "timeout" in text:
            return "Сеть не ответила вовремя. Попробуйте ещё раз"
        return "Не удалось отправить транзакцию. Попробуйте ещё раз"

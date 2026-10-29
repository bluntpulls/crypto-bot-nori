"""Create and broadcast real withdrawals with idempotency and limits."""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.logging import get_logger
from app.database.enums import AssetKind, TxDirection, TxStatus, WalletMode
from app.database.models import Transaction, Wallet, Withdrawal, WithdrawalRequest
from app.database.repositories import AuditRepository, NetworkRepository, TransactionRepository
from app.services.limits_service import LimitsService
from app.services.price_service import PriceService
from app.services.wallet_service import WalletService

logger = get_logger(__name__)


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

    async def estimate_withdrawal(
        self,
        wallet: Wallet,
        network_key: str,
        symbol: str,
        to_address: str,
        amount: Decimal,
    ):
        network = await self.networks.get_by_key(network_key)
        if network is None:
            raise ValueError("Unknown network")
        token = await self.networks.get_token(network.id, symbol)
        if token is None:
            raise ValueError("Unknown asset")
        if token.kind == AssetKind.ERC20 and not token.contract_address:
            raise ValueError("Token contract is not configured for this network")

        from_address = self.wallets.address_for_network(wallet, network.id)
        if not from_address:
            raise ValueError("No address for this network")

        adapter = self.adapters.get(network.key, network.chain_id, network.native_symbol)
        checksum = adapter.validate_address(to_address)
        fee = await adapter.estimate_fee(
            from_address=from_address,
            to_address=checksum,
            value=amount,
            token_contract=token.contract_address if token.kind == AssetKind.ERC20 else None,
            token_decimals=token.decimals,
        )
        return network, token, from_address, checksum, fee

    async def create_and_broadcast(
        self,
        *,
        user_id: int,
        wallet: Wallet,
        network_key: str,
        symbol: str,
        to_address: str,
        amount: Decimal,
        idempotency_key: str | None = None,
        amount_usd: Decimal = Decimal("0"),
    ) -> Transaction:
        if wallet.mode != WalletMode.CUSTODIAL:
            raise PermissionError("Watch-only wallets cannot send")
        if not self.settings.custodial_enabled:
            raise PermissionError("Custodial withdrawals are disabled")

        key = idempotency_key or str(uuid.uuid4())
        existing = await self.txs.get_by_idempotency(key)
        if existing:
            return existing

        await self.limits.assert_can_withdraw(
            user_id=user_id,
            to_address=to_address,
            amount=amount,
            amount_usd=amount_usd,
        )

        network, token, from_address, checksum, fee = await self.estimate_withdrawal(
            wallet, network_key, symbol, to_address, amount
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
            status=TxStatus.PENDING,
            amount=amount,
            fee_amount=fee.estimated_fee_native,
            asset_symbol=token.symbol,
            from_address=from_address,
            to_address=checksum,
            confirmations=0,
            idempotency_key=key,
        )
        await self.txs.add(tx)
        self.session.add(Withdrawal(transaction_id=tx.id, request_id=request.id))
        await self.session.commit()

        if network.key == "solana":
            private_key = self.wallets.unlock_solana_key(wallet)
        else:
            private_key = self.wallets.unlock_private_key(wallet)
        try:
            result = await adapter.send_transaction(
                private_key=private_key,
                to_address=checksum,
                value=amount,
                token_contract=token.contract_address if token.kind == AssetKind.ERC20 else None,
                token_decimals=token.decimals,
            )
        except Exception as exc:
            tx.status = TxStatus.FAILED
            tx.error_message = str(exc)[:500]
            request.status = TxStatus.FAILED
            await self.session.commit()
            await self.audit.add(user_id, "withdrawal_failed", f"tx_id={tx.id}")
            raise ValueError(self._humanize_error(exc)) from exc
        finally:
            private_key = ""  # noqa: F841 — drop reference ASAP

        tx.tx_hash = result.tx_hash
        tx.status = TxStatus.CONFIRMING
        request.status = TxStatus.CONFIRMING
        await self.audit.add(user_id, "withdrawal_broadcast", f"tx_hash={result.tx_hash}")
        await self.session.commit()
        logger.info("withdrawal_broadcast", tx_id=tx.id, network=network_key)
        return tx

    @staticmethod
    def _humanize_error(exc: Exception) -> str:
        text = str(exc).lower()
        if "insufficient funds" in text or "insufficient" in text:
            return "Insufficient funds for this transaction"
        if "nonce" in text:
            return "Nonce conflict. Please try again in a moment"
        if "gas" in text:
            return "Gas estimation failed. Check balance and try again"
        if "timeout" in text:
            return "RPC timeout. Please try again"
        return "Transaction could not be broadcast. Please try again"

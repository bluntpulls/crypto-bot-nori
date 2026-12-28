"""Create and retrieve immutable, non-executable transfer quotes."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.blockchain.services.registry import AdapterRegistry
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.mainnet_networks import (
    is_evm_mainnet_network,
    is_solana_mainnet_network,
)
from app.database.enums import AssetKind, CheckStatus, UserStatus
from app.database.models import (
    FinancialOperation,
    PaymentCheck,
    PaymentCheckClaim,
    SolanaWithdrawalAuditEvent,
    SolanaWithdrawalIntent,
    SupportedNetwork,
    SupportedToken,
    Transaction,
    TransferQuote,
    TronWithdrawalIntent,
    User,
    Wallet,
    WalletAddress,
)
from app.database.repositories import NetworkRepository, WalletRepository
from app.services.customer_asset_policy import is_supported_customer_usdt
from app.services.fee_policy_service import (
    LEGACY_PLATFORM_FEE_USDT,
    FeePolicyService,
    FeeRuleIntegrityError,
    calculate_service_fee_usd,
    validate_fee_configuration,
)
from app.services.financial_history import tron_withdrawal_execution_status
from app.services.ledger_service import LedgerService
from app.services.price_service import PriceService, VerifiedPrice
from app.services.wallet_service import WalletService

if TYPE_CHECKING:
    from app.services.tron_withdrawal import TronResourceSnapshot, TronTransferCall

logger = get_logger(__name__)

POLICY_VERSION = "stage2.5.2-usdt20-min40usdt-v2"
FEE_MODE = "active"
PLATFORM_FEE_USDT = LEGACY_PLATFORM_FEE_USDT
MINIMUM_TRANSFER_USD = Decimal("40")
MINIMUM_TRON_USDT_WITHDRAWAL = Decimal("40")
QUOTE_TTL_SECONDS = 300
USD_QUANTUM = Decimal("0.000000000000000001")
NATIVE_PRICE_IDS_BY_SYMBOL = {
    "BNB": "binancecoin",
    "ETH": "ethereum",
    "POL": "polygon-ecosystem-token",
    "SOL": "solana",
    "TRX": "tron",
}


def enforce_minimum_policy(
    *,
    amount: Decimal,
    amount_usd: Decimal,
    operation_type: str,
    network_key: str,
    symbol: str,
) -> None:
    if (
        operation_type == "withdrawal"
        and network_key == "tron_mainnet"
        and symbol.upper() == "USDT"
    ):
        if amount < MINIMUM_TRON_USDT_WITHDRAWAL:
            raise ValueError("TRON USDT withdrawal principal must be at least 40 USDT")
        return
    if amount_usd < MINIMUM_TRANSFER_USD:
        raise ValueError("Transfer amount must be at least 40 USD equivalent")


def validate_tron_mainnet_fee_reserve(
    *,
    asset_symbol: str,
    principal: Decimal,
    maximum_network_fee: Decimal | None,
    available_trx: Decimal,
) -> dict[str, object]:
    symbol = asset_symbol.upper()
    if (
        symbol not in {"TRX", "USDT"}
        or maximum_network_fee is None
        or not principal.is_finite()
        or principal <= 0
        or not maximum_network_fee.is_finite()
        or maximum_network_fee <= 0
        or not available_trx.is_finite()
        or available_trx < 0
    ):
        raise ValueError("TRON Mainnet withdrawal fee reserve is invalid")
    required = maximum_network_fee + (
        principal if symbol == "TRX" else Decimal("0")
    )
    if available_trx < required:
        reserve_description = (
            "principal plus reserved network fee"
            if symbol == "TRX"
            else "reserved network fee"
        )
        raise ValueError(
            f"Insufficient posted TRX balance for {reserve_description}"
        )
    return {
        "asset": "TRX",
        "required": format(required, "f"),
        "available": format(available_trx, "f"),
        "sources": ["financial_journal"],
    }


class TransferQuoteUnavailable(RuntimeError):
    """A required current price, fee estimate, or balance could not be verified."""


class TransferQuoteIntegrityError(RuntimeError):
    """A persisted quote no longer matches its server-generated fingerprint."""


class TronWithdrawalResourceProvider(Protocol):
    async def snapshot_for_transfer(
        self,
        *,
        call: TronTransferCall,
        sender_address: str,
        maximum_fee_sun: int,
    ) -> TronResourceSnapshot:
        """Return independently cross-checked, read-only TRON resource data."""


class TransferQuoteService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        adapters: AdapterRegistry,
        prices: PriceService | None = None,
        tron_resource_provider: TronWithdrawalResourceProvider | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.adapters = adapters
        self.prices = prices
        self.tron_resource_provider = tron_resource_provider
        self.networks = NetworkRepository(session)
        self.wallets = WalletRepository(session)
        self.wallet_service = WalletService(session, settings, adapters)
        if prices is None:
            self.transactions = None
        else:
            from app.services.transaction_service import TransactionService

            self.transactions = TransactionService(session, settings, adapters, prices)

    async def create_payment_check_quote(
        self,
        *,
        user: User,
        wallet_id: int,
        network_key: str,
        symbol: str,
        amount: Decimal,
        recipient_address: str,
        idempotency_key: str,
    ) -> TransferQuote:
        return await self.create_quote(
            user=user,
            wallet_id=wallet_id,
            operation_type="withdrawal",
            network_key=network_key,
            symbol=symbol,
            amount=amount,
            recipient_address=recipient_address,
            idempotency_key=idempotency_key,
            _payment_check_payout=True,
            _commit=False,
        )

    async def create_quote(
        self,
        *,
        user: User,
        wallet_id: int,
        operation_type: Literal["withdrawal", "ledger_transfer"],
        network_key: str,
        symbol: str,
        amount: Decimal,
        recipient_address: str | None = None,
        recipient_username: str | None = None,
        idempotency_key: str | None = None,
        _payment_check_payout: bool = False,
        _commit: bool = True,
    ) -> TransferQuote:
        now = datetime.now(UTC)
        if self.prices is None or self.transactions is None:
            raise TransferQuoteUnavailable("Quote pricing is not configured")
        if _payment_check_payout and (
            operation_type != "withdrawal" or idempotency_key is None
        ):
            raise ValueError("Payment-check payout quotes require an idempotent withdrawal")
        if idempotency_key is not None and (
            not idempotency_key.strip() or len(idempotency_key) > 128
        ):
            raise ValueError("Idempotency key must be 1 to 128 characters")
        idempotency_key = idempotency_key.strip() if idempotency_key else None
        self._validate_amount(amount)
        if user.status != UserStatus.ACTIVE:
            raise PermissionError("User account is not eligible for financial operations")

        wallet = await self.wallets.get_owned(wallet_id, user.id)
        if wallet is None:
            raise LookupError("Wallet not found")
        wallet = self.wallet_service.validate_financial_wallet(wallet, user_id=user.id)
        network = await self.networks.get_by_key(network_key.lower())
        is_tron_mainnet_preview = (
            network is not None
            and operation_type == "withdrawal"
            and network.key == "tron_mainnet"
            and network.network_family == "tron"
            and network.chain_id is None
            and not network.is_testnet
            and not network.is_active
        )
        is_evm_mainnet_preview = (
            network is not None
            and operation_type == "withdrawal"
            and is_evm_mainnet_network(network)
            and not network.is_active
            and self.settings.is_testnet
        )
        is_solana_mainnet_withdrawal = (
            network is not None
            and operation_type == "withdrawal"
            and is_solana_mainnet_network(network)
            and not self.settings.is_testnet
        )
        is_solana_mainnet_preview = (
            is_solana_mainnet_withdrawal
            and network is not None
            and not network.is_active
        )
        if (
            network is None
            or (
                not network.is_active
                and not (
                    is_tron_mainnet_preview
                    or is_evm_mainnet_preview
                    or is_solana_mainnet_preview
                )
            )
            or (
                network.is_testnet != self.settings.is_testnet
                and not (
                    is_tron_mainnet_preview
                    or is_evm_mainnet_preview
                    or is_solana_mainnet_preview
                )
            )
        ):
            raise ValueError("Unknown or inactive network")
        token = await self.networks.get_token(network.id, symbol.upper())
        if token is None:
            raise ValueError("Unknown asset for this network")
        if is_solana_mainnet_network(network) and not is_supported_customer_usdt(
            network,
            token,
            self.settings,
        ):
            raise ValueError("Only configured USDT routes are available to customers")
        WalletService.validate_wallet_route(
            wallet,
            network_id=network.id,
            asset_token_id=token.id,
        )
        self._validate_token_precision(amount, token)
        amount = self._canonical_amount(amount, token.decimals)

        recipient_id: int | None = None
        recipient_wallet_id: int | None = None
        canonical_address: str | None = None
        tron_resource_estimate: Any | None = None
        maximum_network_fee: Decimal | None = None
        maximum_network_fee_usd: Decimal | None = None
        solana_network_fee_balance_check: dict[str, object] | None = None
        solana_fee_estimate: Any | None = None
        quote_id = uuid4()
        if operation_type == "withdrawal":
            if not recipient_address or recipient_username:
                raise ValueError("A withdrawal quote requires exactly one recipient address")
            is_tron_mainnet = network.key == "tron_mainnet"
            if is_tron_mainnet:
                from app.core.tron_mainnet import (
                    TRON_MAINNET_USDT_CONTRACT,
                    TRON_MAINNET_USDT_DECIMALS,
                    validate_mainnet_trx_identity,
                    validate_mainnet_usdt_identity,
                )
                from app.services.tron_wallet import validate_tron_address
                from app.services.tron_withdrawal import (
                    TronNativeTransactionBuilder,
                    TronTrc20TransactionBuilder,
                )

                if (
                    not idempotency_key
                    or token.network_id != network.id
                    or not is_tron_mainnet_preview
                ):
                    raise ValueError(
                        "TRON Mainnet withdrawal quotes require an inactive official identity "
                        "and an idempotency key"
                    )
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
                    if (
                        token.kind != AssetKind.TRC20
                        or token.contract_address != TRON_MAINNET_USDT_CONTRACT
                        or token.decimals != TRON_MAINNET_USDT_DECIMALS
                    ):
                        raise ValueError(
                            "Only official six-decimal TRON Mainnet USDT is quotable"
                        )
                    call_builder = TronTrc20TransactionBuilder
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
                    call_builder = TronNativeTransactionBuilder
                else:
                    raise ValueError("Unsupported TRON Mainnet withdrawal asset")
                canonical_address = validate_tron_address(recipient_address.strip())
                existing = await self._find_idempotent_quote(
                    user_id=user.id,
                    wallet_id=wallet.id,
                    operation_type=operation_type,
                    network_id=network.id,
                    asset_token_id=token.id,
                    recipient_address=canonical_address,
                    recipient_user_id=None,
                    recipient_wallet_id=None,
                    amount=amount,
                    idempotency_key=idempotency_key,
                )
                if existing is not None:
                    return existing
                owner_address = await self._tron_owner_address(wallet.id)
                call = call_builder.build_transfer(
                    network=network,
                    token=token,
                    recipient_address=canonical_address,
                    amount=amount,
                    quote_id=quote_id,
                    wallet_id=wallet.id,
                )
                try:
                    provider = self.tron_resource_provider
                    if provider is None:
                        from app.blockchain.adapters.tron_withdrawal_resources import (
                            TronMainnetTrc20ResourceProvider,
                        )

                        provider = TronMainnetTrc20ResourceProvider.from_settings(
                            self.settings
                        )
                    snapshot = await provider.snapshot_for_transfer(
                        call=call,
                        sender_address=owner_address,
                        maximum_fee_sun=self.settings.tron_withdrawal_max_fee_sun,
                    )
                    from app.services.tron_withdrawal import (
                        TronTrc20ResourceEstimator,
                    )

                    tron_resource_estimate = TronTrc20ResourceEstimator.estimate(
                        snapshot,
                        maximum_fee_sun=self.settings.tron_withdrawal_max_fee_sun,
                        maximum_age_seconds=(
                            self.settings.tron_withdrawal_resource_max_age_seconds
                        ),
                        now=datetime.now(UTC),
                    )
                except (TimeoutError, OSError, ValueError, RuntimeError) as exc:
                    logger.warning(
                        "tron_withdrawal_resource_estimate_failed",
                        error_type=type(exc).__name__,
                    )
                    raise TransferQuoteUnavailable(
                        "TRON withdrawal resources could not be verified"
                    ) from exc
                network_fee_token = await self.networks.get_token(
                    network.id,
                    network.native_symbol.upper(),
                )
                if (
                    network_fee_token is None
                    or network_fee_token.symbol.upper() != "TRX"
                    or network_fee_token.decimals != 6
                    or network_fee_token.is_active
                ):
                    raise TransferQuoteIntegrityError(
                        "Inactive Mainnet TRX fee identity is missing or inconsistent"
                    )
                network_fee = tron_resource_estimate.estimated_fee_trx
                maximum_network_fee = tron_resource_estimate.maximum_fee_trx
                network_fee_price = await self._verified_price(network_fee_token)
                network_fee_usd = self._usd(
                    self._multiply(network_fee, network_fee_price.value_usd)
                )
                maximum_network_fee_usd = self._usd(
                    self._multiply(
                        maximum_network_fee,
                        network_fee_price.value_usd,
                    )
                )
            elif is_solana_mainnet_withdrawal:
                from app.services.mainnet_asset_registry import (
                    asset_route_for,
                    asset_route_identity_matches,
                )

                if not idempotency_key or token.kind not in {
                    AssetKind.NATIVE,
                    AssetKind.SPL,
                }:
                    raise ValueError(
                        "Solana Mainnet withdrawal quotes require an idempotency key "
                        "and a configured SOL or SPL asset"
                    )
                route = asset_route_for("solana_mainnet", token.symbol, self.settings)
                if not asset_route_identity_matches(
                    route,
                    kind=token.kind,
                    contract_address=token.contract_address,
                    decimals=token.decimals,
                ):
                    raise ValueError(
                        "Solana Mainnet asset identity is not configured"
                    )
                canonical_address = self.transactions.adapters.get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                ).validate_address(recipient_address.strip())
                existing = await self._find_idempotent_quote(
                    user_id=user.id,
                    wallet_id=wallet.id,
                    operation_type=operation_type,
                    network_id=network.id,
                    asset_token_id=token.id,
                    recipient_address=canonical_address,
                    recipient_user_id=None,
                    recipient_wallet_id=None,
                    amount=amount,
                    idempotency_key=idempotency_key,
                )
                if existing is not None:
                    return existing
                try:
                    (
                        estimated_network,
                        estimated_token,
                        _,
                        canonical_address,
                        estimate,
                    ) = await self.transactions.estimate_solana_mainnet_withdrawal(
                        wallet,
                        token.symbol,
                        canonical_address,
                        amount,
                    )
                    solana_fee_estimate = estimate
                except (TimeoutError, OSError, RuntimeError) as exc:
                    logger.warning(
                        "solana_withdrawal_fee_estimate_failed",
                        error_type=type(exc).__name__,
                    )
                    raise TransferQuoteUnavailable(
                        "Solana Mainnet withdrawal fees could not be verified"
                    ) from exc
                if (
                    estimated_network.id != network.id
                    or estimated_token.id != token.id
                    or estimate.native_symbol.upper() != "SOL"
                    or not estimate.estimated_fee_native.is_finite()
                    or estimate.estimated_fee_native <= 0
                ):
                    raise TransferQuoteIntegrityError(
                        "Solana Mainnet fee estimate does not match the quote"
                    )
                network_fee_token = await self.networks.get_token(network.id, "SOL")
                if (
                    network_fee_token is None
                    or network_fee_token.kind != AssetKind.NATIVE
                    or network_fee_token.decimals != 9
                    or network_fee_token.symbol.upper() != "SOL"
                ):
                    raise TransferQuoteIntegrityError(
                        "Solana Mainnet fee asset is missing or inconsistent"
                    )
                network_fee = self._canonical_amount(
                    estimate.estimated_fee_native,
                    network_fee_token.decimals,
                )
                maximum_network_fee = network_fee
                network_fee_price = await self._verified_price(network_fee_token)
                network_fee_usd = self._usd(
                    self._multiply(network_fee, network_fee_price.value_usd)
                )
                maximum_network_fee_usd = network_fee_usd
            elif network.key == "tron_shasta":
                if (
                    network.network_family != "tron"
                    or network.chain_id is not None
                    or not network.is_testnet
                    or token.symbol.upper() != "USDT"
                    or token.kind != AssetKind.TRC20
                    or not token.contract_address
                    or token.decimals != 6
                ):
                    raise ValueError(
                        "Shasta USDT TRC-20 route is not configured"
                    )
                from app.services.tron_wallet import validate_tron_address
                from app.services.tron_withdrawal import (
                    TronResourceEstimate,
                    TronTrc20TransactionBuilder,
                )

                canonical_address = validate_tron_address(
                    recipient_address.strip()
                )
                existing = await self._find_idempotent_quote(
                    user_id=user.id,
                    wallet_id=wallet.id,
                    operation_type=operation_type,
                    network_id=network.id,
                    asset_token_id=token.id,
                    recipient_address=canonical_address,
                    recipient_user_id=None,
                    recipient_wallet_id=None,
                    amount=amount,
                    idempotency_key=idempotency_key,
                )
                if existing is not None:
                    return existing
                owner_address = await self._tron_owner_address(wallet.id)
                call = TronTrc20TransactionBuilder.build_transfer(
                    network=network,
                    token=token,
                    recipient_address=canonical_address,
                    amount=amount,
                    quote_id=quote_id,
                    wallet_id=wallet.id,
                )
                adapter = self.adapters.get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                )
                try:
                    fee = await adapter.estimate_fee(
                        from_address=owner_address,
                        to_address=canonical_address,
                        value=amount,
                        token_contract=call.contract_address,
                        token_decimals=token.decimals,
                    )
                except (TimeoutError, OSError, ValueError, RuntimeError) as exc:
                    raise TransferQuoteUnavailable(
                        "Shasta USDT withdrawal resources could not be verified"
                    ) from exc
                if (
                    not fee.estimated_fee_sun
                    or fee.estimated_fee_sun < 0
                ):
                    raise TransferQuoteIntegrityError(
                        "Shasta USDT fee estimate is incomplete"
                    )
                maximum_fee_sun = min(
                    self.settings.tron_max_fee_sun,
                    self.settings.tron_withdrawal_max_fee_sun
                    if self.settings.tron_withdrawal_max_fee_sun > 0
                    else self.settings.tron_max_fee_sun,
                )
                now = datetime.now(UTC)
                tron_resource_estimate = TronResourceEstimate(
                    energy_required=fee.energy_required,
                    energy_available=fee.energy_available,
                    bandwidth_required=fee.bandwidth_required,
                    bandwidth_available=fee.bandwidth_available,
                    energy_fee_sun=0,
                    bandwidth_fee_sun=0,
                    estimated_fee_sun=fee.estimated_fee_sun,
                    maximum_fee_sun=maximum_fee_sun,
                    estimated_fee_trx=fee.estimated_fee_native,
                    maximum_fee_trx=Decimal(maximum_fee_sun).scaleb(-6),
                    estimated_fee_usd=None,
                    sender_account_active=True,
                    recipient_account_active=True,
                    activation_fee_sun=0,
                    provider_id="tronpy-shasta-adapter",
                    observed_at=now,
                    sender_trx_balance_sun=None,
                    chain_parameters_hash=None,
                )
                network_fee_token = await self.networks.get_token(
                    network.id,
                    "TRX",
                )
                if (
                    network_fee_token is None
                    or network_fee_token.symbol.upper() != "TRX"
                    or network_fee_token.decimals != 6
                    or not network_fee_token.is_active
                    or network_fee_token.kind != AssetKind.NATIVE
                ):
                    raise TransferQuoteIntegrityError(
                        "Shasta TRX fee identity is missing or inconsistent"
                    )
                network_fee = fee.estimated_fee_native
                maximum_network_fee = Decimal(maximum_fee_sun).scaleb(-6)
                network_fee_price = await self._verified_price(network_fee_token)
                network_fee_usd = self._usd(
                    self._multiply(network_fee, network_fee_price.value_usd)
                )
                maximum_network_fee_usd = self._usd(
                    self._multiply(
                        maximum_network_fee,
                        network_fee_price.value_usd,
                    )
                )
            elif network.network_family == "tron":
                raise ValueError("Unsupported TRON network")
            elif token.kind != AssetKind.NATIVE and not token.contract_address:
                raise ValueError("Token contract is not configured for this network")
            else:
                adapter = self.adapters.get(
                    network.key,
                    network.chain_id,
                    network.native_symbol,
                )
                try:
                    canonical_address = adapter.validate_address(recipient_address.strip())
                except ValueError as exc:
                    raise ValueError("Invalid recipient address") from exc
        elif operation_type == "ledger_transfer":
            if recipient_address or not recipient_username:
                raise ValueError("An internal quote requires exactly one recipient identifier")
            if token.symbol.upper() != "USDT":
                raise ValueError("Internal transfers are currently limited to USDT")
            if idempotency_key is None:
                raise ValueError("Internal transfer quotes require an idempotency key")
            recipient = await self._find_recipient(recipient_username)
            if recipient.id == user.id:
                raise ValueError("Cannot transfer to yourself")
            if recipient.status != UserStatus.ACTIVE:
                raise ValueError("Recipient user is not eligible for transfers")
            recipient_wallets = await self.wallets.list_for_user(recipient.id)
            selected_wallets = [
                candidate for candidate in recipient_wallets if candidate.is_selected
            ]
            if len(selected_wallets) > 1 or (
                not selected_wallets and len(recipient_wallets) != 1
            ):
                raise ValueError("Recipient must select one active wallet")
            recipient_wallet = (
                selected_wallets[0] if selected_wallets else recipient_wallets[0]
            )
            WalletService.validate_wallet_route(
                recipient_wallet,
                network_id=network.id,
                asset_token_id=token.id,
            )
            recipient_id = recipient.id
            recipient_wallet_id = recipient_wallet.id
        else:
            raise ValueError("Unsupported transfer operation")

        if idempotency_key is not None:
            existing = await self._find_idempotent_quote(
                user_id=user.id,
                wallet_id=wallet.id,
                operation_type=operation_type,
                network_id=network.id,
                asset_token_id=token.id,
                recipient_address=canonical_address,
                recipient_user_id=recipient_id,
                recipient_wallet_id=recipient_wallet_id,
                amount=amount,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return existing

        asset_price = await self._verified_price(token)
        amount_usd_unrounded = self._multiply(amount, asset_price.value_usd)
        if not _payment_check_payout:
            enforce_minimum_policy(
                amount=amount,
                amount_usd=amount_usd_unrounded,
                operation_type=operation_type,
                network_key=network.key,
                symbol=token.symbol,
            )
        amount_usd = self._usd(amount_usd_unrounded)

        fee_token = await self.networks.get_token(network.id, "USDT")
        if fee_token is None:
            raise ValueError("USDT platform fee is unavailable on this network")
        fee_price = await self._verified_price(fee_token)
        if _payment_check_payout:
            fee_amount = Decimal("0")
            fee_usd = Decimal("0")
            computed_fee_usd = Decimal("0")
            fee_policy_snapshot: dict[str, Any] = {
                "mode": "payment_check_legacy_no_service_fee",
                "source": "payment_check",
                "policy_version": POLICY_VERSION,
                "transaction_type": operation_type,
                "computed_service_fee_usd": self._decimal_text(computed_fee_usd),
                "service_fee_amount": self._decimal_text(fee_amount),
                "service_fee_usd": self._decimal_text(fee_usd),
                "fee_asset_price_usd": self._decimal_text(fee_price.value_usd),
            }
        else:
            try:
                fee_policy = await FeePolicyService(self.session).quote_policy(
                    network_id=network.id,
                    asset_token_id=token.id,
                    asset_symbol=token.symbol,
                    transaction_type=operation_type,
                    amount_usd=amount_usd,
                )
            except FeeRuleIntegrityError as exc:
                raise TransferQuoteIntegrityError(
                    "Configured service-fee rule failed integrity validation"
                ) from exc
            if fee_policy.legacy_fee_amount_usdt is not None:
                fee_amount = self._canonical_amount(
                    fee_policy.legacy_fee_amount_usdt,
                    fee_token.decimals,
                )
                fee_usd = self._usd(self._multiply(fee_amount, fee_price.value_usd))
                computed_fee_usd = fee_usd
            else:
                computed_fee_usd = self._usd(fee_policy.service_fee_usd)
                with localcontext() as context:
                    context.prec = 50
                    fee_amount = (
                        computed_fee_usd / fee_price.value_usd
                    ).quantize(
                        self._unit(fee_token.decimals),
                        rounding=ROUND_DOWN,
                    )
                fee_usd = self._usd(self._multiply(fee_amount, fee_price.value_usd))
            fee_policy_snapshot = dict(fee_policy.snapshot)
            fee_policy_snapshot.update(
                {
                    "computed_service_fee_usd": self._decimal_text(computed_fee_usd),
                    "service_fee_amount": self._decimal_text(fee_amount),
                    "service_fee_usd": self._decimal_text(fee_usd),
                    "fee_asset_price_usd": self._decimal_text(fee_price.value_usd),
                }
            )

        network_fee_token: SupportedToken | None = None
        network_fee = Decimal("0")
        network_fee_usd = Decimal("0")
        network_fee_price: VerifiedPrice | None = None
        if operation_type == "withdrawal" and network.key not in {
            "tron_mainnet",
            "tron_shasta",
        }:
            network_fee_token = await self.networks.get_token(
                network.id,
                network.native_symbol.upper(),
            )
            if network_fee_token is None:
                raise ValueError("Network fee asset is unavailable")
            try:
                if self.transactions is None:
                    raise TransferQuoteUnavailable("Network fee estimator is unavailable")
                (
                    _,
                    estimated_token,
                    _,
                    canonical_address,
                    estimate,
                ) = await self.transactions.estimate_withdrawal(
                    wallet,
                    network.key,
                    token.symbol,
                    canonical_address or "",
                    amount,
                )
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            except Exception as exc:
                logger.warning(
                    "transfer_quote_fee_estimate_failed",
                    network=network.key,
                    error_type=type(exc).__name__,
                )
                raise TransferQuoteUnavailable(
                    "Network fee could not be verified"
                ) from exc
            if estimated_token.id != token.id:
                raise TransferQuoteIntegrityError(
                    "Network fee estimator returned a different transfer asset"
                )
            if (
                estimate.native_symbol.upper() != network.native_symbol.upper()
                or not estimate.estimated_fee_native.is_finite()
                or estimate.estimated_fee_native < 0
            ):
                raise TransferQuoteUnavailable("Network fee estimate is invalid")
            network_fee = estimate.estimated_fee_native
            self._validate_token_precision(network_fee, network_fee_token)
            network_fee = self._canonical_amount(
                network_fee,
                network_fee_token.decimals,
            )
            network_fee_price = await self._verified_price(network_fee_token)
            network_fee_usd = self._usd(
                self._multiply(network_fee, network_fee_price.value_usd)
            )
            maximum_network_fee = network_fee
            maximum_network_fee_usd = network_fee_usd

        with localcontext() as context:
            context.prec = 50
            fee_required = fee_amount
            if token.id == fee_token.id:
                fee_required += amount
        if operation_type == "ledger_transfer":
            from app.services.financial_ledger_service import FinancialLedgerService

            ledger_balances = await FinancialLedgerService(
                self.session
            ).wallet_account_balances(wallet.id)
            available = next(
                (
                    balance
                    for network_key, asset_symbol, balance in ledger_balances
                    if network_key == network.key and asset_symbol.upper() == "USDT"
                ),
                Decimal("0"),
            )
            if available < fee_required:
                raise ValueError(
                    "Insufficient posted USDT balance for principal plus platform fee"
                )
            fee_balance = (available, Decimal("0"), ["financial_journal"])
        elif network.key == "tron_mainnet":
            from app.services.financial_ledger_service import FinancialLedgerService

            ledger_balances = await FinancialLedgerService(
                self.session
            ).wallet_account_balances(wallet.id)
            available = next(
                (
                    balance
                    for network_key, asset_symbol, balance in ledger_balances
                    if network_key == network.key and asset_symbol.upper() == "USDT"
                ),
                Decimal("0"),
            )
            if available < fee_required:
                raise ValueError(
                    "Insufficient posted USDT balance for principal plus platform fee"
                )
            fee_balance = (available, Decimal("0"), ["financial_journal"])
            trx_available = next(
                (
                    balance
                    for network_key, asset_symbol, balance in ledger_balances
                    if network_key == network.key and asset_symbol.upper() == "TRX"
                ),
                Decimal("0"),
            )
            provenance_resource_balance = validate_tron_mainnet_fee_reserve(
                asset_symbol=token.symbol,
                principal=amount,
                maximum_network_fee=maximum_network_fee,
                available_trx=trx_available,
            )
        elif (
            operation_type == "withdrawal"
            and token.id != fee_token.id
            and fee_required > 0
        ):
            from app.services.financial_ledger_service import FinancialLedgerService

            ledger_balances = await FinancialLedgerService(
                self.session
            ).wallet_account_balances(wallet.id)
            available = next(
                (
                    balance
                    for network_key, asset_symbol, balance in ledger_balances
                    if network_key == network.key
                    and asset_symbol.upper() == fee_token.symbol.upper()
                ),
                Decimal("0"),
            )
            fee_balance = await self._available_fee_balance(
                user_id=user.id,
                wallet=wallet,
                network=network,
                fee_token=fee_token,
                required=fee_required,
                posted_ledger_balance=available,
            )
        elif fee_required == 0:
            fee_balance = (Decimal("0"), Decimal("0"), [])
        else:
            fee_balance = await self._available_fee_balance(
                user_id=user.id,
                wallet=wallet,
                network=network,
                fee_token=fee_token,
                required=fee_required,
            )

        if is_solana_mainnet_withdrawal:
            from app.services.financial_ledger_service import FinancialLedgerService

            ledger_balances = await FinancialLedgerService(
                self.session
            ).wallet_account_balances(wallet.id)
            available_sol = next(
                (
                    balance
                    for network_key, asset_symbol, balance in ledger_balances
                    if network_key == network.key and asset_symbol.upper() == "SOL"
                ),
                Decimal("0"),
            )
            if solana_fee_estimate is None:
                raise TransferQuoteIntegrityError(
                    "Solana Mainnet fee quote metadata is missing"
                )
            rent_reserve = Decimal(
                str(solana_fee_estimate.rent_reserve_lamports or 0)
            ).scaleb(-9)
            required_sol = (maximum_network_fee or Decimal("0")) + rent_reserve
            if token.symbol.upper() == "SOL":
                required_sol += amount
            if available_sol < required_sol:
                raise ValueError(
                    "Insufficient posted SOL balance for withdrawal amount, fee, and rent"
                )
            solana_network_fee_balance_check = {
                "asset": "SOL",
                "required": self._decimal_text(required_sol),
                "available": self._decimal_text(available_sol),
                "checked_at": now.isoformat(),
                "sources": ["financial_journal"],
            }

        prices_by_role: dict[str, dict[str, str]] = {
            "transfer_asset": self._price_record(token, asset_price),
            "platform_fee": self._price_record(fee_token, fee_price),
        }
        source_snapshots = [asset_price, fee_price]
        if network_fee_price is not None and network_fee_token is not None:
            prices_by_role["network_fee"] = self._price_record(
                network_fee_token,
                network_fee_price,
            )
            source_snapshots.append(network_fee_price)

        expires_at = min(
            now + timedelta(seconds=QUOTE_TTL_SECONDS),
            *(
                snapshot.retrieved_at
                + timedelta(seconds=self.settings.price_max_age_seconds)
                for snapshot in source_snapshots
            ),
        )
        if tron_resource_estimate is not None:
            resource_expires_at = tron_resource_estimate.observed_at + timedelta(
                seconds=self.settings.tron_withdrawal_resource_max_age_seconds
            )
            expires_at = min(expires_at, resource_expires_at)
        if expires_at <= now:
            raise TransferQuoteUnavailable("Price data is too old to create a quote")

        provenance: dict[str, Any] = {
            "schema_version": 1,
            "fee_mode": FEE_MODE,
            "fee_policy": fee_policy_snapshot,
            "prices": prices_by_role,
            "price_max_age_seconds": self.settings.price_max_age_seconds,
            "fee_balance_check": {
                "asset": fee_token.symbol.upper(),
                "required": self._decimal_text(fee_required),
                "available": self._decimal_text(fee_balance[0]),
                "reserved_checks": self._decimal_text(fee_balance[1]),
                "checked_at": now.isoformat(),
                "sources": fee_balance[2],
            },
        }
        if tron_resource_estimate is not None:
            provenance["tron_resource_estimate"] = tron_resource_estimate.as_json()
        if network.key == "solana_mainnet" and maximum_network_fee is not None:
            provenance["solana_fee_estimate"] = {
                "estimated_network_fee_sol": self._decimal_text(
                    maximum_network_fee
                ),
                "required_sol_reserve_sol": self._decimal_text(
                    maximum_network_fee
                    + Decimal(
                        str(
                            solana_fee_estimate.rent_reserve_lamports
                        )
                    ).scaleb(-9)
                ),
                "base_fee_lamports": solana_fee_estimate.base_fee_lamports,
                "priority_fee_lamports": getattr(
                    solana_fee_estimate,
                    "priority_fee_lamports",
                    None,
                ),
                "priority_fee_micro_lamports_per_compute_unit": getattr(
                    solana_fee_estimate,
                    "compute_unit_price_micro_lamports",
                    None,
                ),
                "compute_unit_limit": getattr(
                    solana_fee_estimate,
                    "compute_unit_limit",
                    None,
                ),
                "rent_reserve_lamports": getattr(
                    solana_fee_estimate,
                    "rent_reserve_lamports",
                    None,
                ),
            }
        if network.key == "tron_mainnet" and token.symbol.upper() == "TRX":
            provenance["network_fee_balance_check"] = provenance_resource_balance
        if solana_network_fee_balance_check is not None:
            provenance["network_fee_balance_check"] = (
                solana_network_fee_balance_check
            )
        idempotency_user_id = user.id
        idempotency_wallet_id = wallet.id
        idempotency_network_id = network.id
        idempotency_asset_token_id = token.id
        quote = TransferQuote(
            id=quote_id,
            user_id=user.id,
            wallet_id=wallet.id,
            operation_type=operation_type,
            network_id=network.id,
            asset_token_id=token.id,
            recipient_address=canonical_address,
            recipient_user_id=recipient_id,
            recipient_wallet_id=recipient_wallet_id,
            amount=amount,
            recipient_amount=amount,
            amount_usd=amount_usd,
            idempotency_key=idempotency_key,
            fee_token_id=fee_token.id,
            platform_fee_amount=fee_amount,
            platform_fee_usd=fee_usd,
            network_fee_token_id=(
                network_fee_token.id if network_fee_token is not None else None
            ),
            estimated_network_fee=network_fee,
            estimated_network_fee_usd=network_fee_usd,
            maximum_network_fee=maximum_network_fee,
            maximum_network_fee_usd=maximum_network_fee_usd,
            price_provenance=provenance,
            policy_version=POLICY_VERSION,
            request_fingerprint="0" * 64,
            status="quoted",
            created_at=now,
            expires_at=expires_at,
        )
        quote.request_fingerprint = self._fingerprint(
            quote,
            network=network,
            token=token,
            fee_token=fee_token,
            network_fee_token=network_fee_token,
        )
        self.session.add(quote)
        try:
            await self.session.flush()
            if is_solana_mainnet_withdrawal:
                if solana_fee_estimate is None or canonical_address is None:
                    raise TransferQuoteIntegrityError(
                        "Solana Mainnet quote is missing durable transaction metadata"
                    )
                amount_base_units = amount.scaleb(token.decimals)
                if (
                    amount_base_units != amount_base_units.to_integral_value()
                    or amount_base_units <= 0
                    or amount_base_units > 2**64 - 1
                ):
                    raise ValueError(
                        "Solana withdrawal amount exceeds supported integer base units"
                    )
                mint_address = (
                    token.contract_address
                    if token.kind == AssetKind.SPL
                    else None
                )
                destination_token_account = None
                token_program_id = None
                if mint_address is not None:
                    from solders.pubkey import Pubkey
                    from spl.token.instructions import get_associated_token_address

                    from app.blockchain.adapters.solana import TOKEN_PROGRAM

                    destination_token_account = str(
                        get_associated_token_address(
                            Pubkey.from_string(canonical_address),
                            Pubkey.from_string(mint_address),
                        )
                    )
                    token_program_id = str(TOKEN_PROGRAM)
                base_fee_lamports = int(
                    solana_fee_estimate.base_fee_lamports or 0
                )
                priority_fee_lamports = int(
                    solana_fee_estimate.priority_fee_lamports or 0
                )
                rent_reserve_lamports = int(
                    solana_fee_estimate.rent_reserve_lamports or 0
                )
                intent = SolanaWithdrawalIntent(
                    quote_id=quote.id,
                    user_id=user.id,
                    wallet_id=wallet.id,
                    network_id=network.id,
                    network_key=network.key,
                    chain_id=network.chain_id,
                    asset_token_id=token.id,
                    asset_symbol=token.symbol.upper(),
                    asset_kind=token.kind.value,
                    mint_address=mint_address,
                    token_program_id=token_program_id,
                    destination_address=canonical_address,
                    destination_token_account=destination_token_account,
                    amount_base_units=amount_base_units,
                    base_fee_lamports=base_fee_lamports,
                    priority_fee_lamports=priority_fee_lamports,
                    compute_unit_limit=int(
                        solana_fee_estimate.compute_unit_limit or 1
                    ),
                    compute_unit_price_micro_lamports=int(
                        solana_fee_estimate.compute_unit_price_micro_lamports or 0
                    ),
                    rent_reserve_lamports=rent_reserve_lamports,
                    required_sol_reserve_lamports=(
                        base_fee_lamports
                        + priority_fee_lamports
                        + rent_reserve_lamports
                    ),
                    quote_expires_at=quote.expires_at,
                    status="quoted",
                )
                self.session.add(intent)
                await self.session.flush()
                evidence_hash = hashlib.sha256(
                    (
                        f"{quote.id}:{token.id}:{canonical_address}:"
                        f"{amount_base_units}:{quote.request_fingerprint}"
                    ).encode()
                ).hexdigest()
                self.session.add_all(
                    [
                        SolanaWithdrawalAuditEvent(
                            intent_id=intent.id,
                            from_state=None,
                            to_state="requested",
                            actor="user",
                            event_key="request-created",
                            evidence_hash=evidence_hash,
                            details={"quote_id": str(quote.id)},
                        ),
                        SolanaWithdrawalAuditEvent(
                            intent_id=intent.id,
                            from_state="requested",
                            to_state="quoted",
                            actor="quote-service",
                            event_key="quote-created",
                            evidence_hash=evidence_hash,
                            details={
                                "expires_at": quote.expires_at.isoformat(),
                                "fee_estimate": provenance["solana_fee_estimate"],
                            },
                        ),
                    ]
                )
            if _commit:
                await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            if idempotency_key is None:
                raise
            existing = await self._find_idempotent_quote(
                user_id=idempotency_user_id,
                wallet_id=idempotency_wallet_id,
                operation_type=operation_type,
                network_id=idempotency_network_id,
                asset_token_id=idempotency_asset_token_id,
                recipient_address=canonical_address,
                recipient_user_id=recipient_id,
                recipient_wallet_id=recipient_wallet_id,
                amount=amount,
                idempotency_key=idempotency_key,
            )
            if existing is None:
                raise
            return existing
        await self.session.refresh(quote)
        return quote

    async def _find_idempotent_quote(
        self,
        *,
        user_id: int,
        wallet_id: int,
        operation_type: str,
        network_id: int,
        asset_token_id: int,
        recipient_address: str | None,
        recipient_user_id: int | None,
        recipient_wallet_id: int | None,
        amount: Decimal,
        idempotency_key: str,
    ) -> TransferQuote | None:
        quote = await self.session.scalar(
            select(TransferQuote)
            .where(
                TransferQuote.user_id == user_id,
                TransferQuote.idempotency_key == idempotency_key,
            )
            .order_by(TransferQuote.created_at.desc())
            .limit(1)
            .with_for_update()
        )
        if quote is None:
            return None
        if (
            quote.wallet_id != wallet_id
            or quote.operation_type != operation_type
            or quote.network_id != network_id
            or quote.asset_token_id != asset_token_id
            or quote.recipient_address != recipient_address
            or quote.recipient_user_id != recipient_user_id
            or quote.recipient_wallet_id != recipient_wallet_id
            or Decimal(str(quote.amount)) != amount
            or quote.policy_version != POLICY_VERSION
        ):
            raise ValueError("Idempotency key is already bound to another quote request")
        if quote.status == "quoted" and quote.expires_at <= datetime.now(UTC):
            quote.status = "expired"
        if quote.status in {"expired", "cancelled"}:
            await self.session.flush()
            return None
        retrieved = await self.get_quote(quote_id=quote.id, user_id=user_id)
        if retrieved.status == "expired":
            await self.session.flush()
            return None
        return retrieved

    async def get_quote(self, *, quote_id: UUID, user_id: int) -> TransferQuote:
        quote = await self.session.scalar(
            select(TransferQuote).where(
                TransferQuote.id == quote_id,
                TransferQuote.user_id == user_id,
            )
        )
        if quote is None:
            raise LookupError("Transfer quote not found")
        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
        network_fee_token = (
            await self.session.get(SupportedToken, quote.network_fee_token_id)
            if quote.network_fee_token_id is not None
            else None
        )
        if network is None or token is None or fee_token is None:
            raise TransferQuoteIntegrityError("Persisted transfer quote identity is invalid")
        self.validate_quote_snapshot(
            quote,
            network=network,
            token=token,
            fee_token=fee_token,
            network_fee_token=network_fee_token,
        )

        now = datetime.now(UTC)
        if quote.status == "quoted" and quote.expires_at <= now:
            await self.session.execute(
                update(TransferQuote)
                .where(
                    TransferQuote.id == quote.id,
                    TransferQuote.user_id == user_id,
                    TransferQuote.status == "quoted",
                    TransferQuote.expires_at <= func.statement_timestamp(),
                )
                .values(status="expired")
            )
            await self.session.commit()
            await self.session.refresh(quote)
        return quote

    async def response(self, quote: TransferQuote) -> dict[str, Any]:
        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
        network_fee_token = (
            await self.session.get(SupportedToken, quote.network_fee_token_id)
            if quote.network_fee_token_id is not None
            else None
        )
        if network is None or token is None or fee_token is None:
            raise TransferQuoteIntegrityError("Persisted transfer quote references missing data")
        operation = await self.session.scalar(
            select(FinancialOperation).where(
                FinancialOperation.quote_id == quote.id
            )
        )
        transaction = await self.session.scalar(
            select(Transaction).where(Transaction.transfer_quote_id == quote.id)
        )
        tron_intent = (
            await self.session.scalar(
                select(TronWithdrawalIntent).where(
                    TronWithdrawalIntent.quote_id == quote.id
                )
            )
            if network.key == "tron_mainnet"
            else None
        )
        solana_intent = (
            await self.session.scalar(
                select(SolanaWithdrawalIntent).where(
                    SolanaWithdrawalIntent.quote_id == quote.id
                )
            )
            if network.key == "solana_mainnet"
            else None
        )
        tron_execution_status = (
            tron_withdrawal_execution_status(tron_intent.status)
            if tron_intent is not None
            else None
        )
        with localcontext() as context:
            context.prec = 50
            total_cost_usd = self._usd(
                Decimal(str(quote.amount_usd))
                + Decimal(str(quote.platform_fee_usd))
                + Decimal(str(quote.estimated_network_fee_usd))
            )
            total_debits: dict[str, Decimal] = {}
            for asset_symbol, debit_amount in (
                (token.symbol.upper(), Decimal(str(quote.amount))),
                (fee_token.symbol.upper(), Decimal(str(quote.platform_fee_amount))),
                *(
                    [
                        (
                            network_fee_token.symbol.upper(),
                            Decimal(str(quote.estimated_network_fee)),
                        )
                    ]
                    if network_fee_token is not None
                    else []
                ),
            ):
                total_debits[asset_symbol] = (
                    total_debits.get(asset_symbol, Decimal("0")) + debit_amount
                )
        status = quote.status
        if status == "quoted" and quote.expires_at <= datetime.now(UTC):
            status = "expired"
        recipient_user = (
            await self.session.get(User, quote.recipient_user_id)
            if quote.recipient_user_id is not None
            else None
        )
        return {
            "quote_id": str(quote.id),
            "status": status,
            "review_status": (
                operation.review_status if operation is not None else None
            ),
            "execution_status": (
                tron_execution_status
                if tron_execution_status is not None
                else "pending_review"
                if solana_intent is not None
                and solana_intent.status in {"reserved", "pending_review"}
                else "processing"
                if solana_intent is not None
                and solana_intent.status == "approved"
                else "failed"
                if solana_intent is not None
                and solana_intent.status in {"rejected", "expired", "failed"}
                else "manual_review"
                if solana_intent is not None
                and solana_intent.status == "recovery_required"
                else "pending_review"
                if operation is not None
                and operation.review_status == "pending_review"
                else "failed"
                if operation is not None
                and operation.review_status == "rejected"
                else {
                    "reserved": "processing",
                    "succeeded": "completed",
                    "failed": "failed",
                    "cancelled": "failed",
                    "uncertain": "manual_review",
                }.get(operation.status)
                if operation is not None
                else None
            ),
            **(
                {"withdrawal_status": tron_intent.status}
                if tron_intent is not None
                else {}
            ),
            **(
                {"withdrawal_status": solana_intent.status}
                if solana_intent is not None
                else {}
            ),
            "transaction": (
                {
                    "id": transaction.id,
                    "status": transaction.status.value,
                    "tx_hash": transaction.tx_hash,
                }
                if transaction is not None
                else None
            ),
            "operation_type": quote.operation_type,
            "review_required": (
                quote.operation_type == "withdrawal"
                and (
                    (
                        network.is_testnet
                        and network.network_family in {"evm", "solana"}
                    )
                    or (
                        network.key == "tron_shasta"
                        and network.network_family == "tron"
                        and network.is_testnet
                    )
                    or (
                        network.key == "tron_mainnet"
                        and network.network_family == "tron"
                        and not network.is_testnet
                        and token.symbol.upper() in {"TRX", "USDT"}
                    )
                    or (
                        network.key == "solana_mainnet"
                        and not network.is_testnet
                        and token.kind in {AssetKind.NATIVE, AssetKind.SPL}
                    )
                )
            ),
            "wallet_id": quote.wallet_id,
            "network": network.key,
            "asset": token.symbol.upper(),
            "recipient": (
                {"type": "address", "address": quote.recipient_address}
                if quote.recipient_address is not None
                else {
                    "type": "user",
                    "user_id": quote.recipient_user_id,
                    "username": (
                        recipient_user.username if recipient_user is not None else None
                    ),
                }
            ),
            "amount": self._decimal_text(Decimal(str(quote.amount))),
            "recipient_amount": self._decimal_text(
                Decimal(str(quote.recipient_amount))
            ),
            "amount_usd": self._decimal_text(Decimal(str(quote.amount_usd))),
            "platform_fee": {
                "amount": self._decimal_text(
                    self._canonical_amount(
                        Decimal(str(quote.platform_fee_amount)),
                        6,
                    )
                ),
                "asset": fee_token.symbol.upper(),
                "usd": self._decimal_text(
                    Decimal(str(quote.platform_fee_usd))
                ),
                "available_at_quote": True,
            },
            "service_fee": {
                "amount": self._decimal_text(
                    self._canonical_amount(
                        Decimal(str(quote.platform_fee_amount)),
                        fee_token.decimals,
                    )
                ),
                "asset": fee_token.symbol.upper(),
                "usd": self._decimal_text(
                    Decimal(str(quote.platform_fee_usd))
                ),
                "policy": quote.price_provenance.get("fee_policy", {}),
            },
            "network_fee": {
                "amount": self._decimal_text(
                    Decimal(str(quote.estimated_network_fee))
                ),
                "asset": (
                    network_fee_token.symbol.upper()
                    if network_fee_token is not None
                    else None
                ),
                "usd": self._decimal_text(
                    Decimal(str(quote.estimated_network_fee_usd))
                ),
                "maximum_amount": (
                    self._decimal_text(Decimal(str(quote.maximum_network_fee)))
                    if quote.maximum_network_fee is not None
                    else None
                ),
                "maximum_usd": (
                    self._decimal_text(
                        Decimal(str(quote.maximum_network_fee_usd))
                    )
                    if quote.maximum_network_fee_usd is not None
                    else None
                ),
            },
            **(
                {
                    "solana_fee_breakdown": {
                        "base_fee_lamports": solana_intent.base_fee_lamports,
                        "priority_fee_lamports": (
                            solana_intent.priority_fee_lamports
                        ),
                        "rent_reserve_lamports": (
                            solana_intent.rent_reserve_lamports
                        ),
                        "required_sol_reserve_lamports": (
                            solana_intent.required_sol_reserve_lamports
                        ),
                        "compute_unit_limit": solana_intent.compute_unit_limit,
                        "compute_unit_price_micro_lamports": (
                            solana_intent.compute_unit_price_micro_lamports
                        ),
                        "destination_token_account": (
                            solana_intent.destination_token_account
                        ),
                        "quote_expires_at": (
                            solana_intent.quote_expires_at.isoformat()
                        ),
                        "status": solana_intent.status,
                    }
                }
                if solana_intent is not None
                else {}
            ),
            "total_cost_usd": self._decimal_text(total_cost_usd),
            "total_cost_by_asset": [
                {
                    "role": "transfer",
                    "asset": token.symbol.upper(),
                    "amount": self._decimal_text(Decimal(str(quote.amount))),
                },
                {
                    "role": "platform_fee",
                    "asset": fee_token.symbol.upper(),
                    "amount": self._decimal_text(
                        Decimal(str(quote.platform_fee_amount))
                    ),
                },
                *(
                    [
                        {
                            "role": "network_fee",
                            "asset": network_fee_token.symbol.upper(),
                            "amount": self._decimal_text(
                                Decimal(str(quote.estimated_network_fee))
                            ),
                        }
                    ]
                    if network_fee_token is not None
                    else []
                ),
            ],
            "total_debit_by_asset": [
                {
                    "asset": symbol,
                    "amount": self._decimal_text(amount),
                }
                for symbol, amount in sorted(total_debits.items())
            ],
            "policy_version": quote.policy_version,
            "price_provenance": quote.price_provenance,
            "created_at": quote.created_at.isoformat(),
            "expires_at": quote.expires_at.isoformat(),
        }

    async def _find_recipient(self, username: str) -> User:
        clean = username.strip().lstrip("@").lower()
        if not clean:
            raise ValueError("Recipient identifier is required")
        if clean.isdecimal():
            try:
                telegram_id = int(clean)
            except ValueError as exc:
                raise ValueError("Recipient Telegram ID is invalid") from exc
            if telegram_id <= 0 or telegram_id > 2**63 - 1:
                raise ValueError("Recipient Telegram ID is invalid")
            recipient = await self.session.scalar(
                select(User).where(User.telegram_id == telegram_id)
            )
            if recipient is None:
                raise LookupError("Recipient user was not found")
            return recipient
        rows = list(
            await self.session.scalars(
                select(User)
                .where(func.lower(User.username) == clean)
                .limit(2)
            )
        )
        if not rows:
            raise LookupError("Recipient user was not found")
        if len(rows) != 1:
            raise TransferQuoteIntegrityError(
                "Recipient username is ambiguous; use a unique account"
            )
        return rows[0]

    @classmethod
    def validate_quote_snapshot(
        cls,
        quote: TransferQuote,
        *,
        network: SupportedNetwork,
        token: SupportedToken,
        fee_token: SupportedToken,
        network_fee_token: SupportedToken | None,
    ) -> None:
        if (
            (quote.network_fee_token_id is not None and network_fee_token is None)
            or quote.policy_version != POLICY_VERSION
            or fee_token.network_id != quote.network_id
            or fee_token.symbol.upper() != "USDT"
        ):
            raise TransferQuoteIntegrityError("Persisted transfer quote identity is invalid")
        expected = cls._fingerprint(
            quote,
            network=network,
            token=token,
            fee_token=fee_token,
            network_fee_token=network_fee_token,
        )
        if not hmac.compare_digest(expected, quote.request_fingerprint):
            logger.error(
                "transfer_quote_fingerprint_mismatch",
                quote_id=str(quote.id),
                user_id=quote.user_id,
            )
            raise TransferQuoteIntegrityError(
                "Persisted transfer quote failed integrity check"
            )

    async def _verified_price(self, token: SupportedToken) -> VerifiedPrice:
        if self.prices is None:
            raise TransferQuoteUnavailable("Quote pricing is not configured")
        coingecko_id = self._coingecko_id_for(token)
        if not coingecko_id:
            raise TransferQuoteUnavailable(
                f"Trusted USD price is unavailable for {token.symbol.upper()}"
            )
        snapshot = await self.prices.get_verified_usd_price_snapshot(coingecko_id)
        if (
            snapshot is None
            or not isinstance(snapshot.value_usd, Decimal)
            or not isinstance(snapshot.source, str)
            or not isinstance(snapshot.retrieved_at, datetime)
            or not snapshot.value_usd.is_finite()
            or snapshot.value_usd <= 0
            or not snapshot.source.strip()
            or snapshot.retrieved_at.tzinfo is None
            or self.settings.price_max_age_seconds <= 0
        ):
            raise TransferQuoteUnavailable(
                f"Fresh USD price is unavailable for {token.symbol.upper()}"
            )
        retrieved_at = snapshot.retrieved_at.astimezone(UTC)
        age = datetime.now(UTC) - retrieved_at
        if age < timedelta(0) or age > timedelta(
            seconds=self.settings.price_max_age_seconds
        ):
            raise TransferQuoteUnavailable(
                f"Fresh USD price is unavailable for {token.symbol.upper()}"
            )
        return VerifiedPrice(
            value_usd=snapshot.value_usd,
            source=snapshot.source,
            retrieved_at=retrieved_at,
        )

    async def _available_fee_balance(
        self,
        *,
        user_id: int,
        wallet: Wallet,
        network: SupportedNetwork,
        fee_token: SupportedToken,
        required: Decimal,
        posted_ledger_balance: Decimal | None = None,
    ) -> tuple[Decimal, Decimal, list[str]]:
        symbol = fee_token.symbol.upper()
        ledger_balance = (
            posted_ledger_balance
            if posted_ledger_balance is not None
            else await LedgerService(self.session).net_balance(
                user_id,
                network.id,
                symbol,
            )
        )
        checks = list(
            await self.session.scalars(
                select(PaymentCheck).where(
                    PaymentCheck.creator_user_id == user_id,
                    PaymentCheck.network_id == network.id,
                    PaymentCheck.asset_symbol == symbol,
                    PaymentCheck.status == CheckStatus.ACTIVE,
                )
            )
        )
        reserved_claims: dict[int, int] = {}
        if checks:
            claim_rows = await self.session.execute(
                select(
                    PaymentCheckClaim.payment_check_id,
                    func.count(PaymentCheckClaim.id),
                )
                .join(
                    TransferQuote,
                    TransferQuote.id == PaymentCheckClaim.quote_id,
                )
                .join(
                    FinancialOperation,
                    FinancialOperation.quote_id == TransferQuote.id,
                )
                .where(
                    PaymentCheckClaim.payment_check_id.in_(
                        [check.id for check in checks]
                    ),
                    PaymentCheckClaim.completed_at.is_(None),
                    PaymentCheckClaim.terminal_reason.is_(None),
                    FinancialOperation.status.in_(("reserved", "uncertain")),
                    FinancialOperation.review_status.in_(
                        ("pending_review", "approved")
                    ),
                )
                .group_by(PaymentCheckClaim.payment_check_id)
            )
            reserved_claims = {
                int(check_id): int(count) for check_id, count in claim_rows
            }
        now = datetime.now(UTC)
        reserved = Decimal("0")
        for check in checks:
            try:
                check_amount = Decimal(str(check.amount))
                max_activations = int(check.max_activations)
                activations_used = int(check.activations_used)
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise TransferQuoteUnavailable(
                    "Active USDT reservations could not be verified"
                ) from exc
            if (
                not check_amount.is_finite()
                or check_amount <= 0
                or max_activations < 1
                or activations_used < 0
                or activations_used > max_activations
            ):
                raise TransferQuoteUnavailable(
                    "Active USDT reservations could not be verified"
                )
            if check.expires_at is not None:
                expiry = (
                    check.expires_at
                    if check.expires_at.tzinfo is not None
                    else check.expires_at.replace(tzinfo=UTC)
                )
                if expiry <= now:
                    continue
            remaining = max(
                0,
                max_activations
                - activations_used
                - reserved_claims.get(check.id, 0),
            )
            reserved += check_amount * remaining

        on_chain = Decimal("0")
        sources = (
            ["financial_journal"]
            if posted_ledger_balance is not None
            else ["internal_ledger"]
        )
        address = self.wallet_service.address_for_network(wallet, network.id)
        if posted_ledger_balance is None and fee_token.contract_address and address:
            adapter = self.adapters.get(
                network.key,
                network.chain_id,
                network.native_symbol,
            )
            try:
                on_chain = await adapter.get_token_balance(
                    address,
                    fee_token.contract_address,
                    fee_token.decimals,
                )
            except Exception as exc:
                logger.warning(
                    "transfer_quote_fee_balance_failed",
                    network=network.key,
                    error_type=type(exc).__name__,
                )
                raise TransferQuoteUnavailable(
                    "USDT fee balance could not be verified"
                ) from exc
            sources.insert(0, "wallet_token_balance")
        if not on_chain.is_finite() or on_chain < 0 or not ledger_balance.is_finite():
            raise TransferQuoteUnavailable("USDT fee balance is invalid")
        with localcontext() as context:
            context.prec = 50
            available = on_chain + ledger_balance - reserved
        if available < required:
            raise ValueError("Insufficient available USDT to cover the platform fee")
        return available, reserved, sources

    @classmethod
    def _fingerprint(
        cls,
        quote: TransferQuote,
        *,
        network: SupportedNetwork,
        token: SupportedToken,
        fee_token: SupportedToken,
        network_fee_token: SupportedToken | None,
    ) -> str:
        recipient: dict[str, int | str]
        if quote.operation_type == "withdrawal":
            if not quote.recipient_address or quote.recipient_user_id is not None:
                raise TransferQuoteIntegrityError("Withdrawal recipient identity is invalid")
            recipient = {"kind": "address", "address": quote.recipient_address}
        elif quote.operation_type == "ledger_transfer":
            if (
                quote.recipient_user_id is None
                or quote.recipient_wallet_id is None
                or quote.recipient_address is not None
            ):
                raise TransferQuoteIntegrityError("Internal recipient identity is invalid")
            recipient = {
                "kind": "user",
                "user_id": quote.recipient_user_id,
                "wallet_id": quote.recipient_wallet_id,
            }
        else:
            raise TransferQuoteIntegrityError("Transfer operation type is invalid")

        amount = Decimal(str(quote.amount))
        cls._validate_token_precision(amount, token)
        fee_amount = Decimal(str(quote.platform_fee_amount))
        if fee_token.decimals < 0 or fee_token.decimals > 18:
            raise TransferQuoteIntegrityError("USDT token precision is invalid")
        fee_policy = quote.price_provenance.get("fee_policy")
        if fee_policy is None:
            if fee_amount != PLATFORM_FEE_USDT:
                raise TransferQuoteIntegrityError(
                    "Persisted platform fee does not match the legacy policy"
                )
        else:
            cls._validate_fee_policy_snapshot(
                quote=quote,
                token=token,
                fee_token=fee_token,
                fee_amount=fee_amount,
                fee_policy=fee_policy,
            )
        policy = {
            "version": quote.policy_version,
            "mode": FEE_MODE,
            "platform_fee_symbol": "USDT",
            "platform_fee_amount": cls._decimal_text(
                cls._canonical_amount(fee_amount, fee_token.decimals)
            ),
            "platform_fee_token_id": fee_token.id,
            "minimum_transfer_usd": cls._decimal_text(MINIMUM_TRANSFER_USD),
            "minimum_tron_usdt_withdrawal": cls._decimal_text(
                MINIMUM_TRON_USDT_WITHDRAWAL
            ),
        }
        if fee_policy is not None:
            policy["service_fee_policy"] = fee_policy
        canonical: dict[str, Any] = {
            "user_id": quote.user_id,
            "wallet_id": quote.wallet_id,
            "operation_type": quote.operation_type,
            "network": {"id": network.id, "key": network.key},
            "asset": {"id": token.id, "symbol": token.symbol.upper()},
            "recipient": recipient,
            "amount": cls._decimal_text(cls._canonical_amount(amount, token.decimals)),
            "recipient_amount": cls._decimal_text(
                cls._canonical_amount(
                    Decimal(str(quote.recipient_amount)),
                    token.decimals,
                )
            ),
            "amount_usd": cls._decimal_text(
                cls._canonical_amount(Decimal(str(quote.amount_usd)), 18)
            ),
            "fee_policy": policy,
            "platform_fee_usd": cls._decimal_text(
                cls._canonical_amount(
                    Decimal(str(quote.platform_fee_usd)),
                    18,
                )
            ),
            "network_fee": {
                "token_id": network_fee_token.id if network_fee_token else None,
                "symbol": (
                    network_fee_token.symbol.upper()
                    if network_fee_token is not None
                    else None
                ),
                "amount": cls._decimal_text(
                    cls._canonical_amount(
                        Decimal(str(quote.estimated_network_fee)),
                        (
                            network_fee_token.decimals
                            if network_fee_token is not None
                            else 18
                        ),
                    )
                ),
                "amount_usd": cls._decimal_text(
                    cls._canonical_amount(
                        Decimal(str(quote.estimated_network_fee_usd)),
                        18,
                    )
                ),
            },
            "price_provenance": quote.price_provenance,
        }
        if quote.maximum_network_fee is not None:
            if network_fee_token is None or quote.maximum_network_fee_usd is None:
                raise TransferQuoteIntegrityError(
                    "Persisted maximum network fee identity is incomplete"
                )
            canonical["maximum_network_fee"] = cls._decimal_text(
                cls._canonical_amount(
                    Decimal(str(quote.maximum_network_fee)),
                    network_fee_token.decimals
                    if network_fee_token is not None
                    else 18,
                )
            )
            canonical["maximum_network_fee_usd"] = cls._decimal_text(
                cls._canonical_amount(
                    Decimal(str(quote.maximum_network_fee_usd)),
                    18,
                )
            )
        payload = json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def _validate_fee_policy_snapshot(
        cls,
        *,
        quote: TransferQuote,
        token: SupportedToken,
        fee_token: SupportedToken,
        fee_amount: Decimal,
        fee_policy: object,
    ) -> None:
        if not isinstance(fee_policy, dict):
            raise TransferQuoteIntegrityError("Persisted fee policy is malformed")
        try:
            mode = str(fee_policy["mode"])
            fee_usd = Decimal(str(fee_policy["service_fee_usd"]))
            computed_fee_usd = Decimal(str(fee_policy["computed_service_fee_usd"]))
            recorded_amount = Decimal(str(fee_policy["service_fee_amount"]))
            fee_price = Decimal(str(fee_policy["fee_asset_price_usd"]))
            transaction_type = str(fee_policy["transaction_type"])
        except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
            raise TransferQuoteIntegrityError(
                "Persisted fee policy is incomplete"
            ) from exc
        if (
            not fee_usd.is_finite()
            or not computed_fee_usd.is_finite()
            or not recorded_amount.is_finite()
            or not fee_price.is_finite()
            or fee_usd < 0
            or computed_fee_usd < 0
            or recorded_amount < 0
            or fee_price <= 0
            or transaction_type != quote.operation_type
            or fee_token.symbol.upper() != "USDT"
            or recorded_amount != fee_amount
            or fee_usd != Decimal(str(quote.platform_fee_usd))
        ):
            raise TransferQuoteIntegrityError("Persisted fee policy values are invalid")
        price_records = quote.price_provenance.get("prices")
        if not isinstance(price_records, dict):
            raise TransferQuoteIntegrityError("Fee price provenance is missing")
        platform_fee_price = price_records.get("platform_fee")
        if not isinstance(platform_fee_price, dict):
            raise TransferQuoteIntegrityError("Fee price provenance is malformed")
        try:
            provenance_price = Decimal(str(platform_fee_price["price_usd"]))
        except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
            raise TransferQuoteIntegrityError("Fee price provenance is invalid") from exc
        if provenance_price != fee_price:
            raise TransferQuoteIntegrityError("Fee price snapshot changed")
        with localcontext() as context:
            context.prec = 50
            expected_fee_usd = cls._usd(
                cls._multiply(fee_amount, fee_price)
            )
        if expected_fee_usd != fee_usd:
            raise TransferQuoteIntegrityError("Service fee USD conversion is invalid")
        if mode == "payment_check_legacy_no_service_fee":
            if (
                quote.operation_type != "withdrawal"
                or fee_policy.get("source") != "payment_check"
                or fee_policy.get("policy_version") != quote.policy_version
                or fee_amount != 0
                or fee_usd != 0
                or computed_fee_usd != 0
            ):
                raise TransferQuoteIntegrityError(
                    "Payment Check fee policy is incompatible with this quote"
                )
            return
        if mode == "legacy_fixed_usdt":
            try:
                legacy_amount = Decimal(
                    str(fee_policy["legacy_fee_amount_usdt"])
                )
            except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
                raise TransferQuoteIntegrityError(
                    "Legacy fee policy is malformed"
                ) from exc
            if (
                legacy_amount != PLATFORM_FEE_USDT
                or fee_amount != legacy_amount
                or computed_fee_usd != fee_usd
            ):
                raise TransferQuoteIntegrityError(
                    "Legacy fee policy no longer matches the persisted quote"
                )
            return
        if mode != "admin_rule":
            raise TransferQuoteIntegrityError("Unknown persisted fee policy")
        if (
            token.symbol.upper() == "USDT"
            or quote.operation_type != "withdrawal"
            or type(fee_policy.get("rule_id")) is not int
            or type(fee_policy.get("version")) is not int
            or int(fee_policy["rule_id"]) <= 0
            or int(fee_policy["version"]) < 1
            or type(fee_policy.get("enabled")) is not bool
        ):
            raise TransferQuoteIntegrityError(
                "Administrator fee policy is incompatible with this quote"
            )
        try:
            percentage, fixed, minimum, maximum = validate_fee_configuration(
                percentage_rate=Decimal(str(fee_policy["percentage_rate"])),
                fixed_service_fee_usd=Decimal(
                    str(fee_policy["fixed_service_fee_usd"])
                ),
                minimum_service_fee_usd=Decimal(
                    str(fee_policy["minimum_service_fee_usd"])
                ),
                maximum_service_fee_usd=Decimal(
                    str(fee_policy["maximum_service_fee_usd"])
                ),
            )
            expected_computed_fee = calculate_service_fee_usd(
                amount_usd=Decimal(str(quote.amount_usd)),
                percentage_rate=percentage,
                fixed_service_fee_usd=fixed,
                minimum_service_fee_usd=minimum,
                maximum_service_fee_usd=maximum,
                enabled=bool(fee_policy["enabled"]),
            )
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise TransferQuoteIntegrityError(
                "Administrator fee policy failed validation"
            ) from exc
        if computed_fee_usd != expected_computed_fee:
            raise TransferQuoteIntegrityError(
                "Administrator service fee does not match its stored policy"
            )
        with localcontext() as context:
            context.prec = 50
            expected_amount = (
                expected_computed_fee / fee_price
            ).quantize(
                cls._unit(fee_token.decimals),
                rounding=ROUND_DOWN,
            )
        if fee_amount != expected_amount:
            raise TransferQuoteIntegrityError(
                "Administrator service fee conversion is invalid"
            )

    async def _tron_owner_address(self, wallet_id: int) -> str:
        from app.services.tron_wallet import validate_tron_address

        addresses = list(
            (
                await self.session.scalars(
                    select(WalletAddress.address)
                    .join(
                        SupportedNetwork,
                        SupportedNetwork.id == WalletAddress.network_id,
                    )
                    .where(
                        WalletAddress.wallet_id == wallet_id,
                        SupportedNetwork.key.in_(("tron_mainnet", "tron_shasta")),
                    )
                )
            ).all()
        )
        canonical = {validate_tron_address(address) for address in addresses}
        if len(canonical) != 1:
            raise TransferQuoteUnavailable(
                "A single verified TRON wallet address is required for resource estimation"
            )
        return canonical.pop()

    @staticmethod
    def _validate_amount(amount: Decimal) -> None:
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
            raise ValueError("Amount must be a finite positive decimal")
        if amount >= Decimal("1000000000000000000"):
            raise ValueError("Amount exceeds the supported financial precision")

    @classmethod
    def _validate_token_precision(cls, amount: Decimal, token: SupportedToken) -> None:
        if token.decimals < 0 or token.decimals > 18:
            raise ValueError("Asset precision is outside the supported range")
        try:
            with localcontext() as context:
                context.prec = 50
                rounded = amount.quantize(cls._unit(token.decimals))
        except InvalidOperation as exc:
            raise ValueError("Amount exceeds the supported financial precision") from exc
        if rounded != amount:
            raise ValueError(
                f"Amount has more than {token.decimals} decimal places for {token.symbol}"
            )

    @staticmethod
    def _unit(decimals: int) -> Decimal:
        return Decimal(1).scaleb(-decimals)

    @classmethod
    def _canonical_amount(cls, amount: Decimal, decimals: int) -> Decimal:
        with localcontext() as context:
            context.prec = 50
            return amount.quantize(cls._unit(decimals))

    @staticmethod
    def _usd(value: Decimal) -> Decimal:
        if not value.is_finite() or value < 0:
            raise TransferQuoteUnavailable("USD valuation is invalid")
        try:
            with localcontext() as context:
                context.prec = 50
                result = value.quantize(USD_QUANTUM, rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise TransferQuoteUnavailable("USD valuation exceeds supported precision") from exc
        if result >= Decimal("1000000000000000000"):
            raise TransferQuoteUnavailable("USD valuation exceeds supported precision")
        return result

    @staticmethod
    def _multiply(left: Decimal, right: Decimal) -> Decimal:
        with localcontext() as context:
            context.prec = 50
            return left * right

    @staticmethod
    def _decimal_text(value: Decimal) -> str:
        return format(value, "f")

    @classmethod
    def _price_record(
        cls,
        token: SupportedToken,
        snapshot: VerifiedPrice,
    ) -> dict[str, str]:
        return {
            "symbol": token.symbol.upper(),
            "token_id": str(token.id),
            "coingecko_id": token.coingecko_id
            or cls._coingecko_id_for(token),
            "price_usd": cls._decimal_text(snapshot.value_usd),
            "source": snapshot.source,
            "retrieved_at": snapshot.retrieved_at.isoformat(),
        }

    @staticmethod
    def _coingecko_id_for(token: SupportedToken) -> str:
        if token.coingecko_id:
            return token.coingecko_id
        if token.symbol.upper() == "USDT":
            return "tether"
        if token.kind == AssetKind.NATIVE:
            return NATIVE_PRICE_IDS_BY_SYMBOL.get(token.symbol.upper(), "")
        return ""

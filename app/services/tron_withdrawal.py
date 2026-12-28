"""Offline TRON withdrawal intent validation and resource quote primitives."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tron_mainnet import (
    TRON_MAINNET_NATIVE_CONTRACT_MARKER,
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_TRX_DECIMALS,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
    validate_mainnet_trx_asset_identity,
    validate_mainnet_trx_identity,
    validate_mainnet_usdt_asset_identity,
    validate_mainnet_usdt_identity,
)
from app.database.enums import AssetKind
from app.database.models import (
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
    TronWithdrawalAuditEvent,
    TronWithdrawalIntent,
)
from app.services.transfer_quote_service import (
    PLATFORM_FEE_USDT,
    TransferQuoteIntegrityError,
    TransferQuoteService,
)
from app.services.tron_wallet import validate_tron_address

_TX_HASH = re.compile(r"^[0-9a-f]{64}$")
_HEX = re.compile(r"^[0-9a-fA-F]+$")
_TRANSFER_SELECTOR = "a9059cbb"
_TRON_BASE58_PREFIX = b"\x41"
_SUN_PER_TRX = 1_000_000
_ALLOWED_RAW_FIELDS = {
    "ref_block_bytes",
    "ref_block_hash",
    "expiration",
    "timestamp",
    "contract",
    "fee_limit",
}


class TronWithdrawalError(ValueError):
    """A TRON withdrawal intent or provider estimate is invalid."""


class TronWithdrawalUnavailable(RuntimeError):
    """TRON withdrawal execution is deliberately not available."""


@dataclass(frozen=True)
class TronTrc20Call:
    network_key: str
    contract_address: str
    recipient_address: str
    amount_base_units: int
    calldata: str
    intent_fingerprint: str


@dataclass(frozen=True)
class TronNativeCall:
    network_key: str
    recipient_address: str
    amount_base_units: int
    intent_fingerprint: str
    contract_address: str = TRON_MAINNET_NATIVE_CONTRACT_MARKER


TronTransferCall = TronTrc20Call | TronNativeCall


@dataclass(frozen=True)
class TronResourceSnapshot:
    network_key: str
    token_contract: str
    provider_id: str
    observed_at: datetime
    energy_required: int
    energy_available: int
    bandwidth_required: int
    bandwidth_available: int
    energy_fee_sun: int
    bandwidth_fee_sun: int
    trx_price_usd: Decimal | None = None
    trx_price_observed_at: datetime | None = None
    sender_account_active: bool = True
    recipient_account_active: bool = True
    activation_fee_sun: int = 0
    sender_trx_balance_sun: int | None = None
    chain_parameters_hash: str | None = None


@dataclass(frozen=True)
class TronResourceEstimate:
    energy_required: int
    energy_available: int
    bandwidth_required: int
    bandwidth_available: int
    energy_fee_sun: int
    bandwidth_fee_sun: int
    estimated_fee_sun: int
    maximum_fee_sun: int
    estimated_fee_trx: Decimal
    maximum_fee_trx: Decimal
    estimated_fee_usd: Decimal | None
    sender_account_active: bool
    recipient_account_active: bool
    activation_fee_sun: int
    provider_id: str
    observed_at: datetime
    sender_trx_balance_sun: int | None = None
    chain_parameters_hash: str | None = None

    def as_json(self) -> dict[str, bool | int | str | None]:
        return {
            "energy_required": self.energy_required,
            "energy_available": self.energy_available,
            "bandwidth_required": self.bandwidth_required,
            "bandwidth_available": self.bandwidth_available,
            "energy_fee_sun": self.energy_fee_sun,
            "bandwidth_fee_sun": self.bandwidth_fee_sun,
            "estimated_fee_sun": self.estimated_fee_sun,
            "maximum_fee_sun": self.maximum_fee_sun,
            "estimated_fee_trx": format(self.estimated_fee_trx, "f"),
            "maximum_fee_trx": format(self.maximum_fee_trx, "f"),
            "estimated_fee_usd": (
                format(self.estimated_fee_usd, "f")
                if self.estimated_fee_usd is not None
                else None
            ),
            "sender_account_active": self.sender_account_active,
            "recipient_account_active": self.recipient_account_active,
            "activation_fee_sun": self.activation_fee_sun,
            "sender_trx_balance_sun": self.sender_trx_balance_sun,
            "chain_parameters_hash": self.chain_parameters_hash,
            "provider_id": self.provider_id,
            "observed_at": self.observed_at.isoformat(),
        }


class TronTrc20TransactionBuilder:
    """Build and validate the ABI payload only; it performs no RPC or signing."""

    @staticmethod
    def _address_payload(address: str) -> bytes:
        canonical = validate_tron_address(address)
        import base58

        decoded = base58.b58decode(canonical)
        payload = decoded[:-4]
        if len(payload) != 21 or payload[:1] != _TRON_BASE58_PREFIX:
            raise TronWithdrawalError("TRON address payload is invalid")
        return payload

    @classmethod
    def build_transfer(
        cls,
        *,
        network: SupportedNetwork,
        token: SupportedToken,
        recipient_address: str,
        amount: Decimal,
        quote_id: UUID,
        wallet_id: int,
    ) -> TronTrc20Call:
        return cls._build_transfer(
            network=network,
            token=token,
            recipient_address=recipient_address,
            amount=amount,
            source_commitment={
                "wallet_id": wallet_id,
                "quote_id": str(quote_id),
            },
        )

    @classmethod
    def build_transfer_for_source(
        cls,
        *,
        network: SupportedNetwork,
        token: SupportedToken,
        recipient_address: str,
        amount: Decimal,
        source_fingerprint: str,
    ) -> TronTrc20Call:
        if not isinstance(source_fingerprint, str) or not re.fullmatch(
            r"[0-9a-f]{64}", source_fingerprint
        ):
            raise TronWithdrawalError("Payout source fingerprint is invalid")
        return cls._build_transfer(
            network=network,
            token=token,
            recipient_address=recipient_address,
            amount=amount,
            source_commitment={"source_fingerprint": source_fingerprint},
        )

    @classmethod
    def _build_transfer(
        cls,
        *,
        network: SupportedNetwork,
        token: SupportedToken,
        recipient_address: str,
        amount: Decimal,
        source_commitment: dict[str, object],
    ) -> TronTrc20Call:
        if network.key == "tron_shasta":
            if (
                network.network_family != "tron"
                or network.chain_id is not None
                or not network.is_testnet
                or token.symbol.upper() != "USDT"
                or token.kind != AssetKind.TRC20
                or not token.contract_address
                or token.decimals != 6
            ):
                raise TronWithdrawalError(
                    "Shasta USDT TRC-20 identity is not configured"
                )
            try:
                contract_address = validate_tron_address(token.contract_address)
            except ValueError as exc:
                raise TronWithdrawalError(
                    "Shasta USDT contract is not a valid TRON address"
                ) from exc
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
            contract_address = TRON_MAINNET_USDT_CONTRACT
        network_key = network.key
        if token.network_id != network.id:
            raise TronWithdrawalError("USDT token is not registered on this network")
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
            raise TronWithdrawalError("USDT withdrawal amount must be positive and finite")
        scaled = amount.scaleb(token.decimals)
        if scaled != scaled.to_integral_value():
            raise TronWithdrawalError("USDT amount exceeds six decimal places")
        amount_base_units = int(scaled)
        if amount_base_units >= 1 << 256:
            raise TronWithdrawalError("USDT amount exceeds uint256")

        recipient = validate_tron_address(recipient_address)
        recipient_payload = cls._address_payload(recipient)[1:]
        calldata = (
            _TRANSFER_SELECTOR
            + recipient_payload.hex().rjust(64, "0")
            + amount_base_units.to_bytes(32, "big").hex()
        )
        commitment = {
            "network": network_key,
            "contract": contract_address,
            **source_commitment,
            "recipient": recipient,
            "amount_base_units": amount_base_units,
            "calldata": calldata,
        }
        fingerprint = hashlib.sha256(
            json.dumps(commitment, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return TronTrc20Call(
            network_key=network_key,
            contract_address=contract_address,
            recipient_address=recipient,
            amount_base_units=amount_base_units,
            calldata=calldata,
            intent_fingerprint=fingerprint,
        )

    @classmethod
    def validate_unsigned_transaction(
        cls,
        unsigned_transaction: Mapping[str, Any],
        *,
        owner_address: str,
        call: TronTrc20Call,
        now_ms: int | None = None,
        maximum_lifetime_ms: int = 120_000,
        maximum_fee_sun: int,
    ) -> None:
        if not isinstance(unsigned_transaction, Mapping):
            raise TronWithdrawalError("Unsigned transaction must be an object")
        if set(unsigned_transaction) != {"raw_data"}:
            raise TronWithdrawalError("Expected an unsigned transaction")
        raw_data = unsigned_transaction.get("raw_data")
        if not isinstance(raw_data, Mapping) or set(raw_data) - _ALLOWED_RAW_FIELDS:
            raise TronWithdrawalError("Unsigned transaction contains unexpected fields")
        if not _ALLOWED_RAW_FIELDS.issubset(raw_data):
            raise TronWithdrawalError("Unsigned transaction is incomplete")

        owner_hex = cls._address_payload(owner_address).hex()
        contract_hex = cls._address_payload(call.contract_address).hex()
        contracts = raw_data.get("contract")
        if not isinstance(contracts, list) or len(contracts) != 1:
            raise TronWithdrawalError("Expected one TRC-20 contract call")
        contract = contracts[0]
        if (
            not isinstance(contract, Mapping)
            or set(contract) != {"type", "parameter"}
            or contract.get("type") != "TriggerSmartContract"
        ):
            raise TronWithdrawalError("Unexpected TRON contract type")
        parameter = contract.get("parameter")
        value = parameter.get("value") if isinstance(parameter, Mapping) else None
        if (
            not isinstance(parameter, Mapping)
            or set(parameter) != {"type_url", "value"}
            or parameter.get("type_url")
            != "type.googleapis.com/protocol.TriggerSmartContract"
            or not isinstance(value, Mapping)
            or set(value)
            != {"owner_address", "contract_address", "data", "call_value"}
        ):
            raise TronWithdrawalError("TRC-20 contract parameters are missing")

        def hex_field(name: str) -> str:
            field = value.get(name)
            if not isinstance(field, str) or not _HEX.fullmatch(field):
                raise TronWithdrawalError(f"TRC-20 {name} field is invalid")
            return field.lower()

        if hex_field("owner_address") != owner_hex:
            raise TronWithdrawalError("Unsigned transaction owner does not match wallet")
        if hex_field("contract_address") != contract_hex:
            raise TronWithdrawalError("Unsigned transaction contract is not Mainnet USDT")
        if hex_field("data") != call.calldata:
            raise TronWithdrawalError("Unsigned transaction recipient or amount changed")
        call_value = value.get("call_value", 0)
        if isinstance(call_value, bool) or call_value != 0:
            raise TronWithdrawalError("TRC-20 transaction must not transfer native TRX")

        expiration = raw_data.get("expiration")
        timestamp = raw_data.get("timestamp")
        fee_limit = raw_data.get("fee_limit")
        if any(
            isinstance(v, bool) or not isinstance(v, int)
            for v in (expiration, timestamp, fee_limit)
        ):
            raise TronWithdrawalError("Transaction timing or fee fields are invalid")
        now = int(time.time() * 1000) if now_ms is None else now_ms
        if (
            expiration <= now
            or expiration <= timestamp
            or expiration - now > maximum_lifetime_ms
            or timestamp > now
        ):
            raise TronWithdrawalError("Unsigned transaction expiration is invalid")
        if maximum_fee_sun <= 0 or fee_limit <= 0 or fee_limit > maximum_fee_sun:
            raise TronWithdrawalError("Unsigned transaction fee limit exceeds the approved cap")
        ref_bytes = raw_data.get("ref_block_bytes")
        ref_hash = raw_data.get("ref_block_hash")
        if (
            not isinstance(ref_bytes, str)
            or not re.fullmatch(r"[0-9a-fA-F]{4}", ref_bytes)
            or not isinstance(ref_hash, str)
            or not re.fullmatch(r"[0-9a-fA-F]{16}", ref_hash)
        ):
            raise TronWithdrawalError("TAPOS block reference is invalid")


class TronNativeTransactionBuilder:
    """Build and validate a native TRX TransferContract without signing it."""

    @classmethod
    def build_transfer(
        cls,
        *,
        network: SupportedNetwork,
        token: SupportedToken,
        recipient_address: str,
        amount: Decimal,
        quote_id: UUID,
        wallet_id: int,
    ) -> TronNativeCall:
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
        if token.network_id != network.id:
            raise TronWithdrawalError("TRX token is not registered on this network")
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
            raise TronWithdrawalError("TRX withdrawal amount must be positive and finite")
        scaled = amount.scaleb(TRON_MAINNET_TRX_DECIMALS)
        if scaled != scaled.to_integral_value():
            raise TronWithdrawalError("TRX amount exceeds six decimal places")
        amount_base_units = int(scaled)
        if amount_base_units >= 1 << 63:
            raise TronWithdrawalError("TRX amount exceeds the TransferContract limit")
        recipient = validate_tron_address(recipient_address)
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "network": network.key,
                    "asset": "TRX",
                    "wallet_id": wallet_id,
                    "quote_id": str(quote_id),
                    "recipient": recipient,
                    "amount_base_units": amount_base_units,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return TronNativeCall(
            network_key=network.key,
            recipient_address=recipient,
            amount_base_units=amount_base_units,
            intent_fingerprint=fingerprint,
        )

    @staticmethod
    def validate_unsigned_transaction(
        unsigned_transaction: Mapping[str, Any],
        *,
        owner_address: str,
        call: TronNativeCall,
        now_ms: int | None = None,
        maximum_lifetime_ms: int = 120_000,
        maximum_fee_sun: int,
    ) -> None:
        if not isinstance(unsigned_transaction, Mapping) or set(unsigned_transaction) != {
            "raw_data"
        }:
            raise TronWithdrawalError("Expected an unsigned native TRX transaction")
        raw_data = unsigned_transaction.get("raw_data")
        required_fields = {
            "ref_block_bytes",
            "ref_block_hash",
            "expiration",
            "timestamp",
            "contract",
        }
        if (
            not isinstance(raw_data, Mapping)
            or set(raw_data) - (_ALLOWED_RAW_FIELDS - {"fee_limit"})
            or not required_fields.issubset(raw_data)
        ):
            raise TronWithdrawalError("Native TRX transaction contains unexpected fields")
        contracts = raw_data.get("contract")
        if not isinstance(contracts, list) or len(contracts) != 1:
            raise TronWithdrawalError("Expected one native TRX transfer contract")
        contract = contracts[0]
        parameter = contract.get("parameter") if isinstance(contract, Mapping) else None
        value = parameter.get("value") if isinstance(parameter, Mapping) else None
        if (
            not isinstance(contract, Mapping)
            or set(contract) != {"type", "parameter"}
            or contract.get("type") != "TransferContract"
            or not isinstance(parameter, Mapping)
            or set(parameter) != {"type_url", "value"}
            or parameter.get("type_url")
            != "type.googleapis.com/protocol.TransferContract"
            or not isinstance(value, Mapping)
            or set(value) != {"owner_address", "to_address", "amount"}
        ):
            raise TronWithdrawalError("Native TRX transfer parameters are malformed")
        owner_hex = TronTrc20TransactionBuilder._address_payload(owner_address).hex()
        recipient_hex = TronTrc20TransactionBuilder._address_payload(
            call.recipient_address
        ).hex()
        if value.get("owner_address", "").lower() != owner_hex:
            raise TronWithdrawalError("Native TRX sender does not match the wallet")
        if value.get("to_address", "").lower() != recipient_hex:
            raise TronWithdrawalError("Native TRX recipient differs from the quote")
        amount = value.get("amount")
        if (
            isinstance(amount, bool)
            or not isinstance(amount, int)
            or amount != call.amount_base_units
        ):
            raise TronWithdrawalError("Native TRX amount differs from the quote")
        if "fee_limit" in raw_data and raw_data["fee_limit"] != 0:
            raise TronWithdrawalError("Native TRX transfer cannot set a contract fee limit")
        expiration = raw_data.get("expiration")
        timestamp = raw_data.get("timestamp")
        if any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in (expiration, timestamp)
        ):
            raise TronWithdrawalError("Native TRX transaction timing is invalid")
        now = int(time.time() * 1000) if now_ms is None else now_ms
        if (
            expiration <= now
            or expiration <= timestamp
            or expiration - now > maximum_lifetime_ms
            or timestamp > now
            or maximum_fee_sun <= 0
        ):
            raise TronWithdrawalError("Native TRX transaction expiration or fee cap is invalid")
        ref_bytes = raw_data.get("ref_block_bytes")
        ref_hash = raw_data.get("ref_block_hash")
        if (
            not isinstance(ref_bytes, str)
            or not re.fullmatch(r"[0-9a-fA-F]{4}", ref_bytes)
            or not isinstance(ref_hash, str)
            or not re.fullmatch(r"[0-9a-fA-F]{16}", ref_hash)
        ):
            raise TronWithdrawalError("TAPOS block reference is invalid")


def build_tron_withdrawal_call(
    *,
    network: SupportedNetwork,
    token: SupportedToken,
    recipient_address: str,
    amount: Decimal,
    quote_id: UUID,
    wallet_id: int,
) -> TronTransferCall:
    if token.symbol.upper() == "TRX":
        return TronNativeTransactionBuilder.build_transfer(
            network=network,
            token=token,
            recipient_address=recipient_address,
            amount=amount,
            quote_id=quote_id,
            wallet_id=wallet_id,
        )
    if token.symbol.upper() == "USDT":
        return TronTrc20TransactionBuilder.build_transfer(
            network=network,
            token=token,
            recipient_address=recipient_address,
            amount=amount,
            quote_id=quote_id,
            wallet_id=wallet_id,
        )
    raise TronWithdrawalError("Unsupported TRON withdrawal asset")


def validate_unsigned_tron_transfer(
    unsigned_transaction: Mapping[str, Any],
    *,
    owner_address: str,
    call: TronTransferCall,
    now_ms: int | None = None,
    maximum_fee_sun: int,
) -> None:
    if isinstance(call, TronNativeCall):
        TronNativeTransactionBuilder.validate_unsigned_transaction(
            unsigned_transaction,
            owner_address=owner_address,
            call=call,
            now_ms=now_ms,
            maximum_fee_sun=maximum_fee_sun,
        )
    else:
        TronTrc20TransactionBuilder.validate_unsigned_transaction(
            unsigned_transaction,
            owner_address=owner_address,
            call=call,
            now_ms=now_ms,
            maximum_fee_sun=maximum_fee_sun,
        )


class TronTrc20ResourceEstimator:
    """Price a provider's transaction simulation and live resource snapshot."""

    @staticmethod
    def estimate(
        snapshot: TronResourceSnapshot,
        *,
        maximum_fee_sun: int,
        maximum_age_seconds: int,
        now: datetime | None = None,
    ) -> TronResourceEstimate:
        observed_at = snapshot.observed_at
        current = now or datetime.now(UTC)
        if snapshot.network_key == "tron_shasta":
            if (
                not snapshot.token_contract
                or snapshot.token_contract == TRON_MAINNET_USDT_CONTRACT
                or snapshot.network_key not in {"tron_shasta"}
            ):
                raise TronWithdrawalError(
                    "Shasta USDT resource estimate is missing or mismatched"
                )
            try:
                validate_tron_address(snapshot.token_contract)
            except ValueError as exc:
                raise TronWithdrawalError(
                    "Shasta USDT contract is not a valid TRON address"
                ) from exc
        else:
            expected_contract = (
                TRON_MAINNET_NATIVE_CONTRACT_MARKER
                if snapshot.token_contract == TRON_MAINNET_NATIVE_CONTRACT_MARKER
                else TRON_MAINNET_USDT_CONTRACT
            )
            if snapshot.network_key != TRON_MAINNET_NETWORK_KEY or (
                snapshot.token_contract != expected_contract
            ):
                raise TronWithdrawalError(
                    "TRON resource estimate is missing, mismatched, or stale"
                )
        if (
            not snapshot.provider_id.strip()
            or observed_at.tzinfo is None
            or current - observed_at < timedelta(0)
            or current - observed_at > timedelta(seconds=maximum_age_seconds)
        ):
            raise TronWithdrawalError("TRON resource estimate is missing, mismatched, or stale")
        values = (
            snapshot.energy_required,
            snapshot.energy_available,
            snapshot.bandwidth_required,
            snapshot.bandwidth_available,
            snapshot.energy_fee_sun,
            snapshot.bandwidth_fee_sun,
        )
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value < 0
            for value in values
        ):
            raise TronWithdrawalError("TRON resource values must be non-negative integers")
        native_transfer = snapshot.token_contract == TRON_MAINNET_NATIVE_CONTRACT_MARKER
        if (
            (snapshot.energy_required == 0 and not native_transfer)
            or snapshot.bandwidth_required == 0
            or (native_transfer and snapshot.energy_required != 0)
        ):
            raise TronWithdrawalError("TRON simulation returned incomplete resource requirements")
        if (
            type(snapshot.sender_account_active) is not bool
            or type(snapshot.recipient_account_active) is not bool
            or not snapshot.sender_account_active
            or not snapshot.recipient_account_active
            or type(snapshot.activation_fee_sun) is not int
            or snapshot.activation_fee_sun < 0
        ):
            raise TronWithdrawalError(
                "TRON sender or recipient activation requirements are not satisfied"
            )
        if (
            (not native_transfer and snapshot.energy_fee_sun <= 0)
            or snapshot.bandwidth_fee_sun <= 0
        ):
            raise TronWithdrawalError("Current TRON resource prices are unavailable")
        if isinstance(maximum_fee_sun, bool) or maximum_fee_sun <= 0:
            raise TronWithdrawalError("A positive configured TRX fee cap is required")
        if maximum_age_seconds <= 0:
            raise TronWithdrawalError("Resource freshness bound is invalid")

        energy_burn = max(0, snapshot.energy_required - snapshot.energy_available)
        bandwidth_burn = max(
            0,
            snapshot.bandwidth_required - snapshot.bandwidth_available,
        )
        raw_fee_sun = (
            energy_burn * snapshot.energy_fee_sun
            + bandwidth_burn * snapshot.bandwidth_fee_sun
        )
        # A 25% margin covers estimation variance; configured cap still dominates.
        estimated_fee_sun = (raw_fee_sun * 125 + 99) // 100
        if estimated_fee_sun > maximum_fee_sun:
            raise TronWithdrawalError("Conservative TRON fee estimate exceeds configured cap")

        fee_usd: Decimal | None = None
        if snapshot.trx_price_usd is not None:
            price_time = snapshot.trx_price_observed_at
            if (
                not snapshot.trx_price_usd.is_finite()
                or snapshot.trx_price_usd <= 0
                or price_time is None
                or price_time.tzinfo is None
                or current - price_time < timedelta(0)
                or current - price_time > timedelta(seconds=maximum_age_seconds)
            ):
                raise TronWithdrawalError("TRX USD quote is invalid or stale")
            fee_usd = (
                Decimal(estimated_fee_sun)
                / _SUN_PER_TRX
                * snapshot.trx_price_usd
            )
        elif snapshot.trx_price_observed_at is not None:
            raise TronWithdrawalError("TRX USD quote timestamp has no price")

        return TronResourceEstimate(
            energy_required=snapshot.energy_required,
            energy_available=snapshot.energy_available,
            bandwidth_required=snapshot.bandwidth_required,
            bandwidth_available=snapshot.bandwidth_available,
            energy_fee_sun=snapshot.energy_fee_sun,
            bandwidth_fee_sun=snapshot.bandwidth_fee_sun,
            estimated_fee_sun=estimated_fee_sun,
            maximum_fee_sun=maximum_fee_sun,
            estimated_fee_trx=Decimal(estimated_fee_sun) / _SUN_PER_TRX,
            maximum_fee_trx=Decimal(maximum_fee_sun) / _SUN_PER_TRX,
            estimated_fee_usd=fee_usd,
            sender_account_active=snapshot.sender_account_active,
            recipient_account_active=snapshot.recipient_account_active,
            activation_fee_sun=snapshot.activation_fee_sun,
            provider_id=snapshot.provider_id,
            observed_at=observed_at,
            sender_trx_balance_sun=snapshot.sender_trx_balance_sun,
            chain_parameters_hash=snapshot.chain_parameters_hash,
        )


class TronWithdrawalIntentService:
    """Persist reviewable intents; signing and broadcast remain globally gated."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        resource_max_age_seconds: int = 30,
    ) -> None:
        self.session = session
        self.resource_max_age_seconds = resource_max_age_seconds

    async def prepare(
        self,
        *,
        quote_id: UUID,
        user_id: int,
    ) -> TronWithdrawalIntent:
        quote = await self.session.scalar(
            select(TransferQuote)
            .where(
                TransferQuote.id == quote_id,
                TransferQuote.user_id == user_id,
            )
            .with_for_update()
        )
        if quote is None:
            raise LookupError("Withdrawal quote was not found")
        network = await self.session.get(SupportedNetwork, quote.network_id)
        token = await self.session.get(SupportedToken, quote.asset_token_id)
        fee_token = await self.session.get(SupportedToken, quote.fee_token_id)
        network_fee_token = (
            await self.session.get(SupportedToken, quote.network_fee_token_id)
            if quote.network_fee_token_id is not None
            else None
        )
        if network is None or token is None or fee_token is None:
            raise TronWithdrawalError("Withdrawal quote asset identity is missing")
        try:
            TransferQuoteService.validate_quote_snapshot(
                quote,
                network=network,
                token=token,
                fee_token=fee_token,
                network_fee_token=network_fee_token,
            )
            if network.key == "tron_shasta":
                if (
                    network.network_family != "tron"
                    or network.chain_id is not None
                    or not network.is_testnet
                    or not network.is_active
                    or token.symbol.upper() != "USDT"
                    or token.kind != AssetKind.TRC20
                    or not token.contract_address
                    or token.decimals != 6
                    or not token.is_active
                ):
                    raise TronWithdrawalError(
                        "Shasta USDT TRC-20 route is not configured"
                    )
            elif network.key == TRON_MAINNET_NETWORK_KEY:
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
                    raise TronWithdrawalError(
                        "Only configured Mainnet TRX and USDT routes are supported"
                    )
            else:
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
        except (TransferQuoteIntegrityError, ValueError) as exc:
            raise TronWithdrawalError(
                "Saved quote does not match a supported TRON withdrawal route"
            ) from exc
        if (
            quote.operation_type != "withdrawal"
            or quote.recipient_address is None
            or quote.idempotency_key is None
            or fee_token.symbol.upper() != "USDT"
            or fee_token.decimals != TRON_MAINNET_USDT_DECIMALS
            or fee_token.network_id != network.id
            or quote.platform_fee_amount != PLATFORM_FEE_USDT
            or network_fee_token is None
            or network_fee_token.symbol.upper() != "TRX"
            or network_fee_token.kind != AssetKind.NATIVE
            or network_fee_token.decimals != 6
            or network_fee_token.network_id != network.id
            or quote.maximum_network_fee is None
            or quote.expires_at <= datetime.now(UTC)
        ):
            raise TronWithdrawalError("Withdrawal quote is incomplete, expired, or inconsistent")
        recipient = validate_tron_address(quote.recipient_address)
        provenance = quote.price_provenance
        resource_estimate = (
            provenance.get("tron_resource_estimate")
            if isinstance(provenance, dict)
            else None
        )
        if not isinstance(resource_estimate, dict):
            raise TronWithdrawalError("Saved quote has no TRON resource estimate")
        try:
            estimate_time = datetime.fromisoformat(str(resource_estimate["observed_at"]))
            estimate_max_fee_sun = int(resource_estimate["maximum_fee_sun"])
            estimate_fee_sun = int(resource_estimate["estimated_fee_sun"])
            estimate_provider = str(resource_estimate["provider_id"])
        except (KeyError, TypeError, ValueError):
            raise TronWithdrawalError("Saved TRON resource estimate is malformed") from None
        now = datetime.now(UTC)
        if (
            estimate_time.tzinfo is None
            or now - estimate_time < timedelta(0)
            or now - estimate_time > timedelta(seconds=self.resource_max_age_seconds)
            or estimate_max_fee_sun <= 0
            or estimate_fee_sun < 0
            or estimate_fee_sun > estimate_max_fee_sun
            or not estimate_provider
            or Decimal(estimate_max_fee_sun).scaleb(-6)
            != Decimal(str(quote.maximum_network_fee))
            or Decimal(estimate_fee_sun).scaleb(-6)
            != Decimal(str(quote.estimated_network_fee))
        ):
            raise TronWithdrawalError("Saved TRON resource estimate is stale or mismatched")
        fingerprint = self._intent_fingerprint(
            quote=quote,
            network=network,
            token=token,
            recipient=recipient,
        )
        existing = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.quote_id == quote.id)
            .with_for_update()
        )
        if existing is not None:
            if existing.intent_fingerprint != fingerprint:
                raise TronWithdrawalError("Saved withdrawal intent does not match its quote")
            return existing

        intent = TronWithdrawalIntent(
            id=uuid4(),
            quote_id=quote.id,
            status="CREATED",
            intent_fingerprint=fingerprint,
            resource_estimate=resource_estimate,
        )
        self.session.add(intent)
        await self.session.flush()
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state=None,
                to_state="CREATED",
                actor="withdrawal-quote-service",
                evidence_hash=fingerprint,
            )
        )
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state="CREATED",
                to_state="QUOTED",
                actor="withdrawal-quote-service",
                evidence_hash=fingerprint,
            )
        )
        intent.status = "QUOTED"
        await self.session.flush()
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state="QUOTED",
                to_state="AWAITING_CONFIRMATION",
                actor="withdrawal-quote-service",
                evidence_hash=fingerprint,
            )
        )
        intent.status = "AWAITING_CONFIRMATION"
        await self.session.commit()
        await self.session.refresh(intent)
        return intent

    async def confirm(self, *, quote_id: UUID, user_id: int) -> TronWithdrawalIntent:
        from app.services.financial_ledger_service import FinancialLedgerService

        existing = await self.get_for_user(quote_id=quote_id, user_id=user_id)
        if existing is None:
            raise LookupError("Prepared TRON withdrawal was not found")
        if existing.status in {
            "RESERVED",
            "APPROVED",
            "SIGNING",
            "SIGNED",
            "SUBMITTED",
            "CONFIRMING",
            "COMPLETED",
            "FAILED",
            "UNCERTAIN",
            "MANUAL_REVIEW",
        }:
            if existing.operation_id is not None:
                await FinancialLedgerService(
                    self.session
                ).verify_tron_withdrawal_reservation(
                    operation_id=existing.operation_id,
                    user_id=user_id,
                )
            return existing
        if existing.status != "AWAITING_CONFIRMATION":
            raise TronWithdrawalError("Withdrawal is no longer confirmable")

        ledger = FinancialLedgerService(self.session)
        await ledger.reserve_tron_withdrawal(
            quote_id=quote_id,
            user_id=user_id,
            resource_max_age_seconds=self.resource_max_age_seconds,
        )
        reserved = await self.get_for_user(quote_id=quote_id, user_id=user_id)
        if reserved is None or reserved.status != "RESERVED":
            raise TronWithdrawalError("TRON withdrawal reservation was not persisted")
        return reserved

    async def admin_approve(
        self,
        *,
        quote_id: UUID,
        actor: str,
        commit: bool = True,
    ) -> TronWithdrawalIntent:
        from app.database.models import FinancialOperation, WithdrawalReviewDecision
        from app.services.financial_ledger_service import FinancialLedgerConflict

        actor = actor.strip()
        if not actor or len(actor) > 128:
            raise ValueError("A valid review actor is required")
        quote = await self.session.scalar(
            select(TransferQuote)
            .where(
                TransferQuote.id == quote_id,
                TransferQuote.operation_type == "withdrawal",
            )
            .with_for_update()
        )
        intent = await self.session.scalar(
            select(TronWithdrawalIntent)
            .where(TronWithdrawalIntent.quote_id == quote_id)
            .with_for_update()
        )
        if quote is None or intent is None or intent.operation_id is None:
            raise LookupError("Reserved TRON withdrawal was not found")
        operation = await self.session.scalar(
            select(FinancialOperation)
            .where(FinancialOperation.id == intent.operation_id)
            .with_for_update()
        )
        decision = await self.session.scalar(
            select(WithdrawalReviewDecision).where(
                WithdrawalReviewDecision.operation_id == intent.operation_id
            )
        )
        if (
            operation is None
            or operation.quote_id != quote.id
            or operation.status != "reserved"
            or operation.review_status != "approved"
            or decision is None
            or decision.action != "approved"
        ):
            raise FinancialLedgerConflict(
                "TRON withdrawal has no matching approved operator decision"
            )
        from app.services.financial_ledger_service import FinancialLedgerService

        await FinancialLedgerService(
            self.session
        ).verify_tron_withdrawal_reservation(
            operation_id=operation.id,
            user_id=quote.user_id,
        )
        if intent.status == "APPROVED":
            return intent
        if intent.status != "RESERVED":
            raise FinancialLedgerConflict(
                "Only a reserved TRON withdrawal can be approved"
            )
        old_status = intent.status
        intent.status = "APPROVED"
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state=old_status,
                to_state="APPROVED",
                actor=actor,
                evidence_hash=self._audit_fingerprint(
                    {
                        "decision_idempotency_key": decision.idempotency_key,
                        "intent_fingerprint": intent.intent_fingerprint,
                        "quote_id": str(quote.id),
                        "actor": actor,
                    }
                ),
            )
        )
        if commit:
            await self.session.commit()
            await self.session.refresh(intent)
        else:
            await self.session.flush()
        return intent

    async def cancel(
        self,
        *,
        quote_id: UUID,
        user_id: int,
    ) -> TronWithdrawalIntent:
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
        if intent.status in {"CANCELLED", "EXPIRED"}:
            return intent
        if intent.status != "AWAITING_CONFIRMATION" or quote.status != "quoted":
            raise TronWithdrawalError(
                "Only an unreserved withdrawal awaiting confirmation can be cancelled"
            )
        now = datetime.now(UTC)
        if quote.expires_at <= now:
            new_status = "EXPIRED"
            quote.status = "expired"
        else:
            new_status = "CANCELLED"
            quote.status = "cancelled"
        old_status = intent.status
        intent.status = new_status
        evidence_hash = self._audit_fingerprint(
            {
                "intent_fingerprint": intent.intent_fingerprint,
                "quote_id": str(quote.id),
                "user_id": user_id,
                "state": new_status,
            }
        )
        self.session.add(
            TronWithdrawalAuditEvent(
                intent_id=intent.id,
                from_state=old_status,
                to_state=new_status,
                actor=f"user:{user_id}",
                evidence_hash=evidence_hash,
            )
        )
        await self.session.commit()
        await self.session.refresh(intent)
        return intent

    @staticmethod
    def _intent_fingerprint(
        *,
        quote: TransferQuote,
        network: SupportedNetwork,
        token: SupportedToken,
        recipient: str,
    ) -> str:
        fingerprint_data = {
            "quote_id": str(quote.id),
            "user_id": quote.user_id,
            "wallet_id": quote.wallet_id,
            "network_id": network.id,
            "token_id": token.id,
            "contract": (
                token.contract_address
                if network.key == "tron_shasta"
                else token.contract_address or TRON_MAINNET_NATIVE_CONTRACT_MARKER
            ),
            "recipient": recipient,
            "amount": str(quote.amount),
            "fee": str(quote.platform_fee_amount),
            "network_fee": str(quote.maximum_network_fee),
            "request_fingerprint": quote.request_fingerprint,
        }
        return TronWithdrawalIntentService._audit_fingerprint(fingerprint_data)

    @staticmethod
    def _audit_fingerprint(value: dict[str, object]) -> str:
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    async def get_for_user(
        self,
        *,
        quote_id: UUID,
        user_id: int,
    ) -> TronWithdrawalIntent | None:
        return await self.session.scalar(
            select(TronWithdrawalIntent)
            .join(TransferQuote, TransferQuote.id == TronWithdrawalIntent.quote_id)
            .where(
                TransferQuote.id == quote_id,
                TransferQuote.user_id == user_id,
            )
        )

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from uuid import UUID

from app.database.models import (
    BingxPayoutDestinationVersion,
    FeeAssessment,
    FinancialOperation,
    SupportedNetwork,
    SupportedToken,
    TransferQuote,
)


def _numeric(value: object) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("Payout fingerprint input must be a finite PostgreSQL Decimal")
    return value


def compute_fee_payout_intent_fingerprint(
    *,
    payout_id: UUID,
    operation: FinancialOperation,
    quote: TransferQuote,
    assessment: FeeAssessment,
    fee_token: SupportedToken,
    destination: BingxPayoutDestinationVersion,
    network: SupportedNetwork,
    destination_token: SupportedToken,
    amount_base_units: int,
    fee_policy_version: str,
) -> str:
    destination_network = {
        "id": network.id,
        "key": network.key,
        "family": network.network_family,
        "chain_id": network.chain_id,
        "is_testnet": network.is_testnet,
    }
    destination_token_payload = {
        "id": destination_token.id,
        "network_id": destination_token.network_id,
        "symbol": destination_token.symbol,
        "kind": destination_token.kind.value,
        "decimals": destination_token.decimals,
        "contract_address": destination_token.contract_address,
    }
    if network.key == "tron_mainnet":
        destination_network["is_active"] = network.is_active
        destination_token_payload["is_active"] = destination_token.is_active
    payload = {
        "payout_id": str(payout_id),
        "operation": {
            "id": str(operation.id),
            "quote_id": str(operation.quote_id),
            "operation_type": operation.operation_type,
            "idempotency_key": operation.idempotency_key,
            "status": operation.status,
        },
        "quote": {
            "id": str(quote.id),
            "request_fingerprint": quote.request_fingerprint,
            "status": quote.status,
            "network_id": quote.network_id,
            "asset_token_id": quote.asset_token_id,
            "fee_token_id": quote.fee_token_id,
            "amount": str(_numeric(quote.amount)),
            "amount_usd": str(_numeric(quote.amount_usd)),
            "platform_fee_amount": str(_numeric(quote.platform_fee_amount)),
            "platform_fee_usd": str(_numeric(quote.platform_fee_usd)),
            "policy_version": quote.policy_version,
        },
        "assessment": {
            "id": str(assessment.id),
            "operation_id": str(assessment.operation_id),
            "network_id": assessment.network_id,
            "fee_token_id": assessment.fee_token_id,
            "fee_amount": str(_numeric(assessment.fee_amount)),
            "fee_usd_amount": str(_numeric(assessment.fee_usd_amount)),
            "status": assessment.status,
        },
        "fee_token": {
            "id": fee_token.id,
            "network_id": fee_token.network_id,
            "symbol": fee_token.symbol,
            "kind": fee_token.kind.value,
            "decimals": fee_token.decimals,
            "contract_address": fee_token.contract_address,
        },
        "payout": {
            "amount_base_units": amount_base_units,
            "fee_policy_version": fee_policy_version,
        },
        "destination": {
            "id": str(destination.id),
            "exchange": destination.exchange,
            "network_id": destination.network_id,
            "asset_token_id": destination.asset_token_id,
            "version_number": destination.version_number,
            "address": destination.destination_address,
            "address_fingerprint": destination.address_fingerprint,
        },
        "destination_network": destination_network,
        "destination_token": destination_token_payload,
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(
        b"nori:fee-payout-intent:v1\x00" + canonical
    ).hexdigest()

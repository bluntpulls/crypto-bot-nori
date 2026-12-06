from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.core.config import Settings
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
    TRON_MAINNET_USDT_DECIMALS,
)
from app.services.tron_wallet import validate_tron_address

_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{1,63}\Z")
_VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{1,63}\Z")
_AWS_REGION = re.compile(r"(?:[a-z]{2}-[a-z]+-\d|[a-z]{2}-gov-[a-z]+-\d)\Z")
_AWS_KMS_KEY_ARN = re.compile(
    r"arn:(?:aws|aws-us-gov):kms:([a-z0-9-]+):\d{12}:key/"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_SECRET_REFERENCE_PREFIXES = ("env://", "vault://", "aws-sm://", "gcp-sm://")
_PLACEHOLDERS = {
    "",
    "changeme",
    "change-me",
    "example",
    "example.invalid",
    "localhost",
    "none",
    "replace-me",
    "replace_me",
    "your-api-key",
    "your-provider",
    "your-secret",
}


@dataclass(frozen=True)
class TreasuryInfrastructureConfiguration:
    config_fingerprint: str


class TreasuryInfrastructureConfigurationError(ValueError):
    """Production Treasury infrastructure configuration is incomplete or unsafe."""


def treasury_infrastructure_configuration_errors(
    settings: Settings,
) -> tuple[str, ...]:
    errors: list[str] = []
    primary = _https_endpoint_host(settings.tron_mainnet_rpc_url)
    secondary = _https_endpoint_host(settings.tron_mainnet_secondary_rpc_url)
    signer_endpoint = _https_endpoint_host(settings.treasury_signer_endpoint)
    broadcaster_endpoint = _https_endpoint_host(settings.treasury_broadcaster_endpoint)

    if settings.network_mode != "testnet":
        errors.append("network_mode_must_remain_testnet")
    if primary is None or primary != "api.trongrid.io":
        errors.append("primary_rpc_must_be_official_trongrid_mainnet")
    if secondary is None:
        errors.append("secondary_mainnet_rpc_endpoint_required")
    elif secondary == primary:
        errors.append("rpc_providers_must_be_independent")
    if not _valid_identifier(settings.tron_mainnet_primary_provider_id):
        errors.append("primary_provider_identity_required")
    if not _valid_identifier(settings.tron_mainnet_secondary_provider_id):
        errors.append("secondary_provider_identity_required")
    elif (
        settings.tron_mainnet_primary_provider_id.strip().lower()
        == settings.tron_mainnet_secondary_provider_id.strip().lower()
    ):
        errors.append("rpc_provider_identities_must_differ")
    if not _usable_secret(settings.tron_mainnet_api_key.get_secret_value()):
        errors.append("primary_rpc_credential_required")
    if not _usable_secret(settings.tron_mainnet_secondary_api_key.get_secret_value()):
        errors.append("secondary_rpc_credential_required")

    if not _valid_treasury_address(settings.treasury_tron_mainnet_address):
        errors.append("canonical_mainnet_treasury_address_required")
    if settings.treasury_tron_network_key != TRON_MAINNET_NETWORK_KEY:
        errors.append("treasury_network_identity_must_be_tron_mainnet")
    if (
        settings.treasury_tron_mainnet_usdt_contract
        != TRON_MAINNET_USDT_CONTRACT
    ):
        errors.append("official_mainnet_usdt_contract_required")
    if settings.treasury_tron_mainnet_usdt_decimals != TRON_MAINNET_USDT_DECIMALS:
        errors.append("official_mainnet_usdt_decimals_required")

    if not _VERSION.fullmatch(settings.treasury_infrastructure_version.strip()):
        errors.append("infrastructure_version_required")
    if not _valid_identifier(settings.treasury_signer_provider_id):
        errors.append("signer_provider_identity_required")
    if not _valid_identifier(settings.treasury_signer_id):
        errors.append("signer_identity_required")
    if signer_endpoint is None:
        errors.append("signer_https_endpoint_required")
    if not _valid_secret_reference(settings.treasury_signer_credentials_ref):
        errors.append("signer_secret_reference_required")
    if (
        settings.treasury_signing_mode not in {"external_signer", "hsm", "kms"}
        or not settings.treasury_signing_authorization_audience.strip()
    ):
        errors.append("signer_mode_and_audience_required")
    if (
        settings.treasury_signing_mode == "kms"
        and not aws_kms_configuration_present(settings)
    ):
        errors.append("aws_kms_region_and_pinned_key_arn_required")
    if (
        not 0.5 <= settings.treasury_signer_request_timeout_seconds <= 10
        or type(settings.treasury_signer_max_retries) is not int
        or settings.treasury_signer_max_retries != 0
    ):
        errors.append("signer_timeout_or_retry_policy_unsafe")

    if not _valid_identifier(settings.treasury_broadcaster_provider_id):
        errors.append("broadcaster_provider_identity_required")
    if broadcaster_endpoint is None:
        errors.append("broadcaster_https_endpoint_required")
    if not _valid_secret_reference(settings.treasury_broadcaster_credentials_ref):
        errors.append("broadcaster_secret_reference_required")
    if (
        not 0.5 <= settings.treasury_broadcaster_request_timeout_seconds <= 15
        or type(settings.treasury_broadcaster_max_retries) is not int
        or settings.treasury_broadcaster_max_retries != 0
    ):
        errors.append("broadcaster_timeout_or_retry_policy_unsafe")

    if (
        not 0.5 <= settings.tron_mainnet_request_timeout_seconds <= 30
        or type(settings.tron_mainnet_max_retries) is not int
        or not 0 <= settings.tron_mainnet_max_retries <= 3
    ):
        errors.append("rpc_timeout_or_retry_policy_unsafe")
    if (
        type(settings.tron_mainnet_liquidity_max_age_seconds) is not int
        or not 30 <= settings.tron_mainnet_liquidity_max_age_seconds <= 300
        or type(settings.tron_mainnet_health_max_age_seconds) is not int
        or not 30 <= settings.tron_mainnet_health_max_age_seconds <= 900
        or settings.tron_mainnet_liquidity_max_age_seconds
        > settings.tron_mainnet_health_max_age_seconds
    ):
        errors.append("health_or_evidence_freshness_threshold_unsafe")
    if type(settings.tron_withdrawal_max_fee_sun) is not int or not (
        0 < settings.tron_withdrawal_max_fee_sun <= 100_000_000_000
    ):
        errors.append("positive_bounded_network_fee_ceiling_required")

    enabled_execution_flags = (
        settings.treasury_signing_enabled,
        settings.treasury_payout_processing_enabled,
        settings.treasury_outbox_release_enabled,
        settings.treasury_outbox_recovery_enabled,
        settings.treasury_signing_recovery_enabled,
        settings.treasury_broadcast_recovery_enabled,
        settings.treasury_chain_reconciliation_enabled,
        settings.treasury_clearing_reconciliation_enabled,
        settings.treasury_bingx_reconciliation_enabled,
        settings.bingx_deposit_history_enabled,
    )
    if any(enabled_execution_flags):
        errors.append("treasury_execution_and_exchange_flags_must_remain_disabled")

    return tuple(errors)


def validate_treasury_production_configuration(
    settings: Settings,
) -> TreasuryInfrastructureConfiguration:
    errors = treasury_infrastructure_configuration_errors(settings)
    if errors:
        raise TreasuryInfrastructureConfigurationError(
            "Invalid Treasury production infrastructure configuration: "
            + ", ".join(errors)
        )
    return TreasuryInfrastructureConfiguration(
        config_fingerprint=treasury_infrastructure_fingerprint(settings)
    )


def require_valid_treasury_infrastructure_configuration(settings: Settings) -> None:
    validate_treasury_production_configuration(settings)


def treasury_infrastructure_fingerprint(settings: Settings) -> str:
    """Fingerprint non-secret execution configuration for approval binding."""
    data = {
        "version": settings.treasury_infrastructure_version,
        "network_mode": settings.network_mode,
        "network_key": settings.treasury_tron_network_key,
        "treasury_address": settings.treasury_tron_mainnet_address,
        "usdt_contract": settings.treasury_tron_mainnet_usdt_contract,
        "usdt_decimals": settings.treasury_tron_mainnet_usdt_decimals,
        "primary_rpc": _https_endpoint_host(settings.tron_mainnet_rpc_url),
        "secondary_rpc": _https_endpoint_host(settings.tron_mainnet_secondary_rpc_url),
        "primary_provider_id": settings.tron_mainnet_primary_provider_id,
        "secondary_provider_id": settings.tron_mainnet_secondary_provider_id,
        "rpc_credentials_configured": (
            bool(settings.tron_mainnet_api_key.get_secret_value()),
            bool(settings.tron_mainnet_secondary_api_key.get_secret_value()),
        ),
        "rpc_timeout": settings.tron_mainnet_request_timeout_seconds,
        "rpc_retries": settings.tron_mainnet_max_retries,
        "liquidity_max_age": settings.tron_mainnet_liquidity_max_age_seconds,
        "health_max_age": settings.tron_mainnet_health_max_age_seconds,
        "signer": (
            settings.treasury_signer_provider_id,
            settings.treasury_signer_id,
            settings.treasury_aws_kms_region,
            settings.treasury_aws_kms_key_arn,
            _https_endpoint_host(settings.treasury_signer_endpoint),
            settings.treasury_signer_credentials_ref,
            settings.treasury_signing_authorization_audience,
            settings.treasury_signer_request_timeout_seconds,
            settings.treasury_signer_max_retries,
            settings.treasury_signing_mode,
        ),
        "broadcaster": (
            settings.treasury_broadcaster_provider_id,
            _https_endpoint_host(settings.treasury_broadcaster_endpoint),
            settings.treasury_broadcaster_credentials_ref,
            settings.treasury_broadcaster_request_timeout_seconds,
            settings.treasury_broadcaster_max_retries,
        ),
        "fee_ceiling_sun": settings.tron_withdrawal_max_fee_sun,
        "execution_flags": (
            settings.treasury_signing_enabled,
            settings.treasury_payout_processing_enabled,
            settings.treasury_outbox_release_enabled,
            settings.treasury_outbox_recovery_enabled,
            settings.treasury_signing_recovery_enabled,
            settings.treasury_broadcast_recovery_enabled,
            settings.treasury_chain_reconciliation_enabled,
            settings.treasury_clearing_reconciliation_enabled,
            settings.treasury_bingx_reconciliation_enabled,
            settings.bingx_deposit_history_enabled,
        ),
    }
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def approved_infrastructure_matches(
    settings: Settings,
    approved_fingerprint: str | None,
) -> bool:
    if not isinstance(approved_fingerprint, str) or not re.fullmatch(
        r"[0-9a-f]{64}", approved_fingerprint
    ):
        return False
    return hmac.compare_digest(
        treasury_infrastructure_fingerprint(settings),
        approved_fingerprint,
    )


def signer_configuration_present(settings: Settings) -> bool:
    return bool(
        _valid_identifier(settings.treasury_signer_provider_id)
        and _valid_identifier(settings.treasury_signer_id)
        and _https_endpoint_host(settings.treasury_signer_endpoint)
        and _valid_secret_reference(settings.treasury_signer_credentials_ref)
    )


def aws_kms_configuration_present(settings: Settings) -> bool:
    if settings.treasury_signing_mode != "kms":
        return False
    region = settings.treasury_aws_kms_region.strip().lower()
    key_arn = settings.treasury_aws_kms_key_arn.strip()
    match = _AWS_KMS_KEY_ARN.fullmatch(key_arn)
    return bool(
        _AWS_REGION.fullmatch(region)
        and match is not None
        and match.group(1) == region
    )


def broadcaster_configuration_present(settings: Settings) -> bool:
    return bool(
        _valid_identifier(settings.treasury_broadcaster_provider_id)
        and _https_endpoint_host(settings.treasury_broadcaster_endpoint)
        and _valid_secret_reference(settings.treasury_broadcaster_credentials_ref)
    )


def _https_endpoint_host(endpoint: str) -> str | None:
    if not endpoint:
        return None
    try:
        parsed = urlsplit(endpoint.strip())
        host = parsed.hostname
        if (
            parsed.scheme.lower() != "https"
            or not host
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or _is_placeholder(host)
        ):
            return None
        return host.lower().rstrip(".")
    except ValueError:
        return None


def _valid_identifier(value: str) -> bool:
    normalized = value.strip()
    return bool(
        _IDENTIFIER.fullmatch(normalized)
        and normalized.lower() not in _PLACEHOLDERS
        and normalized.lower() not in {"primary", "secondary"}
    )


def _valid_secret_reference(value: str) -> bool:
    reference = value.strip()
    return bool(
        reference.startswith(_SECRET_REFERENCE_PREFIXES)
        and len(reference) > len(reference.split("://", 1)[0]) + 3
        and not any(character.isspace() for character in reference)
        and not _is_placeholder(reference.rsplit("/", 1)[-1])
    )


def _usable_secret(value: str) -> bool:
    normalized = value.strip().lower()
    return bool(normalized and normalized not in _PLACEHOLDERS)


def _valid_treasury_address(value: str) -> bool:
    if not value or value != value.strip():
        return False
    try:
        return validate_tron_address(value) == value
    except ValueError:
        return False


def _is_placeholder(value: str) -> bool:
    normalized = value.strip().lower()
    return (
        normalized in _PLACEHOLDERS
        or normalized.endswith((".example", ".invalid", ".test"))
        or "your-" in normalized
        or "replace" in normalized
        or "change-me" in normalized
    )

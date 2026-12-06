from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import Settings
from app.core.treasury_infrastructure import (
    TreasuryInfrastructureConfigurationError,
    treasury_infrastructure_configuration_errors,
    treasury_infrastructure_fingerprint,
    validate_treasury_production_configuration,
)
from app.core.tron_mainnet import (
    TRON_MAINNET_NETWORK_KEY,
    TRON_MAINNET_USDT_CONTRACT,
)
from app.services.treasury_readiness import build_treasury_readiness_report
from app.services.tron_execution_core import TronBroadcastResult
from app.services.tron_production_integrations import TreasuryProductionSigner
from app.services.tron_wallet import tron_address_from_private_key
from app.services.tron_withdrawal_signing import TronSignerUnavailable


def _configured_settings(**updates: object) -> Settings:
    values: dict[str, object] = {
        "TELEGRAM_BOT_TOKEN": "123456:isolated-test-token",
        "NETWORK_MODE": "testnet",
        "TRON_MAINNET_RPC_URL": "https://api.trongrid.io",
        "TRON_MAINNET_API_KEY": "test-primary-key-unique",
        "TRON_MAINNET_PRIMARY_PROVIDER_ID": "trongrid-mainnet",
        "TRON_MAINNET_SECONDARY_RPC_URL": "https://secondary-node.troninfra.net",
        "TRON_MAINNET_SECONDARY_API_KEY": "test-secondary-key-unique",
        "TRON_MAINNET_SECONDARY_PROVIDER_ID": "independent-mainnet-node",
        "TREASURY_TRON_NETWORK_KEY": TRON_MAINNET_NETWORK_KEY,
        "TREASURY_TRON_MAINNET_ADDRESS": tron_address_from_private_key(
            "0" * 63 + "1"
        ),
        "TREASURY_TRON_MAINNET_USDT_CONTRACT": TRON_MAINNET_USDT_CONTRACT,
        "TREASURY_TRON_MAINNET_USDT_DECIMALS": 6,
        "TREASURY_INFRASTRUCTURE_VERSION": "stage366-isolated-v1",
        "TREASURY_SIGNER_PROVIDER_ID": "isolated-signer-service",
        "TREASURY_SIGNER_ID": "treasury-key-01",
        "TREASURY_SIGNER_ENDPOINT": "https://signer.infra-nori.net",
        "TREASURY_SIGNER_CREDENTIALS_REF": "vault://nori/test/signer",
        "TREASURY_SIGNING_MODE": "external_signer",
        "TREASURY_SIGNING_AUTHORIZATION_AUDIENCE": "nori-tron-mainnet",
        "TREASURY_SIGNER_REQUEST_TIMEOUT_SECONDS": 5,
        "TREASURY_SIGNER_MAX_RETRIES": 0,
        "TREASURY_BROADCASTER_PROVIDER_ID": "isolated-broadcaster",
        "TREASURY_BROADCASTER_ENDPOINT": "https://broadcast.infra-nori.net",
        "TREASURY_BROADCASTER_CREDENTIALS_REF": "aws-sm://nori/test/broadcaster",
        "TREASURY_BROADCASTER_REQUEST_TIMEOUT_SECONDS": 10,
        "TREASURY_BROADCASTER_MAX_RETRIES": 0,
        "TRON_MAINNET_LIQUIDITY_MAX_AGE_SECONDS": 300,
        "TRON_MAINNET_HEALTH_MAX_AGE_SECONDS": 300,
        "TRON_WITHDRAWAL_MAX_FEE_SUN": 5_000_000,
    }
    values.update(updates)
    return Settings(**values)


def test_strict_configuration_is_valid_without_enabling_execution() -> None:
    settings = _configured_settings()
    before = (
        settings.network_mode,
        settings.treasury_signing_enabled,
        settings.treasury_payout_processing_enabled,
        settings.treasury_outbox_release_enabled,
    )

    configuration = validate_treasury_production_configuration(settings)

    assert len(configuration.config_fingerprint) == 64
    assert before == (
        settings.network_mode,
        settings.treasury_signing_enabled,
        settings.treasury_payout_processing_enabled,
        settings.treasury_outbox_release_enabled,
    )
    assert treasury_infrastructure_configuration_errors(settings) == ()


@pytest.mark.parametrize(
    ("updates", "expected_error"),
    [
        ({"TRON_MAINNET_SECONDARY_RPC_URL": ""}, "secondary_mainnet_rpc_endpoint_required"),
        (
            {"TRON_MAINNET_SECONDARY_RPC_URL": "https://api.trongrid.io"},
            "rpc_providers_must_be_independent",
        ),
        (
            {"TRON_MAINNET_SECONDARY_PROVIDER_ID": "trongrid-mainnet"},
            "rpc_provider_identities_must_differ",
        ),
        (
            {"TREASURY_TRON_MAINNET_USDT_CONTRACT": "TPlaceholderContract"},
            "official_mainnet_usdt_contract_required",
        ),
        (
            {"TREASURY_TRON_MAINNET_USDT_DECIMALS": 18},
            "official_mainnet_usdt_decimals_required",
        ),
        (
            {"TREASURY_TRON_MAINNET_ADDRESS": "TInvalidAddress"},
            "canonical_mainnet_treasury_address_required",
        ),
        (
            {"TREASURY_SIGNER_MAX_RETRIES": 1},
            "signer_timeout_or_retry_policy_unsafe",
        ),
        (
            {"TREASURY_BROADCASTER_MAX_RETRIES": 1},
            "broadcaster_timeout_or_retry_policy_unsafe",
        ),
        (
            {"TREASURY_SIGNER_CREDENTIALS_REF": "replace-me"},
            "signer_secret_reference_required",
        ),
        (
            {"TREASURY_BROADCASTER_ENDPOINT": "http://broadcast.nori.net"},
            "broadcaster_https_endpoint_required",
        ),
    ],
)
def test_strict_configuration_rejects_unsafe_values(
    updates: dict[str, object],
    expected_error: str,
) -> None:
    settings = _configured_settings(**updates)

    with pytest.raises(TreasuryInfrastructureConfigurationError, match=expected_error):
        validate_treasury_production_configuration(settings)


def test_mainnet_configuration_rejects_shasta_provider_endpoint() -> None:
    with pytest.raises(ValueError, match="TRON Mainnet RPC URLs"):
        _configured_settings(TRON_MAINNET_RPC_URL="https://api.shasta.trongrid.io")


def test_production_settings_startup_requires_infrastructure_configuration() -> None:
    with pytest.raises(ValueError, match="Invalid Treasury production infrastructure"):
        Settings(
            TELEGRAM_BOT_TOKEN="123456:isolated-test-token",
            DEPLOYMENT_ENV="production",
            TELEGRAM_WEBAPP_URL="https://test.example/miniapp/",
            NETWORK_MODE="testnet",
            DATABASE_URL="postgresql+asyncpg://app:secret@postgres:5432/wallet_bot",
            REDIS_URL="redis://:secret@redis:6379/0",
            INTERNAL_API_TOKEN="i" * 32,
            OPERATOR_API_TOKEN="o" * 32,
            OPERATOR_PANEL_TOKEN="p" * 32,
        )


def test_fingerprint_binds_nonsecret_config_and_excludes_secret_values() -> None:
    initial = _configured_settings()
    changed_endpoint = _configured_settings(
        TREASURY_BROADCASTER_ENDPOINT="https://other-broadcast.infra-nori.net"
    )
    rotated_rpc_keys = _configured_settings(
        TRON_MAINNET_API_KEY="rotated-primary-test-key",
        TRON_MAINNET_SECONDARY_API_KEY="rotated-secondary-test-key",
    )

    assert treasury_infrastructure_fingerprint(initial) != (
        treasury_infrastructure_fingerprint(changed_endpoint)
    )
    assert treasury_infrastructure_fingerprint(initial) == (
        treasury_infrastructure_fingerprint(rotated_rpc_keys)
    )


def test_readiness_never_implies_permission_or_exposes_secrets() -> None:
    settings = _configured_settings(TRON_MAINNET_API_KEY="never-return-this-secret")
    now = datetime.now(UTC)
    report = build_treasury_readiness_report(
        settings,
        provider_agreement_healthy=True,
        liquidity_observed_at=now,
        mainnet_network_active=False,
        mainnet_usdt_active=False,
        now=now,
    )
    rendered = repr(report.as_dict())

    assert report.configuration_valid is True
    assert report.primary_rpc_configured is True
    assert report.secondary_rpc_configured is True
    assert report.provider_agreement_healthy is True
    assert report.treasury_liquidity_evidence_fresh is True
    assert report.mainnet_activation_state == "inactive"
    assert report.financial_execution_enabled is False
    assert report.execution_kill_switch_engaged is True
    assert report.execution_permitted is False
    assert report.readiness_state == "configured_but_execution_disabled"
    assert "never-return-this-secret" not in rendered
    assert settings.treasury_tron_mainnet_address not in rendered


@pytest.mark.parametrize(
    ("age", "contradictory"),
    [
        (timedelta(minutes=6), False),
        (timedelta(seconds=5), True),
    ],
)
def test_readiness_degrades_for_stale_or_contradictory_evidence(
    age: timedelta,
    contradictory: bool,
) -> None:
    now = datetime.now(UTC)
    report = build_treasury_readiness_report(
        _configured_settings(),
        provider_agreement_healthy=not contradictory,
        liquidity_observed_at=now - age,
        liquidity_contradictory=contradictory,
        mainnet_network_active=False,
        mainnet_usdt_active=False,
        now=now,
    )

    assert report.readiness_state == "degraded"
    assert report.execution_permitted is False
    assert report.treasury_liquidity_evidence_fresh is False


def test_kms_readiness_distinguishes_configuration_from_unimplemented_adapter() -> None:
    test_only_key_arn = (
        "arn:aws:kms:us-east-1:000000000000:key/"
        "00000000-0000-0000-0000-000000000000"
    )
    settings = _configured_settings(
        TREASURY_SIGNING_MODE="kms",
        TREASURY_AWS_KMS_REGION="us-east-1",
        TREASURY_AWS_KMS_KEY_ARN=test_only_key_arn,
    )
    now = datetime.now(UTC)
    report = build_treasury_readiness_report(
        settings,
        provider_agreement_healthy=True,
        liquidity_observed_at=now,
        mainnet_network_active=False,
        mainnet_usdt_active=False,
        now=now,
    )

    assert report.signer_interface_present is True
    assert report.aws_kms_adapter_implemented is False
    assert report.aws_kms_configured is True
    assert report.kms_connectivity_verified is None
    assert report.signer_identity_verified is None
    assert report.production_signer_approved is False
    assert report.readiness_state == "kms_adapter_not_implemented"
    assert report.execution_permitted is False


def test_kms_configuration_requires_a_region_and_pinned_key_arn() -> None:
    settings = _configured_settings(TREASURY_SIGNING_MODE="kms")

    assert "aws_kms_region_and_pinned_key_arn_required" in (
        treasury_infrastructure_configuration_errors(settings)
    )
    report = build_treasury_readiness_report(settings)
    assert report.aws_kms_configured is False
    assert report.aws_kms_adapter_implemented is False
    assert report.production_signer_approved is False


def test_kms_key_rotation_changes_the_approval_fingerprint() -> None:
    first_key_arn = (
        "arn:aws:kms:us-east-1:000000000000:key/"
        "00000000-0000-0000-0000-000000000000"
    )
    rotated_key_arn = (
        "arn:aws:kms:us-east-1:000000000000:key/"
        "11111111-1111-1111-1111-111111111111"
    )
    first = _configured_settings(
        TREASURY_SIGNING_MODE="kms",
        TREASURY_AWS_KMS_REGION="us-east-1",
        TREASURY_AWS_KMS_KEY_ARN=first_key_arn,
    )
    rotated = _configured_settings(
        TREASURY_SIGNING_MODE="kms",
        TREASURY_AWS_KMS_REGION="us-east-1",
        TREASURY_AWS_KMS_KEY_ARN=rotated_key_arn,
    )

    assert treasury_infrastructure_fingerprint(first) != (
        treasury_infrastructure_fingerprint(rotated)
    )


def test_signer_without_external_transport_is_unavailable() -> None:
    import asyncio

    signer = TreasuryProductionSigner(_configured_settings())
    with pytest.raises(TronSignerUnavailable, match="No production Treasury signer"):
        asyncio.run(
            signer.sign_transaction(
                authorization=None,  # type: ignore[arg-type]
                unsigned_transaction={},
            )
        )


def test_broadcast_outcome_defaults_preserve_uncertainty() -> None:
    accepted = TronBroadcastResult(True, "a" * 64, "response")
    ambiguous = TronBroadcastResult(False, None, "timeout")
    rejected = TronBroadcastResult(False, "a" * 64, "rejected", outcome="rejected")

    assert accepted.outcome == "accepted"
    assert ambiguous.outcome == "uncertain"
    assert rejected.outcome == "rejected"

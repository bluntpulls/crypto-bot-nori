from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.transfer_quote_service import POLICY_VERSION
from app.services.treasury_intent_service import (
    TreasuryIntentError,
    TreasuryIntentService,
)
from app.services.tron_treasury_payout import (
    TreasuryTronPayoutError,
    TreasuryTronPayoutLifecycleService,
)


def _intent(*, owner: str = "owner") -> SimpleNamespace:
    return SimpleNamespace(
        id="intent-id",
        status="approved",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        intent_fingerprint="a" * 64,
        owner_identity=owner,
        treasury_account_id="account-id",
    )


def _approval(actor: str, *, fingerprint: str = "a" * 64) -> SimpleNamespace:
    return SimpleNamespace(
        actor_identity=actor,
        status="granted",
        revoked_at=None,
        approval_expires_at=datetime.now(UTC) + timedelta(minutes=30),
        intent_fingerprint=fingerprint,
    )


class _ApprovalSession:
    def __init__(
        self,
        approvals: list[SimpleNamespace],
        *,
        requires_two_approvers: bool = True,
    ) -> None:
        self.approvals = approvals
        self.requires_two_approvers = requires_two_approvers

    async def scalar(self, _statement: object) -> SimpleNamespace:
        return SimpleNamespace(requires_two_approvers=self.requires_two_approvers)

    async def scalars(self, _statement: object) -> SimpleNamespace:
        return SimpleNamespace(all=lambda: self.approvals)


def _service(
    monkeypatch: pytest.MonkeyPatch,
    approvals: list[SimpleNamespace],
    *,
    requires_two_approvers: bool = True,
) -> TreasuryIntentService:
    service = TreasuryIntentService(
        _ApprovalSession(
            approvals,
            requires_two_approvers=requires_two_approvers,
        )
    )  # type: ignore[arg-type]

    async def fingerprint_matches(_intent: object) -> bool:
        return True

    monkeypatch.setattr(service, "_fingerprint_matches", fingerprint_matches)
    return service


@pytest.mark.asyncio
async def test_treasury_approval_requires_two_distinct_non_owner_actors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(
        monkeypatch,
        [_approval("approver-1"), _approval("approver-2")],
    )

    approvals = await service.require_current_approvals(_intent())

    assert {approval.actor_identity for approval in approvals} == {
        "approver-1",
        "approver-2",
    }


@pytest.mark.asyncio
async def test_treasury_approval_rejects_missing_or_owner_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(TreasuryIntentError, match="distinct current approvals"):
        await _service(monkeypatch, [_approval("approver-1")]).require_current_approvals(
            _intent()
        )

    with pytest.raises(TreasuryIntentError, match="Owner cannot participate"):
        await _service(
            monkeypatch,
            [_approval("owner"), _approval("approver-2")],
        ).require_current_approvals(_intent())


@pytest.mark.asyncio
async def test_treasury_approval_rejects_mismatched_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(
        monkeypatch,
        [_approval("approver-1", fingerprint="b" * 64), _approval("approver-2")],
    )

    with pytest.raises(TreasuryIntentError, match="fingerprint mismatch"):
        await service.require_current_approvals(_intent())


@pytest.mark.asyncio
async def test_payout_override_requires_two_eligible_approvers_with_weak_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_actors = frozenset({"telegram:91001", "telegram:91002"})
    service = _service(
        monkeypatch,
        [_approval("telegram:91001"), _approval("non-admin")],
        requires_two_approvers=False,
    )

    with pytest.raises(TreasuryIntentError, match="distinct current approvals"):
        await service.require_current_approvals(
            _intent(),
            minimum_approvers=2,
            eligible_actors=admin_actors,
        )

    service = _service(
        monkeypatch,
        [_approval("telegram:91001"), _approval("telegram:91002")],
        requires_two_approvers=False,
    )
    approvals = await service.require_current_approvals(
        _intent(),
        minimum_approvers=2,
        eligible_actors=admin_actors,
    )
    assert {approval.actor_identity for approval in approvals} == admin_actors


@pytest.mark.asyncio
async def test_payout_admin_filter_does_not_weaken_existing_owner_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(
        monkeypatch,
        [
            _approval("owner"),
            _approval("telegram:91001"),
            _approval("telegram:91002"),
        ],
    )

    with pytest.raises(TreasuryIntentError, match="Owner cannot participate"):
        await service.require_current_approvals(
            _intent(),
            minimum_approvers=2,
            eligible_actors=frozenset({"telegram:91001", "telegram:91002"}),
        )


def test_payout_requires_configured_admin_and_precise_fee() -> None:
    service = TreasuryTronPayoutLifecycleService(object(), admin_ids={91001})  # type: ignore[arg-type]

    assert service._require_admin("telegram:91001") == "telegram:91001"
    with pytest.raises(
        TreasuryTronPayoutError,
        match="configured Telegram administrator",
    ):
        service._require_admin("telegram:91002")

    assert service._validated_estimated_fee(Decimal("0")) == Decimal("0")
    assert service._validated_estimated_fee(Decimal("1.234567890123456789")) == Decimal(
        "1.234567890123456789"
    )
    for invalid_fee in (
        Decimal("-0.01"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("0.0000000000000000001"),
        Decimal("1000000000000000000"),
    ):
        with pytest.raises(ValueError):
            service._validated_estimated_fee(invalid_fee)


def test_payout_rejects_missing_token_contract_metadata() -> None:
    network = SimpleNamespace(
        key="tron_mainnet",
        network_family="tron",
        chain_id=None,
        is_testnet=False,
        is_active=False,
    )
    token = SimpleNamespace(
        symbol="USDT",
        kind=SimpleNamespace(value="trc20"),
        contract_address=None,
        decimals=6,
        is_active=False,
    )

    with pytest.raises(
        TreasuryTronPayoutError,
        match="token contract metadata is missing",
    ):
        TreasuryTronPayoutLifecycleService._validate_mainnet_identity(network, token)


@pytest.mark.asyncio
async def test_payout_source_rejects_reversed_fee_assessment() -> None:
    fee_assessment_id = uuid4()
    operation_id = uuid4()
    quote_id = uuid4()
    destination_id = uuid4()
    fee_token_id = 11
    network_id = 12
    payout = SimpleNamespace(
        id=uuid4(),
        fee_assessment_id=fee_assessment_id,
        status="queued",
        destination_version_id=destination_id,
        amount_base_units=20_000_000,
        intent_fingerprint="a" * 64,
        fee_policy_version=POLICY_VERSION,
    )
    assessment = SimpleNamespace(
        id=fee_assessment_id,
        operation_id=operation_id,
        status="reversed",
        network_id=network_id,
        fee_token_id=fee_token_id,
        fee_amount=Decimal("20"),
    )
    operation = SimpleNamespace(id=operation_id, quote_id=quote_id, status="succeeded")
    quote = SimpleNamespace(fee_token_id=fee_token_id, policy_version=payout.fee_policy_version)
    fee_token = SimpleNamespace()

    class _Session:
        async def get(self, model: type[object], _identity: object) -> object | None:
            if model.__name__ == "FeeAssessment":
                return assessment
            if model.__name__ == "FinancialOperation":
                return operation
            if model.__name__ == "TransferQuote":
                return quote
            if model.__name__ == "SupportedToken":
                return fee_token
            return None

    service = TreasuryTronPayoutLifecycleService(object(), admin_ids={91001})  # type: ignore[arg-type]
    service.session = _Session()  # type: ignore[assignment]

    with pytest.raises(
        TreasuryTronPayoutError,
        match="successful, final and unreversed",
    ):
        await service._validate_fee_payout_source(
            payout=payout,  # type: ignore[arg-type]
            destination=SimpleNamespace(id=destination_id),  # type: ignore[arg-type]
            network=SimpleNamespace(id=network_id),  # type: ignore[arg-type]
            destination_token=SimpleNamespace(),  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_payout_source_rejects_approval_expiry_over_24_hours() -> None:
    service = TreasuryTronPayoutLifecycleService(object(), admin_ids={91001})  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="cannot exceed 24 hours"):
        await service.create_approval_source(
            payout_id=uuid4(),
            treasury_account_id=uuid4(),
            owner_identity="owner",
            idempotency_key="expiry-over-limit",
            expires_at=datetime.now(UTC) + timedelta(hours=25),
            estimated_network_fee=Decimal("0.001"),
        )

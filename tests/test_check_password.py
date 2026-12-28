from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot.handlers import checks as check_handlers
from app.core.config import Settings
from app.database.enums import CheckStatus
from app.services.check_password import hash_check_password, verify_check_password
from app.services.check_service import CheckService


def test_check_password_hash_is_salted_and_verifies() -> None:
    first = hash_check_password("claim-secret")
    second = hash_check_password("claim-secret")

    assert first.startswith("pbkdf2_sha256$")
    assert first != "claim-secret"
    assert first != second
    assert verify_check_password("claim-secret", first)
    assert not verify_check_password("wrong-secret", first)


def test_check_password_verifier_supports_legacy_values_and_rejects_bad_hashes() -> None:
    assert not verify_check_password("legacy", "legacy")
    assert not verify_check_password(
        "claim-secret",
        "pbkdf2_sha256$999999999$bad$bad",
    )


def test_check_claim_gate_accepts_hashed_password_only_for_match() -> None:
    service = CheckService.__new__(CheckService)
    check = SimpleNamespace(
        status=CheckStatus.ACTIVE,
        expires_at=None,
        creator_user_id=1,
        max_activations=1,
        activations_used=0,
        allowed_username=None,
        password=hash_check_password("claim-secret"),
    )
    claimer = SimpleNamespace(id=2, username=None)

    service.assert_claim_gates(check=check, claimer=claimer, password="claim-secret")
    with pytest.raises(ValueError, match="Неверный пароль"):
        service.assert_claim_gates(check=check, claimer=claimer, password="wrong")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "is_member", "expected"),
    [
        ("member", None, True),
        ("administrator", None, True),
        ("restricted", True, True),
        ("restricted", False, False),
        ("left", None, False),
    ],
)
async def test_payment_check_membership_gate_rejects_restricted_nonmembers(
    status: str,
    is_member: bool | None,
    expected: bool,
) -> None:
    member = SimpleNamespace(status=status)
    if is_member is not None:
        member.is_member = is_member
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=member))

    assert await check_handlers._membership_ok(bot, -100123, 456) is expected


@pytest.mark.asyncio
async def test_editing_other_check_restrictions_does_not_copy_hash_to_fsm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored_hash = hash_check_password("claim-secret")
    check = SimpleNamespace(
        status=CheckStatus.ACTIVE,
        expires_at=None,
        password=stored_hash,
        allowed_username=None,
        required_chat_id=None,
        max_activations=1,
        note=None,
        asset_symbol="USDT",
        amount="1",
    )
    service = SimpleNamespace(get_by_code=AsyncMock(return_value=check))
    state = SimpleNamespace(
        set_state=AsyncMock(),
        update_data=AsyncMock(),
        get_data=AsyncMock(return_value={}),
    )
    callback = SimpleNamespace(
        data="check:editrest:CHECK1",
        answer=AsyncMock(),
    )
    monkeypatch.setattr(check_handlers, "_safe_edit", AsyncMock())
    monkeypatch.setattr(check_handlers.texts, "check_restrictions_summary", lambda _: "")
    monkeypatch.setattr(check_handlers, "check_edit_restrictions_kb", lambda *_: None)

    await check_handlers.check_edit_restrictions(
        callback,
        state,
        SimpleNamespace(),
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
        service,
    )

    state_data = state.update_data.await_args.kwargs
    assert state_data["password"] is True
    assert state_data["password_changed"] is False
    assert stored_hash not in state_data.values()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("password_text", "expected_password"),
    [("new-secret", "new-secret"), ("-", None)],
)
async def test_entering_password_marks_check_password_as_changed(
    monkeypatch: pytest.MonkeyPatch,
    password_text: str,
    expected_password: str | None,
) -> None:
    state = SimpleNamespace(update_data=AsyncMock())
    message = SimpleNamespace(text=password_text)
    monkeypatch.setattr(check_handlers, "_show_restrictions_hub", AsyncMock())

    await check_handlers.check_password_entered(
        message,
        state,
        Settings(TELEGRAM_BOT_TOKEN="123456789:test"),
    )

    assert state.update_data.await_args.kwargs == {
        "password": expected_password,
        "password_changed": True,
    }

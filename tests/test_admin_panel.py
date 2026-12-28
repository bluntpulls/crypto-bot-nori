from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timezone
from decimal import Decimal
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import app.api.routes.panel as panel_module
from app.api.dependencies.auth import settings_dep
from app.api.routes.panel import (
    _LOCAL_LOGIN_FAILURES,
    LOCAL_LOGIN_MAX_FAILURES,
    FeeRuleCreateBody,
    LoginBody,
    _checks,
    _panel_session,
    _panel_session_admin_id,
    _panel_session_value,
    _receipts,
    _require_panel_schema,
    _reviewed_withdrawal_items,
    _transactions,
    create_panel_fee_rule,
    panel_asset,
    panel_audit_logs,
    panel_fee_status,
    panel_feed,
    panel_login,
    panel_login_local,
    panel_status,
    router,
)
from app.bot.handlers.admin_panel import _panel_url, open_admin
from app.core.config import Settings
from app.database.session import get_session

ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "app" / "admin_panel"


def test_admin_navigation_has_operational_sections() -> None:
    html = (PANEL / "index.html").read_text(encoding="utf-8")
    app = (PANEL / "app.js").read_text(encoding="utf-8")

    for label in (
        "Пользователи",
        "Кошельки",
        "Транзакции",
        "Депозиты",
        "Выводы",
        "Treasury",
    ):
        assert label in html
    assert 'data-view="users"' in html
    assert 'data-view="wallets"' in html
    assert 'data-view="deposits"' in html
    assert 'data-view="withdrawals"' in html
    assert 'data-view="treasury"' in html
    assert "pending_transactions" in app
    assert "backfill_addresses" in app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "revision",
    [
        "0051_schema_drift_alignment",
        "0052_fee_payout_policy_alignment",
        "0053_scoped_wallet_creation",
        "0054_hash_check_passwords",
        "0055_bind_quote_wallet",
        "0056_testnet_deposit_ledger",
        "0057_testnet_deposit_guard",
        "0059_wallet_scan_bootstrap",
        "0060_admin_withdrawal_review",
        "0061_review_guard",
    ],
)
async def test_panel_schema_gate_accepts_current_heads_for_reviewed_features(
    revision: str,
) -> None:
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=revision),
    )

    await _require_panel_schema(session, "0047_admin_fee_rules")
    await _require_panel_schema(session, "0048_reviewed_withdrawals")


@pytest.mark.asyncio
async def test_panel_check_feed_never_returns_check_passwords() -> None:
    check = SimpleNamespace(
        id=1,
        code="CHECK1",
        amount=Decimal("5"),
        asset_symbol="USDT",
        status="active",
        created_at=None,
        activations_used=0,
        max_activations=1,
        allowed_username=None,
        required_chat_id=None,
        note="private note",
        expires_at=None,
        claimed_at=None,
        password="legacy-secret",
    )
    creator = SimpleNamespace(username="creator", telegram_id=101)
    network = SimpleNamespace(name="Testnet", key="testnet")
    result = SimpleNamespace(all=lambda: [(check, creator, None, network)])
    session = SimpleNamespace(execute=AsyncMock(side_effect=[result, []]))

    rows = await _checks(session, "legacy-secret", "%legacy-secret%", 20)

    assert rows
    assert "legacy-secret" not in repr(rows)
    assert all(field["k"] != "Пароль" for field in rows[0]["fields"])


def _init_data(bot_token: str, telegram_id: int) -> str:
    fields = {
        "auth_date": str(int(time())),
        "query_id": "panel-test",
        "user": json.dumps({"id": telegram_id}),
    }
    data_check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    return f"{urlencode(fields)}&hash={signature}"


def _loopback_request(
    *,
    method: str = "GET",
    host: str = "127.0.0.1:8000",
    origin: str | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
) -> Request:
    headers = [(b"host", host.encode())]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": "/panel/api/login-local",
            "raw_path": b"/panel/api/login-local",
            "query_string": b"",
            "headers": headers,
            "client": client,
            "server": ("127.0.0.1", 8000),
        }
    )


def test_panel_has_no_dynamic_innerhtml() -> None:
    source = (PANEL / "app.js").read_text(encoding="utf-8")
    index = (PANEL / "index.html").read_text(encoding="utf-8")
    assert ".innerHTML" not in source
    assert "insertAdjacentHTML" not in source
    assert "textContent" in source
    assert 'field.v' in source
    assert 'data-view="audit"' in index
    assert 'api("/panel/api/audit-logs", { signal })' in source
    assert "content.textContent = entry.details" in source


def test_panel_login_clears_token_input() -> None:
    source = (PANEL / "app.js").read_text(encoding="utf-8")
    index = (PANEL / "index.html").read_text(encoding="utf-8")
    assert '"/panel/api/login"' in source
    assert '"/panel/api/login-local"' in source
    assert "window.location.hostname" in source
    assert '["127.0.0.1", "localhost", "::1", "[::1]"]' in source
    assert '"/panel/app.js?v=8"' in index
    assert 'load().catch((err) => paintNotice("Ошибка загрузки панели", err.message));' in source
    assert '$("token").value = "";' in source
    assert "X-Telegram-Init-Data" in source
    assert "localStorage" not in source


def test_panel_load_race_logout_and_fee_validation_fixes_are_present() -> None:
    source = (PANEL / "app.js").read_text(encoding="utf-8")

    assert "let loadSequence = 0;" in source
    assert "activeLoadController?.abort();" in source
    assert "if (sequence !== loadSequence) return;" in source
    assert 'node.addEventListener("input", validate);' in source
    assert 'node.setCustomValidity("");' in source
    assert 'try {' in source
    assert 'await api("/panel/api/logout"' in source
    assert 'showApp(false);' in source


@pytest.mark.asyncio
async def test_panel_transaction_feed_includes_wallet_fees_and_operation_state() -> None:
    created_at = datetime(2026, 2, 1, tzinfo=UTC)
    tx = SimpleNamespace(
        id=22,
        transfer_quote_id="quote-22",
        direction="withdrawal",
        status="pending",
        amount=Decimal("3"),
        asset_symbol="ETH",
        network_fee_is_actual=True,
        service_fee_amount=Decimal("0.25"),
        service_fee_usd=Decimal("0.75"),
        fee_amount=Decimal("0.0004"),
        from_address="sender",
        to_address="receiver",
        tx_hash="0xabc",
        block_number=1,
        confirmations=2,
        error_message=None,
        idempotency_key="key-22",
        created_at=created_at,
        updated_at=created_at,
    )
    user = SimpleNamespace(username="alice", telegram_id=101)
    network = SimpleNamespace(
        name="Ethereum Sepolia",
        key="ethereum",
        native_symbol="ETH",
        explorer_url="https://example.test",
    )
    deposit = None
    wallet = SimpleNamespace(id=9, label="Primary")
    quote = SimpleNamespace(
        operation_type="withdrawal",
        amount=Decimal("3"),
        maximum_network_fee=Decimal("0.001"),
        platform_fee_amount=Decimal("0.25"),
    )
    operation = SimpleNamespace(
        operation_type="withdrawal",
        status="uncertain",
        review_status="approved",
    )
    fee_token = SimpleNamespace(symbol="USDT")
    network_fee_token = SimpleNamespace(symbol="ETH")
    execution = SimpleNamespace(
        chain_id=1,
        nonce=7,
        signed_transaction_hash="0x" + "a" * 64,
        broadcast_status="uncertain",
        broadcast_attempt_count=1,
        broadcast_attempted_at=created_at,
        replacement_tx_hash=None,
        recovery_status="broadcast_uncertain",
        recovery_error="Reconcile by sender and nonce",
    )
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(all=lambda: [
                (
                    tx,
                    user,
                    network,
                    deposit,
                    wallet,
                    quote,
                    operation,
                    fee_token,
                    network_fee_token,
                    execution,
                )
            ])
        )
    )

    rows = await _transactions(session, "", "", 10)

    assert len(rows) == 1
    row = rows[0]
    fields = {field["k"]: field["v"] for field in row["fields"]}
    assert row["status"] == "uncertain"
    assert fields["Кошелёк"] == "Primary #9"
    assert fields["Комиссия платформы"] == "0.25 USDT (≈ $0.75)"
    assert fields["Фактическая комиссия сети"] == "0.0004 ETH"
    assert fields["Статус проверки"] == "approved"
    assert fields["Максимальная комиссия сети"] == "0.001 ETH"
    assert fields["Ethereum sender nonce"] == "7"
    assert fields["Ethereum broadcast state"] == "uncertain"
    assert fields["Ethereum recovery state"] == "broadcast_uncertain"
    assert fields["Ethereum recovery details"] == "Reconcile by sender and nonce"

    operation.status = "reserved"
    execution.recovery_status = "signing"
    [signing_row] = await _transactions(session, "", "", 10)
    assert signing_row["status"] == "signing"

    execution.recovery_status = "pending"
    tx.status = "pending"
    [broadcast_row] = await _transactions(session, "", "", 10)
    assert broadcast_row["status"] == "broadcast"

    tx.status = "confirming"
    [confirming_row] = await _transactions(session, "", "", 10)
    assert confirming_row["status"] == "confirming"

    execution.recovery_status = "confirmed"
    tx.status = "confirmed"
    [confirmed_row] = await _transactions(session, "", "", 10)
    assert confirmed_row["status"] == "confirmed"


@pytest.mark.asyncio
async def test_panel_withdrawal_feed_includes_unbroadcast_reviewed_quote() -> None:
    operation = SimpleNamespace(
        id="operation-1",
        operation_type="withdrawal",
        status="reserved",
        review_status="pending_review",
        created_at=datetime(2026, 2, 2, tzinfo=UTC),
        updated_at=datetime(2026, 2, 2, tzinfo=UTC),
    )
    quote = SimpleNamespace(
        id="quote-1",
        amount=Decimal("12"),
        platform_fee_amount=Decimal("0.2"),
        platform_fee_usd=Decimal("0.2"),
        estimated_network_fee=Decimal("0.001"),
        estimated_network_fee_usd=Decimal("2"),
        maximum_network_fee=Decimal("0.002"),
        recipient_address="destination",
    )
    user = SimpleNamespace(username="alice", telegram_id=101)
    wallet = SimpleNamespace(id=9, label="Primary")
    network = SimpleNamespace(name="Ethereum Sepolia", key="ethereum")
    token = SimpleNamespace(symbol="ETH")
    fee_token = SimpleNamespace(symbol="USDT")
    network_fee_token = SimpleNamespace(symbol="ETH")
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(all=lambda: [
                (
                    operation,
                    quote,
                    user,
                    wallet,
                    network,
                    token,
                    fee_token,
                    network_fee_token,
                )
            ])
        )
    )

    rows = await _reviewed_withdrawal_items(session, "", "", 10)

    assert len(rows) == 1
    row = rows[0]
    fields = {field["k"]: field["v"] for field in row["fields"]}
    assert row["kind"] == "withdrawal"
    assert row["status"] == "pending_review"
    assert row["amount"] == "12"
    assert fields["Кошелёк"] == "Primary #9"
    assert fields["Зарезервированный principal"] == "12 ETH"
    assert fields["Комиссия платформы"] == "0.2 USDT (≈ $0.2)"
    assert fields["Оценка комиссии сети"] == "0.001 ETH (≈ $2)"
    assert fields["Максимальная комиссия сети"] == "0.002 ETH"
    assert fields["Получатель"] == "destination"


def test_panel_routes_load_require_auth_and_logout() -> None:
    secret = "operator-panel-token-for-tests"
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="123",
        OPERATOR_PANEL_TOKEN=secret,
        DEPLOYMENT_ENV="development",
    )
    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=lambda statement: (
                "0056_testnet_deposit_ledger"
                if str(statement) == "SELECT version_num FROM alembic_version"
                else 1
            )
        ),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [],
                scalars=lambda: SimpleNamespace(all=lambda: []),
            )
        ),
    )

    async def override_session():
        yield session

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[settings_dep] = lambda: settings
    app.dependency_overrides[get_session] = override_session

    with TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
    ) as client:
        page = client.get("/panel/")
        assert page.status_code == 200
        assert "NoriX" in page.text
        assert client.get("/panel/api/status").status_code == 401
        assert client.get("/panel/api/audit-logs").status_code == 401
        assert client.get("/panel/api/treasury").status_code == 401
        login = client.post(
            "/panel/api/login",
            json={"token": secret},
            headers={
                "X-Telegram-Init-Data": _init_data(bot_token, 123),
            },
        )
        assert login.status_code == 200
        assert secret not in client.cookies.get("norix_admin", "")
        assert client.get("/panel/api/status").json()["database"] == "connected"
        assert client.get("/panel/api/fees").json()["editable"] is True
        assert client.get("/panel/api/audit-logs").json()["events"] == []
        treasury = client.get("/panel/api/treasury")
        assert treasury.status_code == 200
        assert treasury.json()["read_only"] is True
        assert treasury.json()["accounts"] == []
        assert "encrypted_signed_transaction" not in treasury.text
        assert client.get("/panel/api/feed?kind=tx").status_code == 200
        assert client.get("/panel/api/feed?kind=receipt").status_code == 200
        assert client.get("/panel/api/feed?q=0xdead&kind=all").status_code == 200
        assert client.post("/panel/api/logout").status_code == 200
        assert client.get("/panel/api/status").status_code == 401


@pytest.mark.asyncio
async def test_panel_audit_log_feed_returns_read_only_audit_fields() -> None:
    created_at = datetime(2025, 1, 1, tzinfo=UTC)
    audit_log = SimpleNamespace(
        id=7,
        created_at=created_at,
        user_id=12,
        action="wallet_created",
        details="<script>not executable in textContent</script>",
        ip_or_source="telegram",
    )
    session = SimpleNamespace(scalars=AsyncMock(return_value=[audit_log]))

    result = await panel_audit_logs(
        limit=10,
        session=session,
        admin_telegram_id=123,
    )

    assert result == {
        "events": [
            {
                "id": 7,
                "created_at": created_at.isoformat(),
                "user_id": 12,
                "action": "wallet_created",
                "details": "<script>not executable in textContent</script>",
                "source": "telegram",
            }
        ]
    }
    session.scalars.assert_awaited_once()


@pytest.mark.asyncio
async def test_panel_treasury_projects_verified_balances_and_safe_audit(
            monkeypatch: pytest.MonkeyPatch,
) -> None:
            created_at = datetime(2026, 3, 1, tzinfo=UTC)
            account_id = "account-1"
            intent_id = "intent-1"
            execution_id = "execution-1"
            clearing_id = "clearing-1"
            account = SimpleNamespace(
                id=account_id,
                status="active",
                address="T-safe-address",
                created_at=created_at,
            )
            position = SimpleNamespace(
                verified_balance_base_units=1_000_000,
                observed_block_number=123,
                evidence_hash="balance-evidence",
                requires_refresh=False,
                verified_at=created_at,
            )
            intent = SimpleNamespace(
                id=intent_id,
                amount_base_units=250_000,
                estimated_network_fee=Decimal("0.001"),
                destination_address="T-destination",
                status="awaiting_approval",
                expires_at=created_at,
                created_at=created_at,
            )
            approval = SimpleNamespace(
                intent_id=intent_id,
                actor_identity="admin-1",
                status="approved",
                approved_at=created_at,
                approval_expires_at=created_at,
                revoked_at=None,
            )
            intent_event = SimpleNamespace(
                intent_id=intent_id,
                event_type="created",
                actor_identity="admin-1",
                created_at=created_at,
            )
            execution = SimpleNamespace(
                id=execution_id,
                treasury_intent_id=intent_id,
                status="uncertain",
                transaction_id="chain-tx",
                broadcast_status="submitted",
                broadcast_attempt_count=1,
                chain_confirmed_at=None,
                bingx_status_code="pending",
                bingx_last_checked_at=created_at,
                created_at=created_at,
                updated_at=created_at,
                encrypted_signed_transaction="must-not-leak",
            )
            payout_event = SimpleNamespace(
                execution_id=execution_id,
                from_state="signed",
                to_state="uncertain",
                event_type="timeout",
                actor_identity="worker",
                evidence_hash="payout-evidence",
                created_at=created_at,
            )
            settlement = SimpleNamespace(
                id="settlement-1",
                treasury_account_id=account_id,
                expected_amount=Decimal("2"),
                expected_usd_amount=Decimal("2"),
                status="queued",
                external_tx_hash=None,
                reconciled_amount=None,
                reconciled_at=None,
                evidence_network_id=None,
                evidence_asset_token_id=None,
                evidence_amount=None,
                created_at=created_at,
            )
            settlement_item = SimpleNamespace(
                settlement_id=settlement.id,
                fee_assessment_id=3,
                amount=Decimal("2"),
                created_at=created_at,
            )
            clearing = SimpleNamespace(
                id=clearing_id,
                source_fee_assessment_id=3,
                source_accrual_journal_id=4,
                destination_payout_id=5,
                destination_intent_id=intent_id,
                destination_execution_id=execution_id,
                source_network_id=1,
                source_asset_token_id=2,
                source_amount_base_units=300_000,
                destination_network_id=3,
                destination_asset_token_id=4,
                destination_amount_base_units=250_000,
                reconciliation_status="PAYOUT_PENDING",
                retry_count=1,
                last_error_code=None,
                last_evidence_hash="clearing-evidence",
                reconciled_at=None,
                created_at=created_at,
                updated_at=created_at,
            )
            clearing_event = SimpleNamespace(
                clearing_id=clearing_id,
                from_status="BACKED",
                to_status="PAYOUT_PENDING",
                event_type="execution_submitted",
                actor_identity="worker",
                evidence_hash="clearing-evidence",
                created_at=created_at,
            )

            class Result:
                def __init__(self, rows):
                    self.rows = rows

                def all(self):
                    return self.rows

                def scalars(self):
                    return SimpleNamespace(all=lambda: self.rows)

            session = SimpleNamespace(
                execute=AsyncMock(
                    side_effect=[
                        Result([(account, "tron", "USDT", 6, position)]),
                        Result([(account_id, 100_000)]),
                        Result([(intent, "tron", "USDT", 6)]),
                        Result([approval]),
                        Result([intent_event]),
                        Result([execution]),
                        Result([payout_event]),
                        Result([(settlement, "tron", "USDT")]),
                        Result([settlement_item]),
                        Result([clearing]),
                        Result([clearing_event]),
                    ]
                )
            )
            monkeypatch.setattr(panel_module, "_require_panel_schema", AsyncMock())
            available = AsyncMock(return_value=900_000)
            monkeypatch.setattr(
                panel_module.TreasuryLiquidityService,
                "available_base_units",
                available,
            )

            result = await panel_module.panel_treasury(session=session, _=101)

            assert result["read_only"] is True
            assert result["accounts"][0]["verified_balance"] == "1"
            assert result["accounts"][0]["reserved_amount"] == "0.1"
            assert result["accounts"][0]["available_amount"] == "0.9"
            assert result["intents"][0]["status"] == "awaiting_approval"
            assert result["intents"][0]["approvals"][0]["actor"] == "admin-1"
            assert result["intents"][0]["estimated_network_fee"] is None
            assert "fee-asset identity" in result["intents"][0]["estimated_network_fee_reason"]
            assert result["executions"][0]["status"] == "uncertain"
            assert result["settlements"][0]["status"] == "queued"
            assert result["clearings"][0]["status"] == "PAYOUT_PENDING"
            assert result["audit"]["clearing_events"][0]["to_status"] == "PAYOUT_PENDING"
            assert "must-not-leak" not in repr(result)


@pytest.mark.asyncio
async def test_panel_treasury_hides_unverified_balance_when_liquidity_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_id = "account-stale"
    account = SimpleNamespace(id=account_id, status="active", address="T-safe-address")
    position = SimpleNamespace(
        verified_balance_base_units=1_000_000,
        observed_block_number=123,
        evidence_hash="balance-evidence",
        requires_refresh=True,
        verified_at=datetime(2020, 1, 1, tzinfo=UTC),
    )

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return self.rows

        def scalars(self):
            return SimpleNamespace(all=lambda: self.rows)

    session = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Result([(account, "tron_mainnet", "USDT", 6, position)]),
                Result([(account_id, 100_000)]),
                *[Result([]) for _ in range(9)],
            ]
        )
    )
    monkeypatch.setattr(panel_module, "_require_panel_schema", AsyncMock())
    monkeypatch.setattr(
        panel_module.TreasuryLiquidityService,
        "available_base_units",
        AsyncMock(side_effect=panel_module.TreasuryLiquidityError("stale")),
    )

    result = await panel_module.panel_treasury(session=session, _=101)

    account_result = result["accounts"][0]
    assert account_result["verified_balance"] is None
    assert account_result["reserved_amount"] == "0.1"
    assert account_result["available_amount"] is None
    assert account_result["availability"] == "unavailable"
    assert "stale or inconsistent" in account_result["unavailable_reason"]


def test_admin_sections_report_required_migrations_before_querying_old_schema() -> None:
    secret = "local-panel-token-for-tests-" + ("x" * 40)
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
        OPERATOR_PANEL_TOKEN=secret,
        DEPLOYMENT_ENV="development",
        NETWORK_MODE="testnet",
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value="0045_telegram_user_access"),
        scalars=AsyncMock(),
        execute=AsyncMock(),
    )

    async def override_session():
        yield session

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[settings_dep] = lambda: settings
    app.dependency_overrides[get_session] = override_session
    fee_payload = {
        "network_id": 1,
        "asset_token_id": 1,
        "transaction_type": "withdrawal",
        "percentage_rate": "1",
        "fixed_service_fee_usd": "1",
        "minimum_service_fee_usd": "0",
        "maximum_service_fee_usd": "25",
        "enabled": True,
    }

    with TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
    ) as client:
        login = client.post(
            "/panel/api/login-local",
            json={"token": secret},
            headers={"Origin": "http://127.0.0.1"},
        )
        assert login.status_code == 200
        requests = [
            client.get("/panel/api/fees"),
            client.get("/panel/api/feed?kind=tx"),
            client.post(
                "/panel/api/fees",
                json=fee_payload,
                headers={"Origin": "http://127.0.0.1"},
            ),
            client.put(
                "/panel/api/fees/1",
                json={
                    "percentage_rate": "1",
                    "fixed_service_fee_usd": "1",
                    "minimum_service_fee_usd": "0",
                    "maximum_service_fee_usd": "25",
                    "enabled": True,
                },
                headers={"Origin": "http://127.0.0.1"},
            ),
            client.request(
                "DELETE",
                "/panel/api/fees/1",
                json={"reason": "test"},
                headers={"Origin": "http://127.0.0.1"},
            ),
        ]

    assert [response.status_code for response in requests] == [503] * 5
    assert all(
        "0047_admin_fee_rules" in requests[index].json()["detail"]
        for index in (0, 2, 3, 4)
    )
    assert "0056_testnet_deposit_ledger" in requests[1].json()["detail"]
    assert session.scalar.await_count == 5
    session.scalars.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_panel_login_issues_signed_session_without_storing_api_key() -> None:
    secret = "operator-panel-token-for-tests"
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="123",
        OPERATOR_PANEL_TOKEN=secret,
        DEPLOYMENT_ENV="development",
    )

    response = await panel_login(
        LoginBody(token=secret),
        _init_data(bot_token, 123),
        settings,
    )
    cookie = response.headers["set-cookie"]
    session_value = cookie.split("norix_admin=", 1)[1].split(";", 1)[0]

    assert secret not in cookie
    assert "httponly" in cookie.lower()
    assert "samesite=strict" in cookie.lower()
    assert _panel_session_admin_id(session_value, secret) == 123
    assert await _panel_session(
        _loopback_request(),
        session_value,
        settings,
    ) == 123


@pytest.mark.asyncio
async def test_panel_session_rejects_tampered_expired_and_missing_tokens() -> None:
    secret = "operator-panel-token-for-tests"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
        OPERATOR_PANEL_TOKEN=secret,
    )
    valid = _panel_session_value(secret, 123, now=1000)

    assert _panel_session_admin_id(None, secret) is None
    assert _panel_session_admin_id("9999999999.123.nonce.invalid", secret) is None
    assert _panel_session_admin_id(valid, secret, now=1000 + 60 * 60 * 9) is None
    assert _panel_session_admin_id(valid + "tamper", secret, now=1001) is None
    with pytest.raises(HTTPException) as exc_info:
        await _panel_session(_loopback_request(), None, settings)
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_local_panel_login_uses_loopback_and_configured_admin() -> None:
    secret = "local-panel-token-for-tests-" + ("x" * 40)
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
        OPERATOR_PANEL_TOKEN=secret,
        DEPLOYMENT_ENV="development",
        NETWORK_MODE="testnet",
    )
    _LOCAL_LOGIN_FAILURES.clear()

    with pytest.raises(HTTPException) as exc_info:
        await panel_login_local(
            LoginBody(token=secret),
            _loopback_request(
                method="POST",
                origin="http://é.example",
            ),
            settings,
        )
    assert exc_info.value.status_code == 403

    with pytest.raises(HTTPException) as exc_info:
        await panel_login_local(
            LoginBody(token="ключ"),
            _loopback_request(
                method="POST",
                origin="http://127.0.0.1:8000",
            ),
            settings,
        )
    assert exc_info.value.status_code == 401

    with pytest.raises(HTTPException) as exc_info:
        await panel_login_local(
            LoginBody(token=secret),
            _loopback_request(
                method="POST",
                origin="http://127.0.0.1:8000",
                client=("192.0.2.1", 50000),
            ),
            settings,
        )
    assert exc_info.value.status_code == 403

    response = await panel_login_local(
        LoginBody.model_validate({"token": secret, "telegram_id": 456}),
        _loopback_request(
            method="POST",
            origin="http://127.0.0.1:8000",
        ),
        settings,
    )
    cookie = response.headers["set-cookie"]
    session_value = cookie.split("norix_admin=", 1)[1].split(";", 1)[0]
    assert response.status_code == 200
    assert "httponly" in cookie.lower()
    assert "samesite=strict" in cookie.lower()
    assert secret not in cookie
    assert _panel_session_admin_id(session_value, secret) == 123


@pytest.mark.parametrize(
    ("host", "client_host", "expected_status"),
    [
        ("127.0.0.1", "127.0.0.1", 200),
        ("localhost", "127.0.0.1", 200),
        ("127.0.0.1", "192.0.2.1", 403),
    ],
)
def test_local_panel_login_http_flow_checks_loopback_and_creates_session(
    host: str,
    client_host: str,
    expected_status: int,
) -> None:
    secret = "local-panel-token-for-tests-" + ("x" * 40)
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
        OPERATOR_PANEL_TOKEN=secret,
        DEPLOYMENT_ENV="development",
        NETWORK_MODE="testnet",
    )
    _LOCAL_LOGIN_FAILURES.clear()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[settings_dep] = lambda: settings

    with TestClient(
        app,
        base_url=f"http://{host}",
        client=(client_host, 50000),
    ) as client:
        login = client.post(
            "/panel/api/login-local",
            json={"token": secret, "telegram_id": 456},
            headers={"Origin": f"http://{host}"},
        )
        assert login.status_code == expected_status
        if expected_status == 200:
            assert client.get("/panel/api/me").json() == {
                "ok": True,
                "admin_telegram_id": 123,
            }


@pytest.mark.asyncio
async def test_local_panel_login_rate_limits_invalid_keys() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
        OPERATOR_PANEL_TOKEN="local-panel-token-for-tests-" + ("x" * 40),
        DEPLOYMENT_ENV="development",
        NETWORK_MODE="testnet",
    )
    _LOCAL_LOGIN_FAILURES.clear()
    request = _loopback_request(
        method="POST",
        origin="http://127.0.0.1:8000",
    )

    for _ in range(LOCAL_LOGIN_MAX_FAILURES):
        with pytest.raises(HTTPException) as exc_info:
            await panel_login_local(LoginBody(token="wrong"), request, settings)
        assert exc_info.value.status_code == 401

    with pytest.raises(HTTPException) as exc_info:
        await panel_login_local(LoginBody(token="wrong"), request, settings)
    assert exc_info.value.status_code == 429


@pytest.mark.asyncio
async def test_local_panel_login_requires_exactly_one_admin() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123,456",
        OPERATOR_PANEL_TOKEN="local-panel-token-for-tests-" + ("x" * 40),
        DEPLOYMENT_ENV="development",
        NETWORK_MODE="testnet",
    )
    with pytest.raises(HTTPException) as exc_info:
        await panel_login_local(
            LoginBody(token=settings.operator_panel_token),
            _loopback_request(
                method="POST",
                origin="http://127.0.0.1:8000",
            ),
            settings,
        )
    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_panel_login_rejects_non_admin_telegram_identity() -> None:
    bot_token = "123456789:test"
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN=bot_token,
        ADMIN_IDS="123",
        OPERATOR_PANEL_TOKEN="operator-panel-token-for-tests",
    )

    with pytest.raises(HTTPException) as exc_info:
        await panel_login(
            LoginBody(token="operator-panel-token-for-tests"),
            _init_data(bot_token, 456),
            settings,
        )
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_command_opens_panel_as_telegram_web_app() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
        TELEGRAM_WEBAPP_URL="https://nori.example/miniapp",
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        answer=AsyncMock(),
    )

    await open_admin(message, settings)

    assert _panel_url(settings) == "https://nori.example/panel/"
    keyboard = message.answer.await_args.kwargs["reply_markup"]
    buttons = [button for row in keyboard.inline_keyboard for button in row]
    button = next(item for item in buttons if item.web_app is not None)
    assert button.web_app.url == "https://nori.example/panel/"
    assert button.url is None


@pytest.mark.asyncio
async def test_receipt_details_separate_service_and_network_fees() -> None:
    now = datetime.now(timezone.utc)
    quote = SimpleNamespace(
        id="quote-1",
        operation_type="withdrawal",
        amount=Decimal("0.5"),
        platform_fee_amount=Decimal("20"),
        platform_fee_usd=Decimal("20"),
        estimated_network_fee=Decimal("0.001"),
        estimated_network_fee_usd=Decimal("3"),
        maximum_network_fee=Decimal("0.003"),
        amount_usd=Decimal("1000"),
        recipient_address="0xrecipient",
        created_at=now,
        confirmed_at=now,
    )
    user = SimpleNamespace(username="alice", telegram_id=123)
    wallet = SimpleNamespace(label="Main", id=7)
    network = SimpleNamespace(name="Ethereum", key="ethereum")
    asset = SimpleNamespace(symbol="ETH")
    fee_asset = SimpleNamespace(symbol="USDT")
    network_fee_asset = SimpleNamespace(symbol="ETH")
    transaction = SimpleNamespace(
        id=1,
        tx_hash="0xhash",
        status=SimpleNamespace(value="confirming"),
        fee_amount=Decimal("0.0012"),
        from_address="0xsender",
        confirmations=2,
        error_message=None,
        created_at=now,
        updated_at=now,
    )
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(all=lambda: [
                (
                    quote,
                    user,
                    wallet,
                    network,
                    asset,
                    fee_asset,
                    network_fee_asset,
                    transaction,
                    None,
                    None,
                    None,
                )
            ])
        )
    )

    [receipt] = await _receipts(session, "", "", 10)
    fields = {field["k"]: field["v"] for field in receipt["fields"]}

    assert receipt["status"] == "confirming"
    assert fields["NORI service fee"] == "20 USDT (≈ $20)"
    assert fields["Estimated network fee"] == "0.001 ETH (≈ $3)"
    assert fields["Transaction fee field (not verified final)"] == "0.0012 ETH"
    assert fields["Transaction hash"] == "0xhash"
    assert fields["Source wallet"] == "0xsender"
    assert fields["Reserved maximum network fee"] == "0.003 ETH"
    assert fields["Confirmation count"] == "2"
    assert fields["Destination"] == "0xrecipient"


@pytest.mark.asyncio
async def test_transaction_feed_includes_deposit_ledger_state_and_failure() -> None:
    now = datetime.now(timezone.utc)
    transaction = SimpleNamespace(
        id=4,
        direction=SimpleNamespace(value="deposit"),
        status=SimpleNamespace(value="confirmed"),
        amount=Decimal("1.25"),
        asset_symbol="TRX",
        from_address="Tsender",
        to_address="Trecipient",
        tx_hash="a" * 64,
        block_number=123,
        confirmations=21,
        fee_amount=None,
        network_fee_is_actual=False,
        service_fee_amount=Decimal("0"),
        service_fee_usd=Decimal("0"),
        transfer_quote_id=None,
        error_message=None,
        idempotency_key=None,
        created_at=now,
        updated_at=now,
    )
    deposit = SimpleNamespace(
        ledger_state="review_required",
        credit_error_code="ledger_invariant_conflict",
        contract_address=None,
        credited_at=None,
        reversed_at=None,
        notified=False,
    )
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [
                    (
                        transaction,
                        SimpleNamespace(username="alice", telegram_id=123),
                        SimpleNamespace(
                            name="Shasta",
                            key="tron_shasta",
                            explorer_url="",
                            native_symbol="TRX",
                        ),
                        deposit,
                        SimpleNamespace(label="Primary", id=9),
                        None,
                        None,
                        None,
                        None,
                        None,
                    )
                ]
            )
        )
    )

    [item] = await _transactions(session, "", "", 10, direction=None)
    fields = {field["k"]: field["v"] for field in item["fields"]}

    assert item["status"] == "review_required"
    assert fields["Ledger"] == "review_required"
    assert fields["Ошибка зачисления"] == "ledger_invariant_conflict"
    assert fields["Контракт актива"] == "native / —"
    assert fields["Уведомлено"] == "False"


@pytest.mark.asyncio
async def test_panel_asset_rejects_path_traversal() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await panel_asset("..\\admin_panel_secret.txt")
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_fee_and_system_sections_report_financial_execution_gate() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=1))

    status = await panel_status(session, settings, 123)
    session = SimpleNamespace(
        scalar=AsyncMock(return_value="0050_zero_fee_reviewed"),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    )
    fees = await panel_fee_status(session, settings, 123)

    assert status["database"] == "connected"
    assert status["mainnet_broadcast"] == "disabled"
    assert status["tron_shasta_usdt"] == (
        "configured"
        if settings.tron_shasta_usdt_contract
        else "unavailable - contract not configured"
    )
    assert "pending_transactions" in status
    assert "failed_transactions" in status
    assert "backfill_addresses" in status
    assert status["adapter_status"]["tron_mainnet"] == "disabled"
    assert fees["editable"] is True
    assert fees["limits"] == {
        "maximum_percentage_rate": "2",
        "maximum_service_fee_usd": "25",
    }


@pytest.mark.asyncio
async def test_fee_mutation_uses_authenticated_admin_identity_not_request_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    async def create_rule(self, **kwargs):
        observed.update(kwargs)
        return SimpleNamespace(id=12, version=1)

    monkeypatch.setattr(
        "app.api.routes.panel.FeePolicyService.create_rule",
        create_rule,
    )
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
    )
    body = FeeRuleCreateBody(
        network_id=3,
        asset_token_id=7,
        transaction_type="withdrawal",
        percentage_rate=Decimal("1.5"),
        fixed_service_fee_usd=Decimal("0.5"),
        minimum_service_fee_usd=Decimal("1"),
        maximum_service_fee_usd=Decimal("25"),
        enabled=True,
        reason="test change",
    )

    session = SimpleNamespace(scalar=AsyncMock(return_value="0050_zero_fee_reviewed"))
    response = await create_panel_fee_rule(body, session, settings, 123)

    assert response == {"ok": True, "id": 12, "version": 1}
    assert observed["admin_telegram_id"] == 123
    assert "admin_telegram_id" not in body.model_dump()


@pytest.mark.asyncio
async def test_fee_mutation_maps_invalid_rule_to_422() -> None:
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="123",
    )
    body = FeeRuleCreateBody(
        network_id=3,
        asset_token_id=7,
        transaction_type="withdrawal",
        percentage_rate=Decimal("3"),
        fixed_service_fee_usd=Decimal("0"),
        minimum_service_fee_usd=Decimal("0"),
        maximum_service_fee_usd=Decimal("25"),
        enabled=True,
    )

    with pytest.raises(HTTPException) as exc_info:
        await create_panel_fee_rule(
            body,
            SimpleNamespace(
                scalar=AsyncMock(return_value="0050_zero_fee_reviewed")
            ),
            settings,
            123,
        )

    assert exc_info.value.status_code == 422


def test_panel_csp_is_restrictive() -> None:
    source = (ROOT / "app" / "api" / "main.py").read_text(encoding="utf-8")
    assert 'script-src \'self\'' in source
    assert "frame-ancestors 'none'" in source
    assert "base-uri 'none'" in source


@pytest.mark.asyncio
async def test_panel_feed_shows_wallet_label_access_address_and_ledger_balance() -> None:
    user = SimpleNamespace(
        id=1,
        telegram_id=12345,
        username="alice",
        status=SimpleNamespace(value="active"),
        last_activity=datetime.now(timezone.utc),
    )
    access = SimpleNamespace(telegram_id=12345, status="approved")
    wallet = SimpleNamespace(
        id=7,
        user_id=1,
        label="Personal",
        status="active",
        wallet_type="custodial",
        is_selected=True,
        encrypted_tron_key="must-not-be-returned",
        addresses=[
            SimpleNamespace(
                network=SimpleNamespace(key="tron_mainnet"),
                address="TExampleAddress",
            )
        ],
    )
    session = MagicMock()
    session.scalars = AsyncMock(
        side_effect=[
            [user],
            [access],
            [7],
            [wallet],
        ]
    )
    session.execute = AsyncMock(
        return_value=[(7, "tron_mainnet", "USDT", "20")]
    )
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="",
    )

    result = await panel_feed(
        q="",
        kind="people",
        limit=80,
        offset=0,
        session=session,
        settings=settings,
        _=None,
    )

    person = result["people"][0]
    assert person["access_status"] == "approved"
    assert person["wallets"][0]["name"] == "Personal"
    assert person["wallets"][0]["addresses"] == [
        {"network": "tron_mainnet", "address": "TExampleAddress"}
    ]
    assert person["wallets"][0]["balances"] == [
        {"network": "tron_mainnet", "symbol": "USDT", "amount": "20"}
    ]
    assert "must-not-be-returned" not in repr(result)


@pytest.mark.asyncio
async def test_panel_feed_lists_pending_access_requests_without_user_records() -> None:
    pending = SimpleNamespace(
        telegram_id=67890,
        username="new_user",
        status="pending",
        requested_at=datetime.now(timezone.utc),
    )
    session = MagicMock()
    session.scalars = AsyncMock(side_effect=[[], [pending], []])
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="",
    )

    result = await panel_feed(
        q="",
        kind="people",
        limit=80,
        offset=0,
        session=session,
        settings=settings,
        _=None,
    )

    assert result["people"] == [
        {
            "id": None,
            "telegram_id": 67890,
            "username": "new_user",
            "status": "not_registered",
            "access_status": "pending",
            "label": "@new_user",
            "last_activity": pending.requested_at.isoformat(),
            "wallets": [],
        }
    ]


@pytest.mark.asyncio
async def test_panel_feed_paginates_people_with_stable_offsets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    users = [
        SimpleNamespace(
            id=user_id,
            telegram_id=1000 + user_id,
            username=f"user{user_id}",
            status=SimpleNamespace(value="active"),
            last_activity=datetime(2026, 1, user_id, tzinfo=UTC),
        )
        for user_id in (1, 2, 3)
    ]

    class Ledger:
        def __init__(self, _session) -> None:
            pass

        async def wallet_account_balances_for_wallets(self, _wallet_ids):
            return {}

    monkeypatch.setattr(panel_module, "FinancialLedgerService", Ledger)
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[users, [], [], []]),
        execute=AsyncMock(return_value=[]),
    )
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="",
    )

    result = await panel_feed(
        q="",
        kind="people",
        limit=1,
        offset=1,
        session=session,
        settings=settings,
        _=None,
    )

    assert [person["telegram_id"] for person in result["people"]] == [1002]
    assert result["people_pagination"] == {
        "offset": 1,
        "limit": 1,
        "has_more": True,
    }


@pytest.mark.asyncio
async def test_panel_feed_rejects_unknown_filter_without_querying() -> None:
    session = SimpleNamespace(scalar=AsyncMock())
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123456789:test",
        ADMIN_IDS="",
    )

    with pytest.raises(HTTPException) as exc_info:
        await panel_feed(
            q="",
            kind="invented",
            limit=80,
            offset=0,
            session=session,
            settings=settings,
            _=None,
        )

    assert exc_info.value.status_code == 422
    session.scalar.assert_not_awaited()

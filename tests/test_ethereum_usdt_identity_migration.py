from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "0073_ethereum_mainnet_usdt_identity.py"
)
_MIGRATION_SPEC = importlib.util.spec_from_file_location(
    "migration_0073_ethereum_mainnet_usdt_identity", _MIGRATION_PATH
)
assert _MIGRATION_SPEC is not None and _MIGRATION_SPEC.loader is not None
_MIGRATION = importlib.util.module_from_spec(_MIGRATION_SPEC)
_MIGRATION_SPEC.loader.exec_module(_MIGRATION)
_CONTRACT = "0xdac17f958d2ee523a2206206994597c13d831ec7"


class _Result:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def mappings(self) -> _Result:
        return self

    def one_or_none(self) -> dict[str, object] | None:
        return self._row


class _Bind:
    def __init__(self, row: dict[str, object] | None) -> None:
        self.row = row
        self.updates: list[dict[str, object] | None] = []

    def execute(
        self,
        statement: object,
        parameters: dict[str, object] | None = None,
    ) -> _Result:
        if str(statement).lstrip().upper().startswith("UPDATE"):
            self.updates.append(parameters)
        return _Result(self.row)


def _row(
    *,
    network_active: bool = False,
    token_active: bool = False,
    contract_address: str | None = None,
) -> dict[str, object]:
    return {
        "network_active": network_active,
        "network_family": "evm",
        "chain_id": 1,
        "is_testnet": False,
        "token_active": token_active,
        "kind": "erc20",
        "contract_address": contract_address,
        "decimals": 6,
    }


def test_upgrade_seeds_identity_and_is_idempotent_after_route_activation() -> None:
    bind = _Bind(_row())

    with patch.object(_MIGRATION.op, "get_bind", return_value=bind):
        _MIGRATION.upgrade()

    assert bind.updates == [{"contract_address": _CONTRACT}]

    bind.row = _row(contract_address=_CONTRACT)
    with patch.object(_MIGRATION.op, "get_bind", return_value=bind):
        _MIGRATION.upgrade()

    assert bind.updates == [{"contract_address": _CONTRACT}]

    bind.row = _row(
        network_active=True,
        token_active=True,
        contract_address=_CONTRACT,
    )
    with patch.object(_MIGRATION.op, "get_bind", return_value=bind):
        _MIGRATION.upgrade()

    assert bind.updates == [{"contract_address": _CONTRACT}]


@pytest.mark.parametrize(
    "row",
    [
        _row(network_active=True),
        _row(token_active=True),
        _row(contract_address="0xunexpected"),
    ],
)
def test_upgrade_refuses_to_change_active_or_unexpected_identity(
    row: dict[str, object],
) -> None:
    bind = _Bind(row)

    with (
        patch.object(_MIGRATION.op, "get_bind", return_value=bind),
        pytest.raises(RuntimeError),
    ):
        _MIGRATION.upgrade()

    assert bind.updates == []


def test_downgrade_is_idempotent_when_identity_is_already_absent() -> None:
    bind = _Bind(_row())

    with patch.object(_MIGRATION.op, "get_bind", return_value=bind):
        _MIGRATION.downgrade()

    assert bind.updates == []


def test_downgrade_removes_only_the_verified_identity_from_an_inactive_route() -> None:
    bind = _Bind(_row(contract_address=_CONTRACT))

    with patch.object(_MIGRATION.op, "get_bind", return_value=bind):
        _MIGRATION.downgrade()

    assert bind.updates == [None]


@pytest.mark.parametrize(
    "row",
    [
        _row(network_active=True, contract_address=_CONTRACT),
        _row(token_active=True, contract_address=_CONTRACT),
        _row(contract_address="0xunexpected"),
    ],
)
def test_downgrade_refuses_to_remove_active_or_unexpected_identity(
    row: dict[str, object],
) -> None:
    bind = _Bind(row)

    with (
        patch.object(_MIGRATION.op, "get_bind", return_value=bind),
        pytest.raises(RuntimeError),
    ):
        _MIGRATION.downgrade()

    assert bind.updates == []

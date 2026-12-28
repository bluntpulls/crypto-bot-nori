from __future__ import annotations

import os

import pytest


def require_live_testnet() -> None:
    if os.environ.get("NORI_LIVE_TESTNET", "").strip() != "1":
        pytest.skip("Set NORI_LIVE_TESTNET=1 to run live testnet integration tests")


def live_rpc(env_name: str, default: str) -> str:
    return os.environ.get(env_name, default).strip() or default

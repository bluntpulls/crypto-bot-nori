from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.blockchain.adapters.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalAdapter,
)
from app.core.config import Settings


class RecoveryRpc:
    def __init__(self, *, latest_nonce: int, pending_nonce: int) -> None:
        self.eth = SimpleNamespace(
            get_transaction_count=lambda _sender, block: (
                latest_nonce if block == "latest" else pending_nonce
            )
        )


class SingleProviderAdapter(EthereumMainnetWithdrawalAdapter):
    def __init__(self, *, latest_nonce: int, pending_nonce: int) -> None:
        self.settings = Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            ETHEREUM_MAINNET_RPC_URL="https://rpc.example",
        )
        self._rpc_endpoints = self.settings.mainnet_rpc_urls_for("ethereum")
        self._w3 = RecoveryRpc(
            latest_nonce=latest_nonce,
            pending_nonce=pending_nonce,
        )
        self._secondary_w3 = None

    async def verify_network_identity(self) -> None:
        return None

    async def _get_transaction(self, _provider: object, _tx_hash: str):
        return None

    async def get_latest_block(self) -> int:
        return 100

    async def _run(self, func, *args, **kwargs):
        return func(*args, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("latest_nonce", "pending_nonce", "expected_absent"),
    [(7, 7, True), (7, 8, False)],
)
async def test_single_provider_reports_mempool_absence_only_when_nonce_is_unused(
    latest_nonce: int,
    pending_nonce: int,
    expected_absent: bool,
) -> None:
    adapter = SingleProviderAdapter(
        latest_nonce=latest_nonce,
        pending_nonce=pending_nonce,
    )
    observation = await adapter.observe_withdrawal(
        sender="0x" + "1" * 40,
        nonce=7,
        signed_transaction_hash="0x" + "a" * 64,
        broadcast_start_block=100,
    )
    assert observation.absent_from_all_configured_mempools is expected_absent

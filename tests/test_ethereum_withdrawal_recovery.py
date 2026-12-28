from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.blockchain.adapters.ethereum_mainnet_withdrawal import (
    EthereumMainnetWithdrawalAdapter,
)
from app.core.config import Settings


class RecoveryRpc:
    def __init__(
        self,
        *,
        latest_nonce: int,
        pending_nonce: int,
        chain_id: int,
    ) -> None:
        self.eth = SimpleNamespace(
            chain_id=chain_id,
            get_transaction_count=lambda _sender, block: (
                latest_nonce if block == "latest" else pending_nonce
            )
        )


class SingleProviderAdapter(EthereumMainnetWithdrawalAdapter):
    def __init__(
        self,
        *,
        latest_nonce: int,
        pending_nonce: int,
        expected_chain_id: int = 1,
        rpc_chain_id: int = 1,
        network_key: str = "ethereum",
    ) -> None:
        rpc_setting = {
            "ethereum": {"ETHEREUM_MAINNET_RPC_URL": "https://rpc.example"},
            "bsc": {"BSC_MAINNET_RPC_URL": "https://rpc.example"},
            "polygon": {"POLYGON_MAINNET_RPC_URL": "https://rpc.example"},
        }[network_key]
        self.settings = Settings(
            _env_file=None,
            TELEGRAM_BOT_TOKEN="123456789:test",
            **rpc_setting,
        )
        self.rpc_network_key = network_key
        self._rpc_endpoints = self.settings.mainnet_rpc_urls_for(network_key)
        self.chain_id = expected_chain_id
        self._w3 = RecoveryRpc(
            latest_nonce=latest_nonce,
            pending_nonce=pending_nonce,
            chain_id=rpc_chain_id,
        )
        self._secondary_w3 = None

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


@pytest.mark.asyncio
async def test_mainnet_fee_estimation_rejects_wrong_chain_before_fee_rpc() -> None:
    adapter = SingleProviderAdapter(
        latest_nonce=7,
        pending_nonce=7,
        expected_chain_id=56,
        rpc_chain_id=1,
        network_key="bsc",
    )

    with pytest.raises(RuntimeError, match="wrong chain ID"):
        await adapter.estimate_fee(
            from_address="0x" + "1" * 40,
            to_address="0x" + "2" * 40,
            value=Decimal("0.1"),
        )

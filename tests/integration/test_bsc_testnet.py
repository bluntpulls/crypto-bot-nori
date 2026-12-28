from __future__ import annotations

import pytest
from web3 import Web3

from tests.integration.helpers import live_rpc, require_live_testnet

BSC_TESTNET_CHAIN_ID = 97


@pytest.mark.asyncio
async def test_bsc_testnet_rpc_identity() -> None:
    require_live_testnet()
    rpc = live_rpc("RPC_BSC", "https://bsc-testnet-rpc.publicnode.com")
    web3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
    if not web3.is_connected():
        pytest.skip("BSC testnet RPC is unavailable")
    assert web3.eth.chain_id == BSC_TESTNET_CHAIN_ID

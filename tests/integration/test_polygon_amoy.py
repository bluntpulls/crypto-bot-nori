from __future__ import annotations

import pytest
from web3 import Web3

from tests.integration.helpers import live_rpc, require_live_testnet

POLYGON_AMOY_CHAIN_ID = 80002
POLYGON_AMOY_USDC = "0x41E94Eb019C0762f9Bfcf9Fb1E58725BfB0e7582"


@pytest.mark.asyncio
async def test_polygon_amoy_rpc_and_usdc_identity() -> None:
    require_live_testnet()
    rpc = live_rpc("RPC_POLYGON", "https://polygon-amoy-bor-rpc.publicnode.com")
    web3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
    if not web3.is_connected():
        pytest.skip("Polygon Amoy RPC is unavailable")
    assert web3.eth.chain_id == POLYGON_AMOY_CHAIN_ID
    code = web3.eth.get_code(Web3.to_checksum_address(POLYGON_AMOY_USDC))
    assert code not in {b"", b"0x"}

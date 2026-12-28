from __future__ import annotations

import pytest
from web3 import Web3

from tests.integration.helpers import live_rpc, require_live_testnet

ARBITRUM_SEPOLIA_CHAIN_ID = 421614
ARBITRUM_SEPOLIA_USDC = "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d"


@pytest.mark.asyncio
async def test_arbitrum_sepolia_rpc_and_usdc_identity() -> None:
    require_live_testnet()
    rpc = live_rpc("RPC_ARBITRUM", "https://arbitrum-sepolia-rpc.publicnode.com")
    web3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
    if not web3.is_connected():
        pytest.skip("Arbitrum Sepolia RPC is unavailable")
    assert web3.eth.chain_id == ARBITRUM_SEPOLIA_CHAIN_ID
    code = web3.eth.get_code(Web3.to_checksum_address(ARBITRUM_SEPOLIA_USDC))
    assert code not in {b"", b"0x"}

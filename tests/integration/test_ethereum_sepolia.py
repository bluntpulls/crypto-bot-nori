from __future__ import annotations

import pytest
from web3 import Web3

from tests.integration.helpers import live_rpc, require_live_testnet

SEPOLIA_CHAIN_ID = 11155111
SEPOLIA_USDC = "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238"


@pytest.mark.asyncio
async def test_ethereum_sepolia_rpc_and_usdc_identity() -> None:
    require_live_testnet()
    rpc = live_rpc("RPC_ETHEREUM", "https://ethereum-sepolia-rpc.publicnode.com")
    web3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
    if not web3.is_connected():
        pytest.skip("Ethereum Sepolia RPC is unavailable")
    assert web3.eth.chain_id == SEPOLIA_CHAIN_ID
    code = web3.eth.get_code(Web3.to_checksum_address(SEPOLIA_USDC))
    assert code not in {b"", b"0x"}

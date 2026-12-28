from __future__ import annotations

import pytest
from web3 import Web3

from tests.integration.helpers import live_rpc, require_live_testnet

BASE_SEPOLIA_CHAIN_ID = 84532
BASE_SEPOLIA_USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"


@pytest.mark.asyncio
async def test_base_sepolia_rpc_and_usdc_identity() -> None:
    require_live_testnet()
    rpc = live_rpc("RPC_BASE", "https://base-sepolia-rpc.publicnode.com")
    web3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
    if not web3.is_connected():
        pytest.skip("Base Sepolia RPC is unavailable")
    assert web3.eth.chain_id == BASE_SEPOLIA_CHAIN_ID
    code = web3.eth.get_code(Web3.to_checksum_address(BASE_SEPOLIA_USDC))
    assert code not in {b"", b"0x"}

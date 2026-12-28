from __future__ import annotations

import pytest
from solana.rpc.async_api import AsyncClient

from tests.integration.helpers import live_rpc, require_live_testnet

SOLANA_DEVNET_USDC = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"
SOLANA_DEVNET_GENESIS = "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"


@pytest.mark.asyncio
async def test_solana_devnet_rpc_and_usdc_mint() -> None:
    require_live_testnet()
    rpc = live_rpc("RPC_SOLANA", "https://api.devnet.solana.com")
    client = AsyncClient(rpc)
    try:
        genesis = await client.get_genesis_hash()
        if str(genesis.value) != SOLANA_DEVNET_GENESIS:
            pytest.skip("Solana RPC is not Devnet")
        mint = await client.get_account_info(SOLANA_DEVNET_USDC)
        assert mint.value is not None
    finally:
        await client.close()

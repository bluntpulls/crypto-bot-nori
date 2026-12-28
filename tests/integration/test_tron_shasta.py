from __future__ import annotations

import httpx
import pytest

from tests.integration.helpers import live_rpc, require_live_testnet


@pytest.mark.asyncio
async def test_tron_shasta_rpc_identity() -> None:
    require_live_testnet()
    rpc = live_rpc("TRON_SHASTA_RPC_URL", "https://api.shasta.trongrid.io")
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(f"{rpc.rstrip('/')}/wallet/getnowblock")
        if response.status_code >= 400:
            pytest.skip("TRON Shasta RPC is unavailable")
        payload = response.json()
        assert "block_header" in payload

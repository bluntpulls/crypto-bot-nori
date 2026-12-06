from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.core.redis as redis_module


@pytest.mark.asyncio
async def test_failed_redis_close_clears_client_and_allows_recreation(monkeypatch):
    client = SimpleNamespace(aclose=AsyncMock(side_effect=RuntimeError("close failed")))
    replacement = SimpleNamespace()
    from_url = MagicMock(return_value=replacement)

    monkeypatch.setattr(redis_module, "_redis", client)
    monkeypatch.setattr(
        redis_module,
        "get_settings",
        lambda: SimpleNamespace(redis_url="redis://test.invalid"),
    )
    monkeypatch.setattr(redis_module.Redis, "from_url", from_url)

    with pytest.raises(RuntimeError, match="close failed"):
        await redis_module.close_redis()

    assert redis_module._redis is None
    assert await redis_module.get_redis() is replacement
    from_url.assert_called_once_with("redis://test.invalid", decode_responses=True)

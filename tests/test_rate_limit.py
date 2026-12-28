from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot.middlewares import rate_limit
from app.bot.middlewares.rate_limit import RateLimitMiddleware


@pytest.mark.asyncio
async def test_rate_limit_uses_atomic_increment_with_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = SimpleNamespace(eval=AsyncMock(return_value=6))
    monkeypatch.setattr(rate_limit, "get_redis", AsyncMock(return_value=redis))
    handler = AsyncMock()
    middleware = RateLimitMiddleware(SimpleNamespace(rate_limit_per_minute=5))

    await middleware(
        handler,
        SimpleNamespace(),
        {"event_from_user": SimpleNamespace(id=123)},
    )

    redis.eval.assert_awaited_once()
    args = redis.eval.await_args.args
    assert "INCR" in args[0]
    assert "EXPIRE" in args[0]
    assert args[1:] == (1, "rl:123", 60)
    handler.assert_not_awaited()

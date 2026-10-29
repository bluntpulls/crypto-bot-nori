"""Offload Pillow renders so Telegram handlers stay non-blocking."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any


async def check_card_png(*, amount: Decimal, symbol: str, **kwargs: Any) -> bytes:
    from app.bot.check_card import render_check_card

    return await asyncio.to_thread(
        render_check_card, amount=amount, symbol=symbol, **kwargs
    )


async def wallet_banner_png(*, balance: str, subtitle: str = "доступно") -> bytes:
    from app.bot.banners import render_wallet_banner

    return await asyncio.to_thread(
        render_wallet_banner, balance=balance, subtitle=subtitle
    )


async def banner_png(*, title: str, kind: str = "setup") -> bytes:
    from app.bot.banners import render_banner

    return await asyncio.to_thread(render_banner, title=title, kind=kind)


async def onboard_slide_png(step: int) -> bytes:
    from app.bot.banners import render_onboard_slide

    return await asyncio.to_thread(render_onboard_slide, step)


async def send_confirm_png(*, amount: str, symbol: str, dest: str) -> bytes:
    from app.bot.banners import render_send_confirm

    return await asyncio.to_thread(
        render_send_confirm, amount=amount, symbol=symbol, dest=dest
    )

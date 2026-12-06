from aiogram import Router

from app.bot.handlers import (
    address_book,
    admin_panel,
    checks,
    invoices,
    menu,
    send,
    start,
    user_access,
)


def setup_routers() -> Router:
    root = Router()
    root.include_router(admin_panel.router)
    root.include_router(user_access.router)
    root.include_router(start.router)
    root.include_router(checks.router)
    root.include_router(invoices.router)
    root.include_router(menu.router)
    root.include_router(send.router)
    root.include_router(address_book.router)
    return root

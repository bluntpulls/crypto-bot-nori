from __future__ import annotations

from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.bot.branding import (
    asset_emoji_id,
    btn,
    custom_emoji_id,
    network_emoji_id,
)
from app.bot.ui.registry import (
    USDT_NETWORK_ORDER,
    asset_display_name,
    asset_emoji_key,
    asset_priority,
    emoji_unicode,
    network_display_name,
    network_emoji_key,
)
from app.core.config import Settings
from app.database.enums import AssetKind


def _button(
    settings: Settings,
    *,
    text_key: str,
    title: str,
    callback_data: str | None = None,
    url: str | None = None,
    web_app: str | None = None,
    copy_text: str | None = None,
    switch_inline_query: str | None = None,
) -> InlineKeyboardButton:
    text = btn(settings, text_key, title)
    kwargs: dict = {"text": text}
    if callback_data:
        kwargs["callback_data"] = callback_data
    if url:
        kwargs["url"] = url
    if web_app:
        kwargs["web_app"] = WebAppInfo(url=web_app)
    if copy_text:
        kwargs["copy_text"] = CopyTextButton(text=copy_text[:256])
    if switch_inline_query is not None:
        kwargs["switch_inline_query"] = switch_inline_query
    emoji_id = custom_emoji_id(settings, text_key)
    if emoji_id and (
        callback_data or web_app or copy_text or url or switch_inline_query is not None
    ):
        kwargs["icon_custom_emoji_id"] = emoji_id
    return InlineKeyboardButton(**kwargs)


def _asset_button(settings: Settings, symbol: str, callback_data: str) -> InlineKeyboardButton:
    emoji_id = asset_emoji_id(settings, symbol)
    label = asset_display_name(symbol)
    text = label if emoji_id else f"{emoji_unicode(asset_emoji_key(symbol))} {label}"
    kwargs: dict = {"text": text, "callback_data": callback_data}
    if emoji_id:
        kwargs["icon_custom_emoji_id"] = emoji_id
    return InlineKeyboardButton(**kwargs)


def _network_button(
    settings: Settings,
    network_key: str,
    network_name: str,
    callback_data: str,
    *,
    is_testnet: bool | None = None,
) -> InlineKeyboardButton:
    emoji_id = network_emoji_id(settings, network_key)
    label = network_display_name(
        network_key,
        network_name,
        is_testnet=is_testnet,
    )
    text = (
        label
        if emoji_id
        else f"{emoji_unicode(network_emoji_key(network_key))} {label}"
    )
    kwargs: dict = {"text": text, "callback_data": callback_data}
    if emoji_id:
        kwargs["icon_custom_emoji_id"] = emoji_id
    return InlineKeyboardButton(**kwargs)


def _active_tokens(network) -> list:
    tokens = [
        t
        for t in network.tokens
        if t.is_active and (t.kind == AssetKind.NATIVE or t.contract_address)
    ]
    if not tokens:
        tokens = [t for t in network.tokens if t.kind == AssetKind.NATIVE]
    return tokens


CUSTOMER_PICKER_SYMBOLS = ("USDT", "USDC")


def customer_picker_symbols(symbols: list[str] | set[str]) -> list[str]:
    found = {symbol.upper() for symbol in symbols}
    return [symbol for symbol in CUSTOMER_PICKER_SYMBOLS if symbol in found]


def collect_symbols(networks: list) -> list[str]:
    found: dict[str, str] = {}
    for network in networks:
        for token in _active_tokens(network):
            found[token.symbol.upper()] = token.symbol
    return customer_picker_symbols(found)


def sort_networks_for_symbol(networks: list, symbol: str | None = None) -> list:
    del symbol
    return sorted(
        networks,
        key=lambda network: (
            USDT_NETWORK_ORDER.get(getattr(network, "key", ""), 50),
            getattr(network, "key", ""),
        ),
    )


def networks_with_symbol(networks: list, symbol: str) -> list:
    sym = symbol.upper()
    matched = []
    for network in networks:
        if any(t.symbol.upper() == sym for t in _active_tokens(network)):
            matched.append(network)
    return sort_networks_for_symbol(matched, symbol)


def transfer_networks_with_symbol(networks: list, symbol: str) -> list:
    sym = symbol.upper()
    matched = [
        network
        for network in networks
        if (
            network.network_family != "tron"
            or getattr(network, "key", "") == "tron_mainnet"
        )
        and any(token.symbol.upper() == sym for token in _active_tokens(network))
    ]
    return sort_networks_for_symbol(matched, symbol)


def collect_transfer_symbols(networks: list) -> list[str]:
    return collect_symbols(
        [
            network
            for network in networks
            if network.network_family != "tron"
            or getattr(network, "key", "") == "tron_mainnet"
        ]
    )


def main_menu_kb(settings: Settings, *, hide_balance: bool = False) -> InlineKeyboardMarkup:
    """Primary wallet navigation shown consistently in every overview."""
    del hide_balance
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(settings, text_key="wallet", title="Кошельки", callback_data="menu:wallets"),
        _button(settings, text_key="assets", title="Балансы", callback_data="menu:balances"),
    )
    builder.row(
        _button(settings, text_key="deposit", title="Получить", callback_data="menu:receive"),
        _button(settings, text_key="withdraw", title="Отправить", callback_data="menu:send"),
    )
    builder.row(
        _button(
            settings,
            text_key="history",
            title="История",
            callback_data="menu:history",
        ),
        _button(
            settings,
            text_key="checks",
            title="Чеки",
            callback_data="menu:checks",
        ),
    )
    builder.row(
        _button(
            settings,
            text_key="user",
            title="Мой кабинет",
            callback_data="menu:cabinet",
        ),
        _button(
            settings,
            text_key="settings",
            title="Настройки",
            callback_data="menu:settings",
        ),
    )
    builder.row(
        _button(
            settings,
            text_key="help",
            title="❓ Помощь",
            callback_data="menu:help",
        ),
    )
    return builder.as_markup()


def onboarding_setup_kb(settings: Settings) -> InlineKeyboardMarkup:
    """CryptoBot-style CTA — photo slides + Mini App + open wallet."""
    rows: list[list[InlineKeyboardButton]] = []
    if settings.miniapp_url:
        rows.append(
            [
                _button(
                    settings,
                    text_key="open_app",
                    title="Настроить аккаунт",
                    web_app=settings.miniapp_url,
                )
            ]
        )
    rows.append(
        [
            _button(
                settings,
                text_key="next",
                title="Далее",
                callback_data="onboard:1",
            )
        ]
    )
    rows.append(
        [
            _button(
                settings,
                text_key="wallet",
                title="Открыть кошелёк",
                callback_data="onboard:done",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def onboarding_kb(settings: Settings, step: int) -> InlineKeyboardMarkup:
    if step < 3:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    _button(
                        settings,
                        text_key="next",
                        title="Далее",
                        callback_data=f"onboard:{step + 1}",
                    )
                ],
                [
                    _button(
                        settings,
                        text_key="skip",
                        title="Пропустить",
                        callback_data="onboard:done",
                    )
                ],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="open_app",
                    title="Открыть NORI",
                    callback_data="onboard:done",
                )
            ]
        ]
    )


def more_kb(settings: Settings) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(
            settings,
            text_key="addresses",
            title="Адресная книга",
            callback_data="menu:addressbook",
        ),
        _button(settings, text_key="security", title="Безопасность", callback_data="menu:security"),
    )
    builder.row(
        _button(settings, text_key="settings", title="Настройки", callback_data="menu:settings"),
        _button(settings, text_key="help", title="Помощь", callback_data="menu:help"),
    )
    builder.row(
        _button(
            settings,
            text_key="wallet",
            title="Адреса кошельков",
            callback_data="menu:addresses",
        ),
        _button(settings, text_key="invite", title="Пригласить", callback_data="menu:invite"),
    )
    builder.row(_button(settings, text_key="back", title="Назад", callback_data="menu:home"))
    return builder.as_markup()


def settings_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="assets",
                    title="Активы и балансы",
                    callback_data="menu:balances",
                ),
                _button(
                    settings,
                    text_key="addresses",
                    title="Адреса кошельков",
                    callback_data="menu:addresses",
                ),
            ],
            [
                _button(
                    settings,
                    text_key="filter_zero",
                    title="Показать / скрыть нули",
                    callback_data="prefs:zeros",
                ),
                _button(
                    settings,
                    text_key="privacy",
                    title="Скрыть / показать баланс",
                    callback_data="prefs:privacy",
                ),
            ],
            [
                _button(
                    settings,
                    text_key="security",
                    title="Безопасность",
                    callback_data="menu:security",
                ),
                _button(
                    settings,
                    text_key="check",
                    title="Помощь",
                    callback_data="menu:help",
                ),
            ],
            [
                _button(
                    settings,
                    text_key="back",
                    title="В меню",
                    callback_data="menu:home",
                )
            ],
        ]
    )


def checks_hub_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="create_check",
                    title="Создать чек",
                    callback_data="check:create",
                )
            ],
            [
                _button(
                    settings,
                    text_key="my_checks",
                    title="Мои чеки",
                    callback_data="check:mine",
                )
            ],
            [
                _button(
                    settings,
                    text_key="exchange",
                    title="Счета",
                    callback_data="menu:invoices",
                )
            ],
            [_button(settings, text_key="back", title="В кошелёк", callback_data="menu:home")],
        ]
    )


def check_restrictions_kb(settings: Settings, data: dict) -> InlineKeyboardMarkup:
    checkmark = f"{emoji_unicode('success')} "
    pwd = f"{checkmark}Пароль" if data.get("password") else "Пароль"
    user = (
        f"{checkmark}@{data['allowed_username']}"
        if data.get("allowed_username")
        else "Только @user"
    )
    multi = (
        f"{checkmark}×{data.get('max_activations', 1)}"
        if int(data.get("max_activations") or 1) > 1
        else "Мульти-чек"
    )
    exp = f"{checkmark}Срок" if data.get("expires_hours") else "Срок жизни"
    note = f"{checkmark}Описание" if data.get("note") else "Описание"
    chat = f"{checkmark}Канал" if data.get("required_chat_id") else "Канал"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=pwd, callback_data="check:rest:password"),
                InlineKeyboardButton(text=user, callback_data="check:rest:user"),
            ],
            [
                InlineKeyboardButton(text=multi, callback_data="check:rest:multi"),
                InlineKeyboardButton(text=exp, callback_data="check:rest:expiry"),
            ],
            [
                InlineKeyboardButton(text=chat, callback_data="check:rest:channel"),
                InlineKeyboardButton(text=note, callback_data="check:rest:note"),
            ],
            [
                _button(
                    settings,
                    text_key="confirm",
                    title="Создать чек",
                    callback_data="check:confirm",
                )
            ],
            [_button(settings, text_key="back", title="Назад", callback_data="check:create")],
        ]
    )


def check_expiry_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="1 час", callback_data="check:exp:1"),
                InlineKeyboardButton(text="24 часа", callback_data="check:exp:24"),
                InlineKeyboardButton(text="7 дней", callback_data="check:exp:168"),
            ],
            [
                InlineKeyboardButton(text="Без срока", callback_data="check:exp:0"),
            ],
            [_button(settings, text_key="back", title="Назад", callback_data="check:rest:back")],
        ]
    )


def invoices_hub_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="create_check",
                    title="Создать счёт",
                    callback_data="invoice:create",
                )
            ],
            [
                _button(
                    settings,
                    text_key="my_checks",
                    title="Мои счета",
                    callback_data="invoice:mine",
                )
            ],
            [_button(settings, text_key="back", title="Назад", callback_data="menu:checks")],
        ]
    )


def confirm_invoice_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="confirm",
                    title="Создать счёт",
                    callback_data="invoice:confirm",
                )
            ],
            [_button(settings, text_key="cancel", title="Отмена", callback_data="menu:invoices")],
        ]
    )


def invoice_pay_kb(settings: Settings, code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="deposit",
                    title="Оплатить",
                    callback_data=f"invoice:pay:{code}",
                )
            ],
            [_button(settings, text_key="back", title="В кошелёк", callback_data="menu:home")],
        ]
    )


def check_amount_kb(
    settings: Settings,
    *,
    symbol: str | None = None,
    back: str = "check:create",
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="10", callback_data="check:amt:10"),
                InlineKeyboardButton(text="25", callback_data="check:amt:25"),
                InlineKeyboardButton(text="50", callback_data="check:amt:50"),
            ],
            [
                InlineKeyboardButton(text="100", callback_data="check:amt:100"),
                InlineKeyboardButton(text="250", callback_data="check:amt:250"),
                _button(
                    settings,
                    text_key="assets",
                    title="Своя",
                    callback_data="check:amt:custom",
                ),
            ],
            [_button(settings, text_key="back", title="Назад", callback_data=back)],
        ]
    )


def check_share_kb(
    settings: Settings,
    *,
    link: str,
    code: str,
    amount: str = "",
    symbol: str = "",
) -> InlineKeyboardMarkup:
    """CryptoBot-style: primary = switch_inline gift photo into any chat."""
    base = (settings.miniapp_url or "").rstrip("/")
    if base.endswith("/miniapp"):
        origin = base[: -len("/miniapp")]
    else:
        origin = base
    share_target = f"{origin}/check/{code}" if origin else link
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="invite",
                    title="Отправить другу",
                    switch_inline_query=f"check_{code}",
                )
            ],
            [
                _button(
                    settings,
                    text_key="copy",
                    title="Скопировать ссылку",
                    copy_text=share_target,
                )
            ],
            [
                InlineKeyboardButton(
                    text="Управление",
                    callback_data=f"check:view:{code}",
                ),
                _button(
                    settings,
                    text_key="share",
                    title="Переслать фото",
                    switch_inline_query=f"check_{code}",
                ),
            ],
            [
                _button(
                    settings,
                    text_key="cancel",
                    title="Удалить чек",
                    callback_data=f"check:cancel:{code}",
                )
            ],
            [
                _button(
                    settings,
                    text_key="my_checks",
                    title="Мои чеки",
                    callback_data="check:mine",
                )
            ],
            [_button(settings, text_key="back", title="К чекам", callback_data="menu:checks")],
        ]
    )


def check_receive_kb(
    settings: Settings,
    *,
    link: str,
    amount: str,
    symbol: str,
    code: str | None = None,
) -> InlineKeyboardMarkup:
    label = f"Получить {amount} {symbol}"
    rows: list[list[InlineKeyboardButton]] = [
        [_button(settings, text_key="claim", title=label, url=link)],
    ]
    if code:
        rows.append(
            [
                _button(
                    settings,
                    text_key="claim",
                    title="Получить здесь",
                    callback_data=f"check:claim:{code}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def collect_check_assets(
    networks: list,
    *,
    supported_route_ids: set[tuple[int, int]] | None = None,
) -> list[tuple[str, str, str]]:
    """One entry per symbol with preferred network.

    Returns list of (symbol, network_key, network_name).
    USDT prefers TRON TRC-20 when that route is present.
    """
    preferred_net = {
        "USDT": "tron_mainnet",
        "USDC": "solana",
        "SOL": "solana",
        "ETH": "ethereum",
        "BNB": "bsc",
        "MATIC": "polygon",
        "POL": "polygon",
    }
    by_symbol: dict[str, list] = {}
    for network in networks:
        for token in _active_tokens(network):
            if (
                supported_route_ids is not None
                and (network.id, token.id) not in supported_route_ids
            ):
                continue
            sym = token.symbol.upper()
            by_symbol.setdefault(sym, []).append(network)

    out: list[tuple[str, str, str]] = []
    for sym in sorted(by_symbol.keys(), key=lambda s: (asset_priority(s), s)):
        nets = by_symbol[sym]
        want = preferred_net.get(sym)
        chosen = None
        if want:
            for n in nets:
                if n.key == want:
                    chosen = n
                    break
        if chosen is None:
            for n in nets:
                if n.key in {"tron_mainnet", "solana_mainnet", "solana"}:
                    chosen = n
                    break
            if chosen is None:
                chosen = sort_networks_for_symbol(nets)[0]
        out.append((sym, chosen.key, chosen.name))
    return out


def check_assets_kb(settings: Settings, pairs: list[tuple[str, str, str]]) -> InlineKeyboardMarkup:
    """Single-tap asset pick for checks — label is just the coin (USDT, SOL)."""
    builder = InlineKeyboardBuilder()
    row: list[InlineKeyboardButton] = []
    for symbol, _network_key, _name in pairs:
        emoji_id = asset_emoji_id(settings, symbol)
        label = asset_display_name(symbol)
        text = (
            label
            if emoji_id
            else f"{emoji_unicode(asset_emoji_key(symbol))} {label}"
        )
        kwargs: dict = {"text": text, "callback_data": f"check:sym:{symbol}"}
        if emoji_id:
            kwargs["icon_custom_emoji_id"] = emoji_id
        row.append(InlineKeyboardButton(**kwargs))
        if len(row) == 2:
            builder.row(*row)
            row = []
    if row:
        builder.row(*row)
    builder.row(_button(settings, text_key="back", title="Назад", callback_data="menu:checks"))
    return builder.as_markup()


def my_checks_kb(settings: Settings, rows: list) -> InlineKeyboardMarkup:
    """Open each check again anytime (CryptoBot / xRocket style)."""
    from decimal import Decimal

    from app.bot.ui.registry import emoji_markup, status_emoji_key, status_label
    from app.bot.ui.texts import format_amount
    from app.database.enums import CheckStatus

    builder = InlineKeyboardBuilder()
    # Active first so you can reopen and edit
    ordered = sorted(
        rows,
        key=lambda c: (0 if c.status == CheckStatus.ACTIVE else 1, -(c.id or 0)),
    )
    for check in ordered:
        amt = format_amount(Decimal(str(check.amount)))
        if check.status == CheckStatus.ACTIVE:
            rem = int(check.max_activations or 1) - int(check.activations_used or 0)
            label = f"{emoji_unicode('edit')} {amt} {check.asset_symbol} · ×{rem}"
        else:
            label = (
                f"{emoji_markup(settings, status_emoji_key(check.status))} "
                f"{amt} {check.asset_symbol} · {status_label(check.status)}"
            )
        builder.row(
            InlineKeyboardButton(
                text=label[:64],
                callback_data=f"check:view:{check.code}",
            )
        )
    builder.row(_button(settings, text_key="back", title="Назад", callback_data="menu:checks"))
    return builder.as_markup()


def check_detail_kb(settings: Settings, code: str, *, active: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if active:
        rows.append(
            [
                _button(
                    settings,
                    text_key="invite",
                    title="Отправить",
                    switch_inline_query=f"check_{code}",
                ),
                _button(
                    settings,
                    text_key="share",
                    title="Переслать фото",
                    switch_inline_query=f"check_{code}",
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="Ограничения",
                    callback_data=f"check:editrest:{code}",
                ),
                InlineKeyboardButton(
                    text="Сумма",
                    callback_data=f"check:editamt:{code}",
                ),
            ]
        )
        rows.append(
            [
                _button(
                    settings,
                    text_key="cancel",
                    title="Удалить чек",
                    callback_data=f"check:cancel:{code}",
                )
            ]
        )
    rows.append([_button(settings, text_key="back", title="К списку", callback_data="check:mine")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def check_edit_restrictions_kb(
    settings: Settings,
    data: dict,
    code: str,
) -> InlineKeyboardMarkup:
    checkmark = f"{emoji_unicode('success')} "
    pwd = f"{checkmark}Пароль" if data.get("password") else "Пароль"
    user = (
        f"{checkmark}@{data['allowed_username']}"
        if data.get("allowed_username")
        else "Только @user"
    )
    multi = (
        f"{checkmark}×{data.get('max_activations', 1)}"
        if int(data.get("max_activations") or 1) > 1
        else "Мульти-чек"
    )
    exp = f"{checkmark}Срок" if data.get("expires_hours") else "Срок жизни"
    note = f"{checkmark}Описание" if data.get("note") else "Описание"
    chat = f"{checkmark}Канал" if data.get("required_chat_id") else "Канал"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=pwd, callback_data="check:rest:password"),
                InlineKeyboardButton(text=user, callback_data="check:rest:user"),
            ],
            [
                InlineKeyboardButton(text=multi, callback_data="check:rest:multi"),
                InlineKeyboardButton(text=exp, callback_data="check:rest:expiry"),
            ],
            [
                InlineKeyboardButton(text=chat, callback_data="check:rest:channel"),
                InlineKeyboardButton(text=note, callback_data="check:rest:note"),
            ],
            [
                _button(
                    settings,
                    text_key="confirm",
                    title="Сохранить",
                    callback_data=f"check:saverest:{code}",
                )
            ],
            [_button(settings, text_key="back", title="Назад", callback_data=f"check:view:{code}")],
        ]
    )


def check_claim_kb(
    settings: Settings,
    code: str,
    *,
    amount: str = "",
    symbol: str = "",
) -> InlineKeyboardMarkup:
    label = f"Получить {amount} {symbol}".strip() if amount and symbol else "Получить"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="claim",
                    title=label,
                    callback_data=f"check:claim:{code}",
                )
            ],
            [_button(settings, text_key="back", title="В кошелёк", callback_data="menu:home")],
        ]
    )


def back_kb(settings: Settings, target: str = "menu:home") -> InlineKeyboardMarkup:
    rows = [[_button(settings, text_key="back", title="⬅️ Назад", callback_data=target)]]
    if target != "menu:home":
        rows.append(
            [_button(settings, text_key="wallet", title="🏠 Главное меню", callback_data="menu:home")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def help_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Как пополнить", callback_data="help:deposit")],
            [InlineKeyboardButton(text="Переводы и комиссия", callback_data="help:fees")],
            [InlineKeyboardButton(text="Чеки", callback_data="help:checks")],
            [InlineKeyboardButton(text="PIN и безопасность", callback_data="help:pin")],
            [_button(settings, text_key="back", title="🏠 Главное меню", callback_data="menu:home")],
        ]
    )


def wallet_create_networks_kb(
    settings: Settings,
    networks: list,
    *,
    back_callback: str,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for network in networks:
        builder.row(
            _network_button(
                settings,
                network.key,
                network.name,
                f"wallet:create:network:{network.key}",
                is_testnet=getattr(network, "is_testnet", None),
            )
        )
    builder.row(_button(settings, text_key="back", title="Назад", callback_data=back_callback))
    builder.row(
        _button(
            settings,
            text_key="cancel",
            title="Отмена",
            callback_data="wallet:create:cancel",
        )
    )
    return builder.as_markup()


def wallet_create_assets_kb(
    settings: Settings,
    symbols: list[str],
    *,
    back_callback: str,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for symbol in symbols:
        builder.row(
            _asset_button(
                settings,
                symbol,
                f"wallet:create:asset:{symbol.lower()}",
            )
        )
    builder.row(_button(settings, text_key="back", title="Назад", callback_data=back_callback))
    builder.row(
        _button(
            settings,
            text_key="cancel",
            title="Отмена",
            callback_data="wallet:create:cancel",
        )
    )
    return builder.as_markup()


def assets_pick_kb(
    settings: Settings,
    symbols: list[str],
    prefix: str,
    *,
    include_tron_preview: bool = False,
    include_tron_shasta: bool = False,
    wallet_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Step 1: choose asset (USDT, SOL, …)."""
    builder = InlineKeyboardBuilder()
    row: list[InlineKeyboardButton] = []
    for symbol in symbols:
        callback_data = (
            f"receive:wallet:{wallet_id}:sym:{symbol}"
            if prefix == "receive" and wallet_id is not None
            else f"{prefix}:sym:{symbol}"
        )
        row.append(_asset_button(settings, symbol, callback_data))
        if len(row) == 2:
            builder.row(*row)
            row = []
    if row:
        builder.row(*row)
    if include_tron_preview and prefix in {"send", "receive"}:
        builder.row(
            _button(
                settings,
                text_key="tron",
                title="TRON · пока недоступен",
                callback_data=(
                    f"receive:wallet:{wallet_id}:tron:preview"
                    if prefix == "receive" and wallet_id is not None
                    else f"{prefix}:tron:preview"
                ),
            )
        )
    if include_tron_shasta and prefix == "receive" and wallet_id is not None:
        builder.row(
            _network_button(
                settings,
                "tron_shasta",
                "TRON",
                callback_data=f"receive:wallet:{wallet_id}:tron:shasta",
                is_testnet=True,
            )
        )
    if prefix == "invoice":
        back = "menu:invoices"
    elif prefix == "check":
        back = "menu:checks"
    elif prefix == "receive":
        back = "receive:start" if wallet_id is not None else "menu:home"
    else:
        back = "menu:home"
    builder.row(_button(settings, text_key="back", title="Назад", callback_data=back))
    return builder.as_markup()


def receive_wallet_picker_kb(
    settings: Settings,
    wallets: list,
    *,
    back_callback: str = "menu:home",
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=(
                    f"{emoji_unicode('success')} " if wallet.is_selected else ""
                ) + wallet.label[:55],
                callback_data=f"receive:wallet:{wallet.id}",
            )
        ]
        for wallet in wallets
    ]
    rows.append(
        [
            _button(
                settings,
                text_key="wallet",
                title="Создать кошелёк",
                callback_data="receive:create",
            )
        ]
    )
    rows.append(
        [_button(settings, text_key="back", title="Назад", callback_data=back_callback)]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def check_wallet_picker_kb(settings: Settings, wallets: list) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=(
                    f"{emoji_unicode('success')} " if wallet.is_selected else ""
                ) + wallet.label[:55],
                callback_data=f"check:wallet:{wallet.id}",
            )
        ]
        for wallet in wallets
    ]
    rows.append(
        [_button(settings, text_key="back", title="Назад", callback_data="check:create")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def send_wallet_picker_kb(settings: Settings, wallets: list) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=(
                    f"{emoji_unicode('success')} " if wallet.is_selected else ""
                ) + wallet.label[:55],
                callback_data=f"send:wallet:{wallet.id}",
            )
        ]
        for wallet in wallets
    ]
    rows.extend(
        [
            [
                _button(
                    settings,
                    text_key="wallet",
                    title="Управление кошельками",
                    callback_data="menu:wallets",
                )
            ],
            [_button(settings, text_key="back", title="Назад", callback_data="menu:home")],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def send_cancel_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(settings, text_key="cancel", title="Отмена", callback_data="send:cancel")]
        ]
    )


def networks_for_asset_kb(
    settings: Settings,
    networks: list,
    prefix: str,
    symbol: str,
    *,
    wallet_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Step 2: choose network for a picked asset."""
    builder = InlineKeyboardBuilder()
    for network in networks:
        builder.row(
            _network_button(
                settings,
                network.key,
                network.name,
                (
                    f"receive:wallet:{wallet_id}:asset:{network.key}:{symbol}"
                    if prefix == "receive" and wallet_id is not None
                    else f"{prefix}:asset:{network.key}:{symbol}"
                ),
                is_testnet=getattr(network, "is_testnet", None),
            )
        )
    if prefix == "receive" and wallet_id is not None:
        back = f"receive:wallet:{wallet_id}:start"
    elif prefix == "check":
        back = "check:create"
    elif prefix == "wallet-create":
        back = "wallet:create:back:assets"
    else:
        back = f"{prefix}:start"
    builder.row(_button(settings, text_key="back", title="Назад", callback_data=back))
    return builder.as_markup()


def networks_kb(settings: Settings, networks: list, prefix: str) -> InlineKeyboardMarkup:
    """Legacy network-first keyboard (kept for addresses / rare paths)."""
    builder = InlineKeyboardBuilder()
    ordered = sort_networks_for_symbol(networks)
    for network in ordered:
        builder.row(
            _network_button(
                settings,
                network.key,
                network.name,
                f"{prefix}:net:{network.key}",
                is_testnet=getattr(network, "is_testnet", None),
            )
        )
    back = "menu:checks" if prefix == "check" else "menu:home"
    builder.row(_button(settings, text_key="back", title="Назад", callback_data=back))
    return builder.as_markup()


def assets_kb(
    settings: Settings,
    tokens: list,
    prefix: str,
    network_key: str,
) -> InlineKeyboardMarkup:
    """Legacy asset keyboard after network pick."""
    builder = InlineKeyboardBuilder()
    for token in tokens:
        if not token.is_active:
            continue
        if token.kind == AssetKind.ERC20 and not token.contract_address:
            continue
        builder.row(
            _asset_button(
                settings,
                token.symbol,
                f"{prefix}:asset:{network_key}:{token.symbol}",
            )
        )
    back_map = {
        "receive": "receive:start",
        "send": "send:start",
        "check": "check:create",
    }
    builder.row(
        _button(
            settings,
            text_key="back",
            title="Назад",
            callback_data=back_map.get(prefix, "menu:home"),
        )
    )
    return builder.as_markup()


def receive_actions_kb(
    settings: Settings,
    *,
    network_key: str,
    symbol: str,
    address: str,
    wallet_id: int | None = None,
) -> InlineKeyboardMarkup:
    qr_callback = (
        f"receive:wallet:{wallet_id}:qr:{network_key}:{symbol}"
        if wallet_id is not None
        else f"receive:qr:{network_key}:{symbol}"
    )
    back_callback = "receive:wallets" if wallet_id is not None else f"receive:sym:{symbol}"
    rows: list[list[InlineKeyboardButton]] = [
        [
            _button(settings, text_key="copy", title="Копировать", copy_text=address),
            _button(
                settings,
                text_key="qr",
                title="QR",
                callback_data=qr_callback,
            ),
        ],
        [
            _button(
                settings,
                text_key="wallet",
                title="Кошельки",
                callback_data="menu:wallets",
            )
        ],
    ]
    if settings.miniapp_url:
        rows.append(
            [
                _button(
                    settings,
                    text_key="open_app",
                    title="Открыть кошелёк",
                    web_app=settings.miniapp_url,
                )
            ]
        )
    rows.append(
        [_button(settings, text_key="back", title="Назад", callback_data=back_callback)]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def send_recipient_kb(
    settings: Settings,
    *,
    saved_recipients: list[tuple[int, str, str, str]] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for recipient_id, name, symbol, network_name in saved_recipients or []:
        display_network = network_display_name("", network_name)
        rows.append(
            [
                _button(
                    settings,
                    text_key="address",
                    title=f"{name} · {symbol} / {display_network}"[:64],
                    callback_data=f"send:recipient:saved:{recipient_id}",
                )
            ]
        )
    rows.extend(
        [
            [
                _button(
                    settings,
                    text_key="address",
                    title="Ввести новый адрес",
                    callback_data="send:to:address",
                )
            ],
            [
                _button(
                    settings,
                    text_key="addresses",
                    title="Добавить в адресную книгу",
                    callback_data="addressbook:add:send",
                )
            ],
            [
                _button(
                    settings,
                    text_key="invite",
                    title="Внутренний перевод",
                    callback_data="send:to:user",
                )
            ],
            [_button(settings, text_key="back", title="Назад", callback_data="send:start")],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def address_book_root_kb(
    settings: Settings,
    entries: list[tuple[int, str, str, str]],
    *,
    search_results: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for recipient_id, name, symbol, network_name in entries:
        display_network = network_display_name("", network_name)
        builder.row(
            _button(
                settings,
                text_key="address",
                title=f"{name} · {symbol} / {display_network}"[:64],
                callback_data=f"addressbook:open:{recipient_id}",
            )
        )
    if not search_results:
        builder.row(
            _button(
                settings,
                text_key="add",
                title="Добавить получателя",
                callback_data="addressbook:add",
            ),
            _button(
                settings,
                text_key="search",
                title="Поиск",
                callback_data="addressbook:search",
            ),
        )
    else:
        builder.row(
            _button(
                settings,
                text_key="search",
                title="Новый поиск",
                callback_data="addressbook:search",
            )
        )
    builder.row(
        _button(
            settings,
            text_key="back",
            title="Назад" if search_results else "В меню",
            callback_data="addressbook:start" if search_results else "menu:home",
        )
    )
    return builder.as_markup()


def address_book_networks_kb(settings: Settings, networks: list) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for network in networks:
        builder.row(
            _network_button(
                settings,
                network.key,
                network.name,
                f"addressbook:network:{network.key}",
                is_testnet=getattr(network, "is_testnet", None),
            )
        )
    builder.row(
        _button(
            settings,
            text_key="back",
            title="Назад",
            callback_data="addressbook:start",
        )
    )
    return builder.as_markup()


def address_book_assets_kb(
    settings: Settings,
    network_key: str,
    tokens: list,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for token in tokens:
        builder.row(
            _asset_button(
                settings,
                token.symbol,
                f"addressbook:asset:{network_key}:{token.symbol}",
            )
        )
    builder.row(
        _button(
            settings,
            text_key="back",
            title="Назад",
            callback_data="addressbook:network:back",
        )
    )
    return builder.as_markup()


def address_book_entry_kb(
    settings: Settings,
    recipient_id: int,
    *,
    address: str | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    if address:
        rows.append(
            [
                _button(
                    settings,
                    text_key="copy",
                    title="Копировать адрес",
                    copy_text=address,
                )
            ]
        )
    rows.extend(
        [
            [
                _button(
                    settings,
                    text_key="rename",
                    title="Изменить имя",
                    callback_data=f"addressbook:rename:{recipient_id}",
                )
            ],
            [
                _button(
                    settings,
                    text_key="address",
                    title="Изменить адрес",
                    callback_data=f"addressbook:edit-address:{recipient_id}",
                )
            ],
            [
                _button(
                    settings,
                    text_key="delete",
                    title="Удалить",
                    callback_data=f"addressbook:delete:{recipient_id}",
                )
            ],
            [
                _button(
                    settings,
                    text_key="back",
                    title="Назад",
                    callback_data="addressbook:start",
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def wallet_addresses_kb(
    settings: Settings,
    pairs: list[tuple[str, str, str]],
) -> InlineKeyboardMarkup:
    rows = []
    for key, name, address in pairs:
        label = network_display_name(key, name)
        rows.append(
            [
                _button(
                    settings,
                    text_key="copy",
                    title=f"Копировать · {label}"[:64],
                    copy_text=address,
                )
            ]
        )
    rows.append(
        [_button(settings, text_key="back", title="Назад", callback_data="menu:more")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def address_book_delete_kb(settings: Settings, recipient_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="delete",
                    title="Подтвердить удаление",
                    callback_data=f"addressbook:delete-confirm:{recipient_id}",
                )
            ],
            [
                _button(
                    settings,
                    text_key="back",
                    title="Назад",
                    callback_data=f"addressbook:open:{recipient_id}",
                )
            ],
        ]
    )


def address_book_input_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="cancel",
                    title="Отмена",
                    callback_data="addressbook:back",
                )
            ]
        ]
    )


def transfer_quote_review_kb(
    settings: Settings,
    quote_id: str,
    *,
    recipient_address: str | None = None,
    can_confirm: bool = False,
    can_confirm_withdrawal: bool = False,
    can_confirm_reviewed_withdrawal: bool = False,
    can_cancel_withdrawal: bool = False,
) -> InlineKeyboardMarkup:
    rows = []
    if recipient_address:
        rows.append(
            [
                _button(
                    settings,
                    text_key="copy",
                    title="Копировать адрес получателя",
                    copy_text=recipient_address,
                )
            ]
        )
    if can_confirm:
        rows.append(
            [
                _button(
                    settings,
                    text_key="confirm",
                    title="Подтвердить внутренний перевод",
                    callback_data=f"quote:confirm:{quote_id}",
                )
            ]
        )
    if can_confirm_withdrawal:
        rows.append(
            [
                _button(
                    settings,
                    text_key="confirm",
                    title="Подтвердить вывод",
                    callback_data=f"quote:confirm-withdrawal:{quote_id}",
                )
            ]
        )
    if can_confirm_reviewed_withdrawal:
        rows.append(
            [
                _button(
                    settings,
                    text_key="confirm",
                    title=(
                        "Подтвердить тестовый вывод"
                        if settings.is_testnet
                        else "Подтвердить вывод"
                    ),
                    callback_data=f"quote:confirm-reviewed:{quote_id}",
                )
            ]
        )
    if can_cancel_withdrawal:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Отменить вывод",
                    callback_data=f"quote:cancel-withdrawal:{quote_id}",
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text="Показать расчёт",
                    callback_data=f"quote:review:{quote_id}",
                )
            ],
            [
                _button(
                    settings,
                    text_key="back",
                    title="Новый расчёт",
                    callback_data="send:start",
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(
        inline_keyboard=rows
    )


def confirm_check_kb(
    settings: Settings,
    *,
    network_key: str = "",
    symbol: str = "",
    amount: str = "",
) -> InlineKeyboardMarkup:
    # Prefer self-contained callback so confirm works even if FSM was lost
    payload = f"check:ok:{network_key}:{symbol}:{amount}"
    confirm_data = (
        payload
        if network_key and symbol and amount and len(payload) <= 64
        else "check:confirm"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="confirm",
                    title="Подтвердить",
                    callback_data=confirm_data,
                ),
            ],
            [
                _button(
                    settings,
                    text_key="cancel",
                    title="Отмена",
                    callback_data="menu:checks",
                ),
            ],
        ]
    )


def history_kb(settings: Settings, page: int, has_more: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            _button(
                settings,
                text_key="back",
                title="Назад",
                callback_data=f"history:{page - 1}",
            )
        )
    if has_more:
        nav.append(
            _button(
                settings,
                text_key="next",
                title="Ещё",
                callback_data=f"history:{page + 1}",
            )
        )
    if nav:
        rows.append(nav)
    rows.append([_button(settings, text_key="back", title="В меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def explorer_kb(settings: Settings, url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(settings, text_key="explorer", title="Открыть в обозревателе", url=url)],
            [_button(settings, text_key="back", title="⬅️ Назад", callback_data="menu:home")],
            [_button(settings, text_key="wallet", title="🏠 Главное меню", callback_data="menu:home")],
        ]
    )

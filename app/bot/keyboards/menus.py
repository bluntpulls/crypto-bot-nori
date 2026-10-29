from __future__ import annotations

from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.bot.branding import (
    ASSET_EMOJI,
    asset_emoji_id,
    btn,
    custom_emoji_id,
    network_emoji_id,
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
    if emoji_id and (callback_data or web_app or copy_text or url or switch_inline_query is not None):
        kwargs["icon_custom_emoji_id"] = emoji_id
    return InlineKeyboardButton(**kwargs)


def _asset_button(settings: Settings, symbol: str, callback_data: str) -> InlineKeyboardButton:
    emoji_id = asset_emoji_id(settings, symbol)
    text = symbol if emoji_id else f"{ASSET_EMOJI.get(symbol.upper(), '💠')}  {symbol}"
    kwargs: dict = {"text": text, "callback_data": callback_data}
    if emoji_id:
        kwargs["icon_custom_emoji_id"] = emoji_id
    return InlineKeyboardButton(**kwargs)


def _network_button(
    settings: Settings, network_key: str, network_name: str, callback_data: str
) -> InlineKeyboardButton:
    emoji_id = network_emoji_id(settings, network_key)
    text = network_name if emoji_id else f"·  {network_name}"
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


def collect_symbols(networks: list) -> list[str]:
    priority = {"USDT": 0, "USDC": 1, "SOL": 2, "ETH": 3, "BNB": 4, "MATIC": 5, "POL": 5}
    found: dict[str, str] = {}
    for network in networks:
        for token in _active_tokens(network):
            found[token.symbol.upper()] = token.symbol
    return sorted(found.values(), key=lambda s: (priority.get(s.upper(), 50), s.upper()))


def networks_with_symbol(networks: list, symbol: str) -> list:
    sym = symbol.upper()
    matched = []
    for network in networks:
        if any(t.symbol.upper() == sym for t in _active_tokens(network)):
            matched.append(network)
    return sorted(matched, key=lambda n: 0 if n.key == "solana" else 1)


def main_menu_kb(settings: Settings, *, hide_balance: bool = False) -> InlineKeyboardMarkup:
    """CryptoBot-style home: Receive / Send / Checks, then app + utils."""
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(settings, text_key="deposit", title="Получить", callback_data="menu:receive"),
        _button(settings, text_key="withdraw", title="Отправить", callback_data="menu:send"),
    )
    builder.row(
        _button(settings, text_key="checks", title="Чеки", callback_data="menu:checks"),
    )
    if settings.miniapp_url:
        builder.row(
            _button(
                settings,
                text_key="open_app",
                title="Открыть приложение",
                web_app=settings.miniapp_url,
            )
        )
    builder.row(
        _button(
            settings,
            text_key="privacy_show" if hide_balance else "privacy",
            title="Показать" if hide_balance else "Скрыть",
            callback_data="prefs:privacy",
        ),
        _button(settings, text_key="refresh", title="Обновить", callback_data="menu:home"),
        _button(settings, text_key="settings", title="Ещё", callback_data="menu:more"),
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
                [_button(settings, text_key="next", title="Далее", callback_data=f"onboard:{step + 1}")],
                [_button(settings, text_key="skip", title="Пропустить", callback_data="onboard:done")],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(settings, text_key="open_app", title="Открыть NoriX", callback_data="onboard:done")]
        ]
    )


def more_kb(settings: Settings) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(settings, text_key="assets", title="Активы", callback_data="menu:balances"),
        _button(settings, text_key="addresses", title="Адреса", callback_data="menu:addresses"),
    )
    builder.row(
        _button(settings, text_key="history", title="История", callback_data="menu:history"),
        _button(
            settings,
            text_key="magic",
            title="USDT · Solana",
            callback_data="receive:asset:solana:USDT",
        ),
    )
    builder.row(
        _button(settings, text_key="invite", title="Пригласить", callback_data="menu:invite"),
        _button(settings, text_key="filter_zero", title="Нули", callback_data="prefs:zeros"),
    )
    builder.row(
        _button(settings, text_key="privacy", title="Скрыть баланс", callback_data="prefs:privacy"),
        _button(settings, text_key="settings", title="Настройки", callback_data="menu:settings"),
    )
    builder.row(
        _button(settings, text_key="check", title="Помощь", callback_data="menu:help"),
        _button(settings, text_key="exchange", title="Обмен · скоро", callback_data="menu:exchange"),
    )
    if settings.miniapp_url:
        builder.row(
            _button(settings, text_key="open_app", title="Открыть приложение", web_app=settings.miniapp_url)
        )
    builder.row(_button(settings, text_key="back", title="Назад", callback_data="menu:home"))
    return builder.as_markup()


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
    pwd = "✓ пароль" if data.get("password") else "Пароль"
    user = f"✓ @{data['allowed_username']}" if data.get("allowed_username") else "Только @user"
    multi = f"✓ ×{data.get('max_activations', 1)}" if int(data.get("max_activations") or 1) > 1 else "Мульти-чек"
    exp = "✓ срок" if data.get("expires_hours") else "Срок жизни"
    note = "✓ описание" if data.get("note") else "Описание"
    chat = "✓ канал" if data.get("required_chat_id") else "Канал"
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
                _button(settings, text_key="assets", title="Своя", callback_data="check:amt:custom"),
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


def collect_check_assets(networks: list) -> list[tuple[str, str, str]]:
    """One entry per symbol with preferred network (CryptoBot-style: no extra network step).

    Returns list of (symbol, network_key, network_name).
    Preference: solana for stables / SOL; else native-ish order.
    """
    preferred_net = {
        "USDT": "solana",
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
            sym = token.symbol.upper()
            by_symbol.setdefault(sym, []).append(network)

    out: list[tuple[str, str, str]] = []
    priority = {"USDT": 0, "USDC": 1, "SOL": 2, "ETH": 3, "BNB": 4, "MATIC": 5, "POL": 5}
    for sym in sorted(by_symbol.keys(), key=lambda s: (priority.get(s, 50), s)):
        nets = by_symbol[sym]
        want = preferred_net.get(sym)
        chosen = None
        if want:
            for n in nets:
                if n.key == want:
                    chosen = n
                    break
        if chosen is None:
            # prefer solana if present, else first
            for n in nets:
                if n.key == "solana":
                    chosen = n
                    break
            if chosen is None:
                chosen = nets[0]
        out.append((sym, chosen.key, chosen.name))
    return out


def check_assets_kb(settings: Settings, pairs: list[tuple[str, str, str]]) -> InlineKeyboardMarkup:
    """Single-tap asset pick for checks — label is just the coin (USDT, SOL)."""
    builder = InlineKeyboardBuilder()
    row: list[InlineKeyboardButton] = []
    for symbol, network_key, _name in pairs:
        emoji_id = asset_emoji_id(settings, symbol)
        text = symbol if emoji_id else f"{ASSET_EMOJI.get(symbol.upper(), '💠')}  {symbol}"
        kwargs: dict = {"text": text, "callback_data": f"check:pick:{network_key}:{symbol}"}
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
            label = f"✏️ {amt} {check.asset_symbol} · ×{rem}"
        else:
            label = f"{amt} {check.asset_symbol} · {check.status.value}"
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


def check_edit_restrictions_kb(settings: Settings, data: dict, code: str) -> InlineKeyboardMarkup:
    pwd = "✓ пароль" if data.get("password") else "Пароль"
    user = f"✓ @{data['allowed_username']}" if data.get("allowed_username") else "Только @user"
    multi = f"✓ ×{data.get('max_activations', 1)}" if int(data.get("max_activations") or 1) > 1 else "Мульти-чек"
    exp = "✓ срок" if data.get("expires_hours") else "Срок жизни"
    note = "✓ описание" if data.get("note") else "Описание"
    chat = "✓ канал" if data.get("required_chat_id") else "Канал"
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
    return InlineKeyboardMarkup(
        inline_keyboard=[[_button(settings, text_key="back", title="Назад", callback_data=target)]]
    )


def assets_pick_kb(settings: Settings, symbols: list[str], prefix: str) -> InlineKeyboardMarkup:
    """Step 1: choose asset (USDT, SOL, …)."""
    builder = InlineKeyboardBuilder()
    row: list[InlineKeyboardButton] = []
    for symbol in symbols:
        row.append(_asset_button(settings, symbol, f"{prefix}:sym:{symbol}"))
        if len(row) == 2:
            builder.row(*row)
            row = []
    if row:
        builder.row(*row)
    if prefix == "invoice":
        back = "menu:invoices"
    elif prefix == "check":
        back = "menu:checks"
    else:
        back = "menu:home"
    builder.row(_button(settings, text_key="back", title="Назад", callback_data=back))
    return builder.as_markup()


def networks_for_asset_kb(
    settings: Settings,
    networks: list,
    prefix: str,
    symbol: str,
) -> InlineKeyboardMarkup:
    """Step 2: choose network for a picked asset."""
    builder = InlineKeyboardBuilder()
    for network in networks:
        builder.row(
            _network_button(
                settings,
                network.key,
                network.name,
                f"{prefix}:asset:{network.key}:{symbol}",
            )
        )
    builder.row(
        _button(settings, text_key="back", title="Назад", callback_data=f"{prefix}:start")
    )
    return builder.as_markup()


def networks_kb(settings: Settings, networks: list, prefix: str) -> InlineKeyboardMarkup:
    """Legacy network-first keyboard (kept for addresses / rare paths)."""
    builder = InlineKeyboardBuilder()
    ordered = sorted(networks, key=lambda n: 0 if n.key == "solana" else 1)
    for network in ordered:
        builder.row(
            _network_button(
                settings,
                network.key,
                network.name,
                f"{prefix}:net:{network.key}",
            )
        )
    back = "menu:checks" if prefix == "check" else "menu:home"
    builder.row(_button(settings, text_key="back", title="Назад", callback_data=back))
    return builder.as_markup()


def assets_kb(settings: Settings, tokens: list, prefix: str, network_key: str) -> InlineKeyboardMarkup:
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
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            _button(settings, text_key="copy", title="Копировать", copy_text=address),
            _button(
                settings,
                text_key="qr",
                title="QR",
                callback_data=f"receive:qr:{network_key}:{symbol}",
            ),
        ],
        [
            _button(
                settings,
                text_key="wallet",
                title="Кошельки",
                callback_data="menu:addresses",
            )
        ],
    ]
    if settings.miniapp_url:
        rows.append(
            [_button(settings, text_key="open_app", title="Открыть кошелёк", web_app=settings.miniapp_url)]
        )
    rows.append(
        [_button(settings, text_key="back", title="Назад", callback_data=f"receive:sym:{symbol}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def send_recipient_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button(
                    settings,
                    text_key="invite",
                    title="Telegram @",
                    callback_data="send:to:user",
                )
            ],
            [
                _button(
                    settings,
                    text_key="address",
                    title="Адрес кошелька",
                    callback_data="send:to:address",
                )
            ],
            [_button(settings, text_key="back", title="Назад", callback_data="send:start")],
        ]
    )


def confirm_send_kb(settings: Settings) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(settings, text_key="confirm", title="Подтвердить", callback_data="send:confirm")],
            [_button(settings, text_key="cancel", title="Отмена", callback_data="send:cancel")],
        ]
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
    confirm_data = payload if network_key and symbol and amount and len(payload) <= 64 else "check:confirm"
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
            [_button(settings, text_key="explorer", title="Explorer", url=url)],
            [_button(settings, text_key="back", title="Назад", callback_data="menu:home")],
        ]
    )

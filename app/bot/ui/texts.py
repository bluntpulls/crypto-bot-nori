"""NoriX screens — CryptoBot punch + xRocket wallet clarity."""

from __future__ import annotations

from decimal import Decimal

from app.bot.branding import asset_mark, marks, network_label, network_mark
from app.core.config import Settings
from app.services.balance_service import BalanceLine


def format_money(amount: Decimal) -> str:
    q = amount.quantize(Decimal("0.01"))
    return f"{q:,.2f}".replace(",", " ")


def format_amount(amount: Decimal) -> str:
    text = format(amount.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def onboarding_welcome(settings: Settings) -> str:
    """CryptoBot-style first screen caption under the hero photo."""
    m = marks(settings)
    features = "всем возможностям"
    bot = (settings.bot_username or "bot").lstrip("@")
    link = f"https://t.me/{bot}"
    return (
        f"{m.wallet} <b>Добро пожаловать в NoriX</b>\n\n"
        "Кошелёк успешно создан. Завершите настройку аккаунта, "
        f"чтобы получить доступ ко <a href=\"{link}\">{features}</a> сервиса."
    )


def onboarding_slide(settings: Settings, step: int) -> str:
    m = marks(settings)
    slides = {
        1: (
            f"{m.wallet} <b>Твой кошелёк готов</b>\n\n"
            "Баланс всегда под рукой.\n"
            "Получай, отправляй и делись чеками — прямо в Telegram."
        ),
        2: (
            f"{m.deposit} <b>Получить и отправить</b>\n\n"
            f"Адрес и QR на карточке за один тап.\n"
            f"Быстрый путь: {m.usdt} <b>USDT</b> · "
            f"{network_mark(settings, 'solana')} <b>Solana</b>."
        ),
        3: (
            f"{m.checks} <b>Чеки как подарок</b>\n\n"
            "Создай чек на любую сумму и отправь другу фото-карточкой.\n"
            "Он жмёт «Получить» — монеты сразу на балансе.\n"
            "Не забрали? Отмени — резерв вернётся."
        ),
    }
    return slides.get(step, slides[1])


def wallet_home(
    settings: Settings,
    *,
    total_usd: Decimal,
    lines: list[BalanceLine],
    evm_address: str,
    sol_address: str,
    pending_count: int = 0,
    hide_balance: bool = False,
    hide_zero: bool = True,
    tip: str | None = None,
    recent_line: str | None = None,
    with_banner: bool = False,
) -> str:
    """CryptoBot-style assets caption (big $ lives on photo when with_banner)."""
    m = marks(settings)
    total_view = "••••••" if hide_balance else f"${format_money(total_usd)}"
    # CryptoBot-like caption: title + asset rows (big $ is on the photo)
    rows = [f"{m.wallet} <b>Кошелёк</b>", ""]
    if not with_banner:
        rows.extend([f"<b>{total_view}</b>", "<i>доступно</i>", ""])

    priority = {"USDT": 0, "USDC": 1, "SOL": 2, "ETH": 3, "BNB": 4, "MATIC": 5, "POL": 5}
    ranked = sorted(
        lines,
        key=lambda line: (
            0 if line.amount > 0 else 1,
            priority.get(line.symbol, 50),
            line.network_key,
        ),
    )
    shown = 0
    non_zero = 0
    for line in ranked:
        if hide_zero and line.amount == 0:
            continue
        if shown >= 6:
            break
        if line.amount > 0:
            non_zero += 1
        am = asset_mark(settings, line.symbol)
        if hide_balance:
            amount_s, usd = "••••", ""
        else:
            amount_s = format_amount(line.amount)
            usd = (
                f" · ${format_money(line.usd)}"
                if line.usd is not None and line.amount > 0
                else ""
            )
        rows.append(
            f"{am} <b>{amount_s}</b> {line.symbol}{usd}\n"
            f"    <i>{network_mark(settings, line.network_key)} {line.network_name}</i>"
        )
        shown += 1

    if non_zero == 0 and not hide_balance:
        rows.append("")
        rows.append(f"{m.deposit} Кошелёк пуст — нажми <b>Получить</b>")

    if pending_count:
        rows.append("")
        rows.append(f"{m.wait} В обработке: <b>{pending_count}</b>")

    if recent_line:
        rows.append("")
        rows.append(recent_line)

    if tip:
        rows.append("")
        rows.append(tip)

    if sol_address and not hide_balance:
        short = f"{sol_address[:4]}…{sol_address[-4:]}"
        rows.append("")
        rows.append(f"{network_mark(settings, 'solana')} Solana · <code>{short}</code>")

    return "\n".join(rows).rstrip()


def smart_tip(*, total_usd: Decimal, has_usdt: bool, pending: int) -> str | None:
    if pending:
        return None
    if total_usd <= 0:
        return None
    if not has_usdt and total_usd < Decimal("5"):
        return "Совет: держи USDT на Solana — дешёвые чеки и переводы."
    return None


def receive_card(
    settings: Settings,
    *,
    network_key: str,
    network_name: str,
    symbol: str,
    address: str,
    contract: str | None = None,
    min_amount: str = "0.1",
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    nm = network_mark(settings, network_key)
    contract_line = ""
    if contract:
        short = f"{contract[:6]}…{contract[-6:]}" if len(contract) > 14 else contract
        contract_line = f"\nКонтракт · <code>{short}</code>"

    return (
        f"{m.deposit} <b>Получить {symbol}</b>\n\n"
        f"{am} <b>{symbol}</b>  ·  {nm} <b>{network_name}</b>\n\n"
        f"<code>{address}</code>\n\n"
        f"Мин. сумма · {am} <b>{min_amount} {symbol}</b>"
        f"{contract_line}\n\n"
        f"<blockquote>{m.warn} Только {am} <b>{symbol}</b> и только сеть "
        f"{nm} <b>{network_name}</b> — иначе средства потеряются.</blockquote>"
    )


def deposit_prompt(settings: Settings, body: str) -> str:
    m = marks(settings)
    return f"{m.deposit} <b>Получить</b>\n\n{body}"


def pick_asset_prompt(settings: Settings, *, action: str) -> str:
    m = marks(settings)
    icon = m.deposit if action == "deposit" else m.withdraw if action == "withdraw" else m.checks
    titles = {
        "deposit": "Получить",
        "withdraw": "Отправить",
        "check": "Создать чек",
    }
    return f"{icon} <b>{titles.get(action, action)}</b>\n\nВыбери актив:"


def pick_network_prompt(settings: Settings, *, action: str, symbol: str) -> str:
    m = marks(settings)
    icon = m.deposit if action == "deposit" else m.withdraw if action == "withdraw" else m.checks
    titles = {
        "deposit": "Получить",
        "withdraw": "Отправить",
        "check": "Создать чек",
    }
    am = asset_mark(settings, symbol)
    return (
        f"{icon} <b>{titles.get(action, action)}</b>\n\n"
        f"{am} <b>{symbol}</b>\n\n"
        "Выбери сеть:"
    )


def send_prompt(settings: Settings, title: str, body: str) -> str:
    m = marks(settings)
    return f"{m.withdraw} <b>{title}</b>\n\n{body}"


def send_confirm_text(
    settings: Settings,
    *,
    dest: str,
    amount: str,
    symbol: str,
    network_key: str,
    network_name: str,
    fee_native: str,
    fee_symbol: str,
    platform_fee: str | None = None,
    platform_fee_usd: str | None = None,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    lines = [
        f"{m.withdraw} <b>Подтверждение</b>\n",
        f"Кому\n{dest}\n",
        f"Сумма\n{am} <b>{amount} {symbol}</b>\n",
        f"Сеть\n{network_label(settings, network_key, network_name)}\n",
    ]
    if platform_fee and Decimal(str(platform_fee or 0)) > 0:
        usd = f" (${platform_fee_usd})" if platform_fee_usd else ""
        lines.append(f"Комиссия сервиса\n<b>{platform_fee} {symbol}</b>{usd}\n")
    if fee_symbol and fee_symbol != "—":
        lines.append(f"Сеть / газ\n~{fee_native} {fee_symbol}")
    elif not platform_fee or Decimal(str(platform_fee or 0)) <= 0:
        lines.append(f"Комиссия\n~{fee_native} {fee_symbol}")
    return "\n".join(lines)


def send_success_text(
    settings: Settings,
    *,
    dest: str,
    amount: str,
    symbol: str,
    tx_hash: str,
) -> str:
    m = marks(settings)
    return (
        f"{m.ok} <b>Отправлено</b>\n\n"
        f"Кому · {dest}\n"
        f"Сумма · <b>{amount} {symbol}</b>\n\n"
        f"TX\n<code>{tx_hash}</code>"
    )


def send_incoming_text(
    settings: Settings,
    *,
    amount: str,
    symbol: str,
    from_label: str,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    return (
        f"{m.ok} <b>Зачислено</b>\n\n"
        f"{am} <b>{amount} {symbol}</b>\n"
        f"от {from_label}"
    )


def balances_text(settings: Settings, total: Decimal, lines: list[BalanceLine]) -> str:
    m = marks(settings)
    chunks = [f"{m.assets} <b>Активы</b>\n", f"Итого · <b>${format_money(total)}</b>\n"]
    shown = False
    for line in lines:
        if line.amount == 0:
            continue
        shown = True
        am = asset_mark(settings, line.symbol)
        usd = f" · ${format_money(line.usd)}" if line.usd is not None else ""
        chunks.append(
            f"{am} <b>{format_amount(line.amount)}</b> {line.symbol}{usd}\n"
            f"<i>{network_label(settings, line.network_key, line.network_name)}</i>\n"
        )
    if not shown:
        chunks.append("Пока пусто — получи монеты на кошелёк.")
    return "\n".join(chunks)


def addresses_text(settings: Settings, pairs: list[tuple[str, str, str]]) -> str:
    m = marks(settings)
    rows = [f"{m.address} <b>Мои адреса</b>\n"]
    for key, name, address in pairs:
        rows.append(f"{network_label(settings, key, name)}\n<code>{address}</code>\n")
    return "\n".join(rows)


def history_header(settings: Settings) -> str:
    return f"{marks(settings).history} <b>История</b>"


def history_empty(settings: Settings) -> str:
    m = marks(settings)
    return f"{m.history} <b>История</b>\n\nПока пусто."


def settings_text(settings: Settings, *, hide_balance: bool, hide_zero: bool) -> str:
    m = marks(settings)
    return (
        f"{m.settings} <b>Настройки</b>\n\n"
        f"Сеть · <b>{'Mainnet' if not settings.is_testnet else 'Testnet'}</b>\n"
        f"Скрыть баланс · <b>{'да' if hide_balance else 'нет'}</b>\n"
        f"Скрыть нули · <b>{'да' if hide_zero else 'нет'}</b>\n"
        f"Лимит / день · <b>${settings.withdrawal_daily_limit:g}</b>\n"
        f"Лимит / перевод · <b>${settings.withdrawal_per_tx_limit:g}</b>"
    )


def help_text(settings: Settings) -> str:
    m = marks(settings)
    return (
        f"{m.check} <b>Помощь</b>\n\n"
        f"{m.deposit} <b>Получить</b> — адрес и QR под актив\n"
        f"{m.withdraw} <b>Отправить</b> — @username или ончейн\n"
        f"{m.checks} <b>Чеки</b> — подарок по ссылке, отмена в один тап\n"
        f"{m.open_app} <b>Mini App</b> — полный интерфейс\n\n"
        "Команды: /wallet · /checks · /help"
    )


def more_text(settings: Settings) -> str:
    m = marks(settings)
    return (
        f"{m.settings} <b>Ещё</b>\n\n"
        f"{m.assets} Активы и адреса\n"
        f"{m.history} История операций\n"
        f"{m.invite} Пригласить друзей\n"
        f"{m.privacy} Приватность и лимиты"
    )


def exchange_soon(settings: Settings) -> str:
    m = marks(settings)
    return (
        f"{m.exchange} <b>Обмен</b>\n\n"
        "Скоро.\n"
        "Сейчас: получить · отправить · чеки."
    )


def checks_hub(settings: Settings) -> str:
    m = marks(settings)
    return (
        f"{m.checks} <b>Чеки</b>\n\n"
        "Создай чек — отправь ссылку или карточку другу.\n"
        "Пока активен — сумма в резерве. Отмена вернёт баланс.\n\n"
        "Мои чеки — открыть, изменить сумму / ограничения или удалить."
    )


def check_amount_prompt(
    settings: Settings,
    *,
    symbol: str,
    network_key: str,
    network_name: str,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    nm = network_mark(settings, network_key)
    return (
        f"{m.checks} <b>Сумма чека</b>\n\n"
        f"{am} <b>{symbol}</b>  ·  {nm} <b>{network_name}</b>\n\n"
        "Выбери или введи свою:"
    )


def check_confirm_prompt(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
    network_key: str,
    network_name: str,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    nm = network_mark(settings, network_key)
    return (
        f"{m.checks} <b>Ограничения чека</b>\n\n"
        f"{am} <b>{format_amount(amount)} {symbol}</b>\n"
        f"{nm} {network_name}"
    )


def check_restrictions_summary(data: dict) -> str:
    bits = []
    if data.get("password"):
        bits.append("пароль")
    if data.get("allowed_username"):
        bits.append(f"@{data['allowed_username']}")
    max_a = int(data.get("max_activations") or 1)
    if max_a > 1:
        bits.append(f"×{max_a}")
    if data.get("expires_hours"):
        bits.append(f"{data['expires_hours']}ч")
    if data.get("required_chat_id"):
        bits.append("канал")
    if data.get("note"):
        bits.append("описание")
    return (" · ".join(bits)) if bits else "без ограничений"


def format_check_usd(amount: Decimal) -> str:
    """xRocket-style USD in caption: `1 000.0`."""
    q = amount.quantize(Decimal("0.1"))
    whole = int(q)
    frac = int((q - whole) * 10)
    whole_s = f"{whole:,}".replace(",", " ")
    return f"{whole_s}.{frac}"


def check_via_line(bot_username: str) -> str:
    """Telegram-RU «с помощью @bot» (native via when inline; caption fallback otherwise)."""
    bot = (bot_username or "bot").lstrip("@")
    return f"с помощью @{bot}"


def check_rocket_caption(*, amount: Decimal, symbol: str) -> str:
    """Shared check caption: `🚀 Чек на 1000 USDT (1 000.0$)`."""
    amt = format_amount(amount)
    usd = format_check_usd(amount)
    return f"🚀 Чек на <b>{amt} {symbol}</b> ({usd}$)"


def check_created(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
    network_name: str,
    network_key: str,
    code: str,
    link: str,
    bot_username: str | None = None,
) -> str:
    del link  # deep link still passed by callers; caption is xRocket-style
    am = asset_mark(settings, symbol)
    nm = network_mark(settings, network_key)
    amt = format_amount(amount)
    bot = (bot_username or settings.bot_username or "bot").lstrip("@")
    return (
        f"{check_via_line(bot)}\n"
        f"{check_rocket_caption(amount=amount, symbol=symbol)}\n\n"
        f"{am} Готов — отправь другу\n"
        f"{nm} {network_name}\n"
        f"Код · <code>{code}</code>\n\n"
        f"Он нажмёт «Получить {amt} {symbol}» — сумма сразу на балансе."
    )


def check_share_text(*, amount: str, symbol: str, link: str, settings: Settings | None = None) -> str:
    return (
        f"🎁 Тебе чек NoriX на {amount} {symbol}\n\n"
        f"Открой ссылку и нажми «Активировать»:\n"
        f"{link}"
    )


def check_preview(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
    network_name: str,
    network_key: str,
    code: str,
    bot_username: str | None = None,
) -> str:
    del network_name, network_key, code
    bot = (bot_username or settings.bot_username or "bot").lstrip("@")
    return (
        f"{check_via_line(bot)}\n"
        f"{check_rocket_caption(amount=amount, symbol=symbol)}"
    )


def check_card_caption(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
    for_receiver: bool = False,
    bot_username: str | None = None,
    include_via: bool = False,
) -> str:
    """Inline/share caption — xRocket pattern. Via is native on inline; optional in caption."""
    del settings, for_receiver
    line = check_rocket_caption(amount=amount, symbol=symbol)
    if include_via:
        bot = (bot_username or "bot").lstrip("@")
        return f"{check_via_line(bot)}\n{line}"
    return line


def check_claimed(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    return (
        f"{m.ok} <b>Получено</b>\n\n"
        f"{am} <b>{format_amount(amount)} {symbol}</b>\n"
        "Уже на балансе NoriX."
    )


def invite_text(settings: Settings, bot_username: str) -> str:
    m = marks(settings)
    return (
        f"{m.invite} <b>Пригласить в NoriX</b>\n\n"
        "Крипто-кошелёк в Telegram: баланс, чеки, переводы.\n\n"
        f"<code>https://t.me/{bot_username}?start=norix</code>"
    )


def invoices_hub(settings: Settings) -> str:
    m = marks(settings)
    return (
        f"{m.exchange} <b>Счета</b>\n\n"
        "Создай счёт — отправь ссылку.\n"
        "Плательщик в NoriX оплатит мгновенно с баланса."
    )


def invoice_amount_prompt(
    settings: Settings,
    *,
    symbol: str,
    network_key: str,
    network_name: str,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    nm = network_mark(settings, network_key)
    return (
        f"{m.exchange} <b>Сумма счёта</b>\n\n"
        f"{am} <b>{symbol}</b>  ·  {nm} <b>{network_name}</b>\n\n"
        "Введи сумму:"
    )


def invoice_created(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
    network_name: str,
    code: str,
    link: str,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    return (
        f"{m.ok} <b>Счёт готов</b>\n\n"
        f"{am} <b>{format_amount(amount)} {symbol}</b>\n"
        f"{network_name}\n"
        f"Код · <code>{code}</code>\n\n"
        f"<code>{link}</code>"
    )


def invoice_preview(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
    network_name: str,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    return (
        f"{m.exchange} <b>Счёт на {format_amount(amount)} {symbol}</b>\n"
        f"{am} {symbol}  ·  {network_name}\n\n"
        "Нажми «Оплатить», чтобы перевести с баланса NoriX."
    )

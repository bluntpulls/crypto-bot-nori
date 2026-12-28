"""NORI wallet screens with a consistent premium Telegram UI."""

from __future__ import annotations

from decimal import Decimal
from html import escape

from app.bot.branding import asset_mark, marks, network_label
from app.bot.ui.registry import emoji_markup, emoji_unicode, network_display_name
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


def format_code_lines(value: str) -> str:
    if not value:
        return "<code>—</code>"
    return f"<code>{escape(value)}</code>"


def onboarding_welcome(settings: Settings) -> str:
    """First screen caption under the wallet welcome card."""
    m = marks(settings)
    bot = (settings.bot_username or "bot").lstrip("@")
    mode = (
        "Сейчас включена тестовая среда: средства не имеют реальной стоимости."
        if settings.is_testnet
        else "Сейчас включена основная сеть: переводы используют реальные активы."
    )
    return (
        f"{m.brand} <b>Кошелёк NØRI</b>\n\n"
        "Личный кошелёк в Telegram: балансы, получение, отправка и чеки.\n\n"
        "<b>С чего начать</b>\n"
        "1. Создайте или выберите кошелёк.\n"
        "2. Задайте PIN из 4 цифр в разделе «Безопасность».\n"
        "3. Откройте «Получить», скопируйте адрес и проверьте сеть.\n\n"
        f"{mode}\n\n"
        f"<i>@{escape(bot)}</i>"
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
            f"{network_label(settings, 'solana', 'Solana', is_testnet=settings.is_testnet)}."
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
    wallet_name: str | None = None,
) -> str:
    """CryptoBot-style assets caption (big $ lives on photo when with_banner)."""
    m = marks(settings)
    total_view = "••••••" if hide_balance else f"${format_money(total_usd)}"
    # CryptoBot-like caption: title + asset rows (big $ is on the photo)
    wallet_title = f"{m.brand} <b>Кошелёк NØRI</b>"
    if wallet_name:
        wallet_title += f"\n<i>{m.wallet} {escape(wallet_name)}</i>"
    rows = [wallet_title, ""]
    if settings.is_testnet:
        rows.append("<i>Тестовая среда · активы не имеют реальной стоимости</i>")
        rows.append("")
    rows.append(
        "<i>Ниже показаны остатки в сети. В кошелёк NØRI они попадают после зачисления депозита.</i>"
    )
    rows.append("")
    if not with_banner:
        rows.extend([f"<b>{total_view}</b>", "<i>зачислено в NORI</i>", ""])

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
                f"{am} <b>{amount_s}</b> {escape(line.symbol)}{usd}\n"
            f"    <i>{network_label(settings, line.network_key, line.network_name)}</i>"
        )
        shown += 1

    if non_zero == 0 and not hide_balance:
        rows.append("")
        rows.append(
            f"{m.deposit} В сети пока пусто — нажмите <b>Получить</b> и пополните кошелёк."
        )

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
        rows.append("")
        rows.append(
            f"{network_label(settings, 'solana', 'Solana', is_testnet=settings.is_testnet)}"
            f" · {format_code_lines(sol_address)}"
        )

    return "\n".join(rows).rstrip()


def smart_tip(
    settings: Settings,
    *,
    total_usd: Decimal,
    has_usdt: bool,
    pending: int,
) -> str | None:
    if pending:
        return None
    if total_usd <= 0:
        return None
    if not has_usdt and total_usd < Decimal("5"):
        if settings.is_testnet:
            return "Используй только тестовые активы — они не имеют реальной стоимости."
        return "Добавь USDT, чтобы проверить возможности кошелька."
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
    wallet_name: str | None = None,
    balance_text: str | None = None,
    deposit_history_text: str | None = None,
) -> str:
    m = marks(settings)
    safe_symbol = escape(symbol)
    am = asset_mark(settings, symbol)
    display_network = network_display_name(network_key, network_name)
    network = network_label(settings, network_key, network_name)
    contract_line = ""
    if contract:
        short = f"{contract[:6]}…{contract[-6:]}" if len(contract) > 14 else contract
        contract_line = f"\nКонтракт · <code>{escape(short)}</code>"
    wallet_line = (
        f"Кошелёк · <b>{escape(wallet_name)}</b>\n\n" if wallet_name else ""
    )
    balance_line = (
        f"\n\nДоступный баланс · <b>{escape(balance_text)}</b>"
        if balance_text is not None
        else ""
    )
    history_line = (
        f"\n\n<b>История депозитов</b>\n{deposit_history_text}"
        if deposit_history_text is not None
        else ""
    )

    return (
        f"{m.deposit} <b>Адрес для получения</b>\n\n{wallet_line}"
        f"{am} <b>{safe_symbol}</b> · {network}\n\n"
        f"Адрес\n{format_code_lines(address)}\n\n"
        f"Мин. сумма · <b>{escape(min_amount)} {safe_symbol}</b>"
        f"{contract_line}{balance_line}{history_line}\n\n"
        f"{m.warn} Только {safe_symbol} в сети "
        f"<b>{escape(display_network)}</b>.\n"
        "Несовместимый перевод может быть потерян."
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
        "Выберите сеть. Адрес одной сети нельзя использовать в другой:"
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
    destination = escape(dest) if dest.startswith("@") else format_code_lines(dest)
    lines = [
        f"{emoji_markup(settings, 'confirm')} <b>Проверьте перевод</b>\n\n",
        f"Сеть · <b>{network_label(settings, network_key, network_name)}</b>\n",
        f"Токен · {am} <b>{escape(symbol)}</b>\n",
        f"Сумма · <b>{escape(amount)} {escape(symbol)}</b>\n",
        f"Получатель\n{destination}\n",
    ]
    if platform_fee and Decimal(str(platform_fee or 0)) > 0:
        usd = f" (${platform_fee_usd})" if platform_fee_usd else ""
        lines.append(
            f"Комиссия сервиса · <b>{escape(platform_fee)} {escape(symbol)}</b>"
            f"{escape(usd)}\n"
        )
    if fee_symbol and fee_symbol != "—":
        lines.append(
            f"Комиссия сети · ~{escape(fee_native)} {escape(fee_symbol)}"
        )
    elif not platform_fee or Decimal(str(platform_fee or 0)) <= 0:
        lines.append(f"Комиссия · ~{escape(fee_native)} {escape(fee_symbol)}")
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
    destination = escape(dest) if dest.startswith("@") else format_code_lines(dest)
    return (
        f"{m.ok} <b>Отправлено</b>\n\n"
        f"Кому\n{destination}\n\n"
        f"Сумма · <b>{escape(amount)} {escape(symbol)}</b>\n\n"
        f"Хэш транзакции\n{format_code_lines(tx_hash)}"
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
        f"{am} <b>{escape(amount)} {escape(symbol)}</b>\n"
        f"от {escape(from_label)}"
    )


def balances_text(
    settings: Settings,
    total: Decimal,
    lines: list[BalanceLine],
    *,
    wallet_name: str | None = None,
) -> str:
    m = marks(settings)
    title = f"{m.assets} <b>Балансы в сети</b>"
    if wallet_name:
        title += f" · {escape(wallet_name)}"
    chunks = [
        f"{title}\n",
        f"Зачислено в NORI · <b>${format_money(total)}</b>\n",
        "<i>Остатки в сети ниже ещё не зачислены, пока депозит не проведён.</i>\n",
    ]
    shown = False
    for line in lines:
        if line.amount == 0:
            continue
        shown = True
        am = asset_mark(settings, line.symbol)
        usd = f" · ${format_money(line.usd)}" if line.usd is not None else ""
        chunks.append(
            f"{am} <b>{format_amount(line.amount)}</b> {escape(line.symbol)}{usd}\n"
            f"<i>{network_label(settings, line.network_key, line.network_name)}</i>\n"
        )
    if not shown:
        chunks.append("В сети пока пусто. Откройте «Получить», чтобы пополнить кошелёк.")
    return "\n".join(chunks)


def addresses_text(
    settings: Settings,
    pairs: list[tuple[str, str, str]],
    *,
    wallet_name: str | None = None,
) -> str:
    m = marks(settings)
    title = f"{m.address} <b>Мои адреса</b>"
    if wallet_name:
        title += f" · {escape(wallet_name)}"
    rows = [f"{title}\n"]
    for key, name, address in pairs:
        rows.append(
            f"{network_label(settings, key, name)}\n{format_code_lines(address)}\n"
        )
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
        f"Режим сети · <b>{'Тестовая среда' if settings.is_testnet else 'Основная сеть'}</b>\n"
        f"Скрыть баланс · <b>{'да' if hide_balance else 'нет'}</b>\n"
        f"Скрыть нули · <b>{'да' if hide_zero else 'нет'}</b>\n"
        f"Лимит / день · <b>${settings.withdrawal_daily_limit:g}</b>\n"
        f"Лимит / перевод · <b>${settings.withdrawal_per_tx_limit:g}</b>"
    )


def help_text(settings: Settings) -> str:
    m = marks(settings)
    miniapp_line = (
        f"{m.open_app} Мини-приложение открывает полный интерфейс кошелька.\n"
        if settings.miniapp_url
        else ""
    )
    network_note = (
        "Сейчас бот работает в тестовой среде."
        if settings.is_testnet
        else "Сейчас бот работает в основной сети."
    )
    return (
        f"{m.brand} <b>Помощь NØRI</b>\n\n"
        f"{network_note}\n"
        "Выберите тему ниже или прочитайте короткие ответы.\n\n"
        f"{m.deposit} <b>Как пополнить</b>\n"
        "Откройте «Получить», выберите токен и сеть, скопируйте адрес. "
        "Отправляйте только этот токен в этой сети. Другая сеть может привести к потере средств.\n\n"
        f"{m.withdraw} <b>Переводы и комиссия сети</b>\n"
        "Для отправки нужен сам токен и немного монеты сети на комиссию: "
        "ETH, BNB, POL, SOL или TRX. Если комиссии не хватает, сначала пополните эту монету.\n\n"
        f"{m.checks} <b>Чеки</b>\n"
        "Чек резервирует сумму. Друг открывает ссылку и нажимает «Получить». "
        "Пароль защищает чек. Пока чек активен, его можно отменить — резерв вернётся.\n\n"
        f"{m.settings} <b>PIN</b>\n"
        "PIN из 4 цифр подтверждает отправку и чеки. "
        "После 5 ошибок ввод блокируется на 15 минут. Сообщение с PIN удаляется из чата.\n\n"
        f"{miniapp_line}"
        "Команды: /start · /help"
    )


def help_topic_text(settings: Settings, topic: str) -> str:
    topics = {
        "deposit": (
            "<b>Как безопасно пополнить</b>\n\n"
            "1. Откройте «Получить».\n"
            "2. Выберите токен и сеть.\n"
            "3. Скопируйте адрес или покажите QR.\n"
            "4. В кошельке отправителя выберите ту же сеть.\n\n"
            "USDT в сети TRON — это TRC-20. USDT в Ethereum, Arbitrum, Base, "
            "BNB Smart Chain или Polygon — это ERC-20. Solana использует свой адрес.\n"
            "Если сеть не совпадает, перевод может быть потерян."
        ),
        "fees": (
            "<b>Переводы и комиссия сети</b>\n\n"
            "Сумма уходит получателю, а комиссию сети платит отправитель.\n"
            "• Ethereum, Arbitrum и Base — ETH\n"
            "• BNB Smart Chain — BNB\n"
            "• Polygon — POL\n"
            "• Solana — SOL\n"
            "• TRON — TRX\n\n"
            "Перед подтверждением бот показывает сеть, токен, сумму, получателя, комиссию и итог. "
            "Без PIN перевод не отправится."
        ),
        "checks": (
            "<b>Как работают чеки</b>\n\n"
            "Создайте чек, при желании задайте пароль и отправьте ссылку.\n"
            "Получатель открывает чек и нажимает «Получить».\n"
            "Пароль вводится в чат и сразу удаляется.\n"
            "Пока чек не получен, создатель может его отменить — сумма вернётся на баланс."
        ),
        "pin": (
            "<b>PIN и безопасность</b>\n\n"
            "PIN состоит ровно из 4 цифр.\n"
            "Он нужен перед подтверждением отправки и чека.\n"
            "После 5 неверных попыток ввод блокируется на 15 минут.\n"
            "Никому не сообщайте PIN, пароль чека и seed-фразу. "
            "NØRI никогда не просит прислать секретный ключ в чат."
        ),
    }
    body = topics.get(topic)
    if body is None:
        return help_text(settings)
    return f"{marks(settings).brand} {body}"


def user_facing_error(exc: Exception | str) -> str:
    text = str(exc).strip()
    lowered = text.casefold()
    if "insufficient" in lowered and ("gas" in lowered or "native" in lowered or "fee" in lowered):
        return (
            "Не хватает монеты сети на комиссию. "
            "Пополните ETH, BNB, POL, SOL или TRX в той же сети и повторите."
        )
    if "insufficient" in lowered or "недостаточно" in lowered:
        return "Недостаточно средств на выбранном кошельке. Проверьте баланс и сумму."
    if "invalid address" in lowered or "некорректный адрес" in lowered or "address" in lowered and "invalid" in lowered:
        return "Адрес не подходит для выбранной сети. Проверьте сеть и вставьте адрес ещё раз."
    if "pin" in lowered and ("lock" in lowered or "блок" in lowered):
        return "PIN временно заблокирован после нескольких ошибок. Подождите 15 минут."
    if text and all(ord(char) < 128 for char in text) and any(char.isalpha() for char in text):
        return "Не получилось выполнить действие. Проверьте данные и попробуйте ещё раз."
    return text or "Не получилось выполнить действие. Попробуйте ещё раз."


def more_text(settings: Settings) -> str:
    m = marks(settings)
    return (
        f"{emoji_markup(settings, 'more')} <b>Дополнительно</b>\n\n"
        f"{m.address} Адресная книга\n"
        f"{m.wallet} Адреса кошельков\n"
        f"{m.checks} Чеки и счета\n"
        f"{m.settings} Настройки и приватность\n"
        f"{emoji_markup(settings, 'help')} Помощь\n"
        f"{m.invite} Пригласить друзей"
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
    return (
        f"{m.checks} <b>Сумма чека</b>\n\n"
        f"{am} <b>{symbol}</b>  ·  {network_label(settings, network_key, network_name)}\n\n"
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
    return (
        f"{m.checks} <b>Ограничения чека</b>\n\n"
        f"{am} <b>{format_amount(amount)} {symbol}</b>\n"
        f"{network_label(settings, network_key, network_name)}"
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
    """Shared check caption."""
    amt = format_amount(amount)
    usd = format_check_usd(amount)
    return f"{emoji_unicode('checks')} <b>Чек на {amt} {symbol}</b> ({usd}$)"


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
    amt = format_amount(amount)
    bot = (bot_username or settings.bot_username or "bot").lstrip("@")
    return (
        f"{check_via_line(bot)}\n"
        f"{check_rocket_caption(amount=amount, symbol=symbol)}\n\n"
        f"{am} Готов — отправь другу\n"
        f"{network_label(settings, network_key, network_name)}\n"
        f"Код · <code>{escape(code)}</code>\n\n"
        f"Он нажмёт «Получить {amt} {symbol}» — сумма сразу на балансе."
    )


def check_share_text(
    *,
    amount: str,
    symbol: str,
    link: str,
    settings: Settings | None = None,
) -> str:
    gift = emoji_markup(settings, "gift") if settings else emoji_unicode("gift")
    return (
        f"{gift} Тебе чек NORI на {amount} {symbol}\n\n"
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


def check_claim_status(
    settings: Settings,
    *,
    amount: Decimal,
    symbol: str,
    status: str,
) -> str:
    m = marks(settings)
    am = asset_mark(settings, symbol)
    amount_text = f"{am} <b>{format_amount(amount)} {escape(symbol)}</b>"
    messages = {
        "pending_review": (
            f"{m.wait} <b>Заявка отправлена</b>\n\n{amount_text}\n"
            "Ожидает проверки администратора. Выплата начнётся после одобрения."
        ),
        "approved": (
            f"{m.ok} <b>Заявка одобрена</b>\n\n{amount_text}\n"
            "Выплата готовится."
        ),
        "processing": (
            f"{m.wait} <b>Выплата обрабатывается</b>\n\n{amount_text}"
        ),
        "completed": (
            f"{m.ok} <b>Получено</b>\n\n{amount_text}\n"
            "Выплата подтверждена в сети."
        ),
        "rejected": f"{m.fail} <b>Заявка отклонена</b>\n\n{amount_text}",
        "failed": (
            f"{m.fail} <b>Выплата не выполнена</b>\n\n{amount_text}\n"
            "Средства возвращены в доступный остаток чека."
        ),
        "uncertain": (
            f"{m.wait} <b>Проверяем результат выплаты</b>\n\n{amount_text}\n"
            "Не отправляй заявку повторно, пока проверка не завершена."
        ),
        "expired": f"{m.fail} <b>Заявка истекла</b>\n\n{amount_text}",
        "cancelled": f"{m.fail} <b>Заявка отменена</b>\n\n{amount_text}",
    }
    return messages.get(status, f"{m.wait} <b>Статус выплаты:</b> {escape(status)}\n\n{amount_text}")


def invite_text(settings: Settings, bot_username: str) -> str:
    m = marks(settings)
    return (
        f"{m.invite} <b>Пригласить в NORI</b>\n\n"
        "Крипто-кошелёк в Telegram: баланс, чеки, переводы.\n\n"
        f"{format_code_lines(f'https://t.me/{bot_username}?start=norix')}"
    )


def invoices_hub(settings: Settings) -> str:
    m = marks(settings)
    return (
        f"{m.exchange} <b>Счета</b>\n\n"
        "Создай счёт — отправь ссылку.\n"
        "Плательщик NORI оплатит мгновенно с баланса."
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
    return (
        f"{m.exchange} <b>Сумма счёта</b>\n\n"
        f"{am} <b>{escape(symbol)}</b>  ·  "
        f"{network_label(settings, network_key, network_name)}\n\n"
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
        f"{am} <b>{format_amount(amount)} {escape(symbol)}</b>\n"
        f"{escape(network_display_name('', network_name))}\n"
        f"Код · <code>{escape(code)}</code>\n\n"
        f"{format_code_lines(link)}"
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
        f"{am} {symbol}  ·  {escape(network_display_name('', network_name))}\n\n"
        "Нажми «Оплатить», чтобы перевести с баланса NORI."
    )

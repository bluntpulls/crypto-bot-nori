"""Photo-card helpers — CryptoBot-style keep/replace media without dropping to text."""

from __future__ import annotations

from aiogram.types import BufferedInputFile, CallbackQuery, InputMediaPhoto, Message

# Static screen cards (receive/send/checks) — reuse Telegram file_id after first upload.
_STATIC_FILE_IDS: dict[str, str] = {}


async def ack(callback: CallbackQuery) -> None:
    """Stop the button spinner before any slow work."""
    try:
        await callback.answer()
    except Exception:
        pass


async def edit_caption_or_text(callback: CallbackQuery, text: str, markup=None) -> None:
    """Prefer edit_caption on photo cards; fall back to text only if needed."""
    msg = callback.message
    if msg is None:
        return
    try:
        if msg.photo:
            await msg.edit_caption(caption=text, reply_markup=markup, parse_mode="HTML")
            return
        await msg.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        try:
            if msg.photo:
                try:
                    await msg.delete()
                except Exception:
                    pass
            await msg.answer(text, reply_markup=markup, parse_mode="HTML")
        except Exception:
            pass


async def replace_photo(
    target: Message | CallbackQuery,
    *,
    png: bytes | None = None,
    file_id: str | None = None,
    caption: str,
    markup,
    filename: str = "norix.png",
) -> str | None:
    """Swap photo in place via edit_media when possible (smoother than delete+resend).

    Prefer ``file_id`` (instant Telegram CDN) over re-uploading ``png`` bytes.
    Returns the Telegram file_id of the sent/edited photo when available.
    """
    if file_id:
        media_src: str | BufferedInputFile = file_id
    elif png is not None:
        media_src = BufferedInputFile(png, filename=filename)
    else:
        raise ValueError("replace_photo requires png or file_id")

    media = InputMediaPhoto(media=media_src, caption=caption, parse_mode="HTML")

    if isinstance(target, CallbackQuery):
        msg = target.message
        if msg is None:
            return None
        if msg.photo:
            try:
                edited = await msg.edit_media(media=media, reply_markup=markup)
                if edited and getattr(edited, "photo", None):
                    return edited.photo[-1].file_id
                # edit_media may return True on some clients — keep prior file_id
                return file_id
            except Exception:
                pass
        try:
            await msg.delete()
        except Exception:
            pass
        sent = await msg.answer_photo(
            media_src if isinstance(media_src, str) else media_src,
            caption=caption,
            reply_markup=markup,
            parse_mode="HTML",
        )
        if sent.photo:
            return sent.photo[-1].file_id
        return file_id

    sent = await target.answer_photo(
        media_src if isinstance(media_src, str) else media_src,
        caption=caption,
        reply_markup=markup,
        parse_mode="HTML",
    )
    if sent.photo:
        return sent.photo[-1].file_id
    return file_id


async def show_static_card(
    callback: CallbackQuery,
    *,
    key: str,
    png: bytes | None,
    caption: str,
    markup,
    filename: str,
) -> None:
    """Edit the current photo using a cached file_id. Upload bytes only the first time."""
    await ack(callback)
    cached = _STATIC_FILE_IDS.get(key)
    new_id = await replace_photo(
        callback,
        file_id=cached,
        png=None if cached else png,
        caption=caption,
        markup=markup,
        filename=filename,
    )
    if new_id:
        _STATIC_FILE_IDS[key] = new_id

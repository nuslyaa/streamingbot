"""Отправка, закрепление и завершение постов о стримах."""
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from render import build_post, visible_len
from texts import tr, trp

log = logging.getLogger("notify")


def _is_parse_error(e: Exception) -> bool:
    text = str(e).lower()
    return "parse entities" in text or "can't parse" in text


def _markup(chat: dict, s: dict):
    if not chat["watch_button"]:
        return None
    label = (chat.get("button_text") or "").strip() or trp("btn_watch")
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=label, url=f"https://twitch.tv/{s['user_login']}")]]
    )


async def _send_once(bot: Bot, chat: dict, s: dict, body: str, thumb: bytes | None, target: int | None):
    kw: dict = {"chat_id": target or chat["chat_id"], "disable_notification": bool(chat["silent"])}
    markup = _markup(chat, s)
    if markup:
        kw["reply_markup"] = markup

    photo = None
    if chat["image_mode"] == 1 and thumb:
        photo = BufferedInputFile(thumb, "preview.jpg")
    elif chat["image_mode"] == 2 and chat["custom_photo"]:
        photo = chat["custom_photo"]

    if photo is not None and visible_len(body) <= 1024:
        try:
            m = await bot.send_photo(photo=photo, caption=body, **kw)
            return m.message_id, body, True
        except TelegramBadRequest as e:
            if _is_parse_error(e):
                raise
            log.warning("send_photo не удался (%s), шлю текстом", e)

    lp = LinkPreviewOptions(is_disabled=not chat["link_preview"])
    m = await bot.send_message(text=body, link_preview_options=lp, **kw)
    return m.message_id, body, False


async def send_post(bot: Bot, chat: dict, s: dict, thumb: bytes | None, target: int | None = None):
    """Возвращает (message_id, текст поста, это_фото).
    Если шаблон даёт некорректный HTML, шлём пост по шаблону «Классика»."""
    body = build_post(chat, s)
    try:
        return await _send_once(bot, chat, s, body, thumb, target)
    except TelegramBadRequest as e:
        if not _is_parse_error(e):
            raise
        log.warning("шаблон чата %s даёт некорректный HTML, шлю «Классику»", chat.get("chat_id"))
        return await _send_once(bot, chat, s, build_post(chat, s, classic=True), thumb, target)


async def pin(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.pin_chat_message(chat_id=chat_id, message_id=message_id, disable_notification=True)
    except TelegramAPIError as e:
        log.info("не удалось закрепить пост в %s: %s", chat_id, e)


async def finish_post(bot: Bot, r: dict) -> None:
    """Действие, когда стрим закончился: удалить пост или добавить пометку. r — строка sent + настройки чата."""
    chat_id, mid = r["chat_id"], r["message_id"]
    try:
        if r["end_mode"] == 1:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
            return
        if r["end_mode"] == 2 and r["body"]:
            mark = (r["end_text"] or "").strip() or tr("end_default")
            text = f"{r['body']}\n\n{mark}"
            if r["is_photo"]:
                if visible_len(text) <= 1024:
                    await bot.edit_message_caption(chat_id=chat_id, message_id=mid, caption=text)
            else:
                await bot.edit_message_text(chat_id=chat_id, message_id=mid, text=text)
        if r["pin"]:
            await bot.unpin_chat_message(chat_id=chat_id, message_id=mid)
    except TelegramAPIError as e:
        log.info("не удалось завершить пост %s в %s: %s", mid, chat_id, e)

"""Отправка, обновление, закрепление и завершение постов о стримах."""
import logging
import re
import struct
import time
import zlib
from contextlib import suppress

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    ReplyParameters,
)

from render import build_post, esc, format_duration, visible_len
from texts import tr, trp

log = logging.getLogger("notify")


_PLACEHOLDER: bytes | None = None


def placeholder_png(w: int = 640, h: int = 360) -> bytes:
    """Заставка-заглушка для предпросмотра, когда настоящей (стрима нет) не нашлось: фиолетовый градиент и «плей»."""
    global _PLACEHOLDER
    if _PLACEHOLDER:
        return _PLACEHOLDER
    raw = bytearray()
    cx, cy, half = w // 2 - 20, h // 2, h // 6
    for y in range(h):
        t = y / (h - 1)
        px = bytes((int(145 + (58 - 145) * t), int(70 + (28 - 70) * t), int(255 + (122 - 255) * t)))
        reach = half - abs(y - cy)  # ширина треугольника на этой строке
        raw += b"\x00"
        if reach > 0:
            left = cx - half // 2
            right = left + int(2 * reach * 1.0)
            raw += px * left + b"\xff\xff\xff" * (right - left) + px * (w - right)
        else:
            raw += px * w

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    _PLACEHOLDER = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )
    return _PLACEHOLDER


async def notify_owner(bot: Bot, chat: dict, key: str = "chat_lost") -> None:
    """Пишем владельцу чата в личку (если он не заблокировал бота)."""
    with suppress(TelegramAPIError):
        await bot.send_message(chat_id=chat["owner_id"], text=tr(key, title=esc(chat["title"])))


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


async def edit_post(bot: Bot, chat: dict, row: dict, s: dict, body: str) -> bool:
    """Обновляет уже отправленный пост (смена названия или игры). True, если получилось."""
    markup = _markup(chat, s)
    try:
        if row["is_photo"]:
            if visible_len(body) > 1024:
                return False
            await bot.edit_message_caption(
                chat_id=row["chat_id"], message_id=row["message_id"], caption=body, reply_markup=markup
            )
        else:
            await bot.edit_message_text(
                chat_id=row["chat_id"],
                message_id=row["message_id"],
                text=body,
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=not chat["link_preview"]),
            )
        return True
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return True
        log.info("не удалось обновить пост %s в %s: %s", row["message_id"], row["chat_id"], e)
        return False
    except TelegramAPIError as e:
        log.info("не удалось обновить пост %s в %s: %s", row["message_id"], row["chat_id"], e)
        return False


async def send_change(bot: Bot, chat: dict, row: dict, s: dict, title_changed: bool, game_changed: bool) -> None:
    """Отдельное сообщение о том, что стример сменил название и/или игру (ответом на пост)."""
    key = "change_both" if (title_changed and game_changed) else ("change_game" if game_changed else "change_title")
    text = tr(
        key,
        channel=esc(s.get("user_name") or s["user_login"]),
        title=esc(s.get("title") or ""),
        game=esc(s.get("game_name") or ""),
        old_title=esc(row.get("title") or ""),
        old_game=esc(row.get("game") or ""),
    )
    kw: dict = {
        "chat_id": chat["chat_id"],
        "text": text,
        "disable_notification": bool(chat["silent"]),
        "link_preview_options": LinkPreviewOptions(is_disabled=True),
    }
    if row.get("message_id"):
        kw["reply_parameters"] = ReplyParameters(message_id=row["message_id"], allow_sending_without_reply=True)
    await bot.send_message(**kw)


def _end_text(r: dict) -> str:
    mark = (r["end_text"] or "").strip() or tr("end_default")
    started = r.get("started") or 0
    if started:
        mark = mark.replace("{duration}", format_duration(int(time.time()) - started))
    else:
        mark = re.sub(r"\s*[·•|,\-]\s*\{duration\}", "", mark).replace("{duration}", "")
    return mark.replace("{channel}", esc(r.get("name") or r.get("login") or ""))


async def finish_post(bot: Bot, r: dict) -> None:
    """Действие, когда стрим закончился: удалить пост или дописать пометку. r — строка sent + настройки чата."""
    chat_id, mid = r["chat_id"], r["message_id"]
    try:
        if r["end_mode"] == 1:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
            return
        if r["end_mode"] == 2 and r["body"]:
            text = f"{r['body']}\n\n{_end_text(r)}"
            if r["is_photo"]:
                if visible_len(text) <= 1024:
                    await bot.edit_message_caption(chat_id=chat_id, message_id=mid, caption=text)
            else:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=mid,
                    text=text,
                    link_preview_options=LinkPreviewOptions(is_disabled=not r.get("link_preview", 1)),
                )
        if r["pin"]:
            await bot.unpin_chat_message(chat_id=chat_id, message_id=mid)
    except TelegramAPIError as e:
        log.info("не удалось завершить пост %s в %s: %s", mid, chat_id, e)

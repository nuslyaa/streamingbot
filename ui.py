"""Экраны бота и их показ (в том числе с картинками, которые задаёт админ)."""
import logging
from collections import namedtuple
from contextlib import suppress

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

import config
import db
from render import PRESETS, esc, snippet, style_name, visible_len
from texts import tr, trp

log = logging.getLogger("ui")

V = namedtuple("V", "text markup image")  # image — ключ экрана для картинки, заданной админом

# Экраны, к которым админ может прикрепить картинку
IMAGE_SCREENS = {
    "home": "Главный экран",
    "chat": "Меню чата",
    "look": "Вид поста",
    "settings": "Настройки",
    "list": "Список каналов",
    "prompt": "Подсказки (ввод текста)",
}

IMAGE_MODE_NAMES = {0: "нет", 1: "заставка стрима", 2: "своя картинка"}


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def label(key: str, **vals) -> str:
    return trp(key, **vals)


def _mark(on: bool) -> str:
    return "✅" if on else "⬜️"


# ── показ экрана
async def _send(bot, chat_id: int, view: V, img: str | None) -> None:
    if img:
        await bot.send_photo(chat_id=chat_id, photo=img, caption=view.text, reply_markup=view.markup)
    else:
        await bot.send_message(chat_id=chat_id, text=view.text, reply_markup=view.markup)


async def show(target, view: V) -> None:
    """target — Message (пришлём новое сообщение) или CallbackQuery (отредактируем сообщение с кнопками)."""
    img = db.IMAGES.get(view.image) if view.image else None
    if img and visible_len(view.text) > 1024:
        img = None  # подпись к фото не бывает длиннее 1024 символов

    if isinstance(target, CallbackQuery):
        msg = target.message
        has_photo = bool(getattr(msg, "photo", None))
        try:
            if img and has_photo:
                await msg.edit_media(
                    media=InputMediaPhoto(media=img, caption=view.text, parse_mode="HTML"),
                    reply_markup=view.markup,
                )
                return
            if not img and not has_photo:
                await msg.edit_text(view.text, reply_markup=view.markup)
                return
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.warning("не удалось отредактировать экран (%s), шлю новый", e)
        # из фото в текст (и обратно) редактировать нельзя — заменяем сообщение
        with suppress(TelegramAPIError):
            await msg.delete()
        await _send(msg.bot, msg.chat.id, view, img)
    else:
        await _send(target.bot, target.chat.id, view, img)


# ── экраны
async def home_view(uid: int) -> V:
    chats = await db.q("SELECT * FROM chats WHERE owner_id=? ORDER BY title", (uid,))
    rows = [[btn(c["title"], f"c:{c['chat_id']}")] for c in chats]
    rows.append([btn(label("btn_connect"), "conn")])
    if uid in config.ADMIN_IDS:
        rows.append([btn(label("btn_admin"), "adm")])
    return V(tr("home_intro" if chats else "home_empty"), kb(rows), "home")


async def chat_view(chat: dict) -> V:
    cid = chat["chat_id"]
    n = await db.count_subs(cid)
    text = tr(
        "chat_menu",
        title=esc(chat["title"]),
        count=n,
        style=esc(style_name(chat)),
        image=IMAGE_MODE_NAMES[chat["image_mode"]],
        footer=snippet(chat["footer"]) or "—",
    )
    rows = [
        [btn(label("btn_add"), f"add:{cid}")],
        [btn(label("btn_list", count=n), f"list:{cid}")],
        [btn(label("btn_look"), f"look:{cid}"), btn(label("btn_settings"), f"set:{cid}")],
        [btn(label("btn_preview"), f"prev:{cid}")],
        [btn(label("btn_remove"), f"rm:{cid}")],
        [btn(label("btn_back"), "home")],
    ]
    return V(text, kb(rows), "chat")


async def look_view(chat: dict) -> V:
    cid = chat["chat_id"]
    custom = style_name(chat) == "Свой шаблон"
    text = tr(
        "look_menu",
        title=esc(chat["title"]),
        style=esc(style_name(chat)),
        headline=snippet(chat["headline"]) or "по умолчанию",
        footer=snippet(chat["footer"]) or "—",
    )
    rows = []
    for pid, name, _tpl in PRESETS:
        on = not custom and (chat["template_id"] or "classic") == pid
        rows.append([btn(f"{_mark(on)} {name}", f"tpl:{cid}:{pid}")])
    rows.append([btn(f"{_mark(custom)} {label('btn_template_custom')}", f"tplc:{cid}")])
    rows.append([btn(label("btn_headline"), f"hl:{cid}"), btn(label("btn_footer"), f"foot:{cid}")])
    rows.append(
        [btn(f"{_mark(chat['image_mode'] == m)} {label('btn_img%d' % m)}", f"imgm:{cid}:{m}") for m in (0, 1, 2)]
    )
    rows.append([btn(label("btn_preview"), f"prev:{cid}")])
    rows.append([btn(label("btn_back"), f"c:{cid}")])
    return V(text, kb(rows), "look")


async def settings_view(chat: dict) -> V:
    cid = chat["chat_id"]
    end_name = label(f"btn_end{chat['end_mode']}")
    text = tr("settings_menu", title=esc(chat["title"]), end=esc(end_name))
    rows = [
        [btn(f"{_mark(chat['watch_button'])} {label('btn_tg_watch')}", f"tg:{cid}:watch_button")],
    ]
    if chat["watch_button"]:
        rows.append([btn(label("btn_button_text"), f"btxt:{cid}")])
    rows += [
        [btn(f"{_mark(chat['silent'])} {label('btn_tg_silent')}", f"tg:{cid}:silent")],
        [btn(f"{_mark(chat['pin'])} {label('btn_tg_pin')}", f"tg:{cid}:pin")],
        [btn(f"{_mark(chat['link_preview'])} {label('btn_tg_link')}", f"tg:{cid}:link_preview")],
        [btn(label("btn_end", mode=end_name), f"endm:{cid}")],
    ]
    if chat["end_mode"] == 2:
        rows.append([btn(label("btn_end_text"), f"etxt:{cid}")])
    rows.append([btn(label("btn_back"), f"c:{cid}")])
    return V(text, kb(rows), "settings")


async def list_view(chat_id: int) -> V:
    subs = await db.q("SELECT login, name FROM subs WHERE chat_id=? ORDER BY login", (chat_id,))
    rows = []
    for i in range(0, len(subs), 2):
        rows.append([btn(f"❌ {s['name']}", f"del:{chat_id}:{s['login']}") for s in subs[i : i + 2]])
    rows.append([btn(label("btn_back"), f"c:{chat_id}")])
    return V(tr("list_menu" if subs else "list_empty"), kb(rows), "list")


def prompt_view(key: str, back: str, extra: list[list[InlineKeyboardButton]] | None = None) -> V:
    rows = list(extra or [])
    rows.append([btn(label("btn_cancel"), back)])
    return V(tr(key), kb(rows), "prompt")


async def sample_stream(chat_id: int) -> dict:
    """Пример стрима для предпросмотра: берём первый привязанный канал (чтобы заставка была настоящей)."""
    first = await db.one("SELECT login, name FROM subs WHERE chat_id=? ORDER BY login LIMIT 1", (chat_id,))
    login = first["login"] if first else "twitch"
    return {
        "id": "sample",
        "user_login": login,
        "user_name": first["name"] if first else "Twitch",
        "title": "Название стрима",
        "game_name": "Just Chatting",
        "thumbnail_url": f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-{{width}}x{{height}}.jpg",
    }

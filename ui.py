"""Экраны бота и их показ (в том числе с картинками, которые задаёт админ)."""
import logging
from collections import namedtuple
from contextlib import suppress

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    LinkPreviewOptions,
)

import config
import db
from render import EXAMPLE_LOGIN, PRESETS, esc, snippet, style_name, visible_len
from texts import pick, tr, trp

log = logging.getLogger("ui")

V = namedtuple("V", "text markup image")  # image — ключ экрана для картинки, заданной админом

# Экраны, к которым админ может прикрепить картинку
IMAGE_SCREENS = {
    "home": "Главный экран",
    "chat": "Меню чата",
    "look": "Вид поста",
    "settings": "Настройки",
    "changes": "Смена игры и названия",
    "list": "Список стримеров",
    "prompt": "Подсказки (ввод текста)",
}

IMAGE_MODE_NAMES = {0: "нет", 1: "заставка стрима", 2: "своя картинка"}
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def label(key: str, **vals) -> str:
    return trp(key, **vals)


def _mark(on: bool) -> str:
    return "✅" if on else "⬜️"


def _yes(on) -> str:
    return "да" if on else "нет"


# ── показ экрана
async def _send(bot, chat_id: int, view: V, img: str | None) -> None:
    if img:
        await bot.send_photo(chat_id=chat_id, photo=img, caption=view.text, reply_markup=view.markup)
    else:
        await bot.send_message(
            chat_id=chat_id, text=view.text, reply_markup=view.markup, link_preview_options=NO_PREVIEW
        )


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
                await msg.edit_text(view.text, reply_markup=view.markup, link_preview_options=NO_PREVIEW)
                return
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.warning("не удалось отредактировать экран (%s), шлю новый", e)
        # из фото в текст (и обратно) редактировать нельзя, поэтому заменяем сообщение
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
    greet = pick("home_greet")
    text = (f"<b>{greet}</b>\n\n" if greet else "") + tr("home_intro" if chats else "home_empty")
    return V(text, kb(rows), "home")


async def chat_view(chat: dict) -> V:
    cid = chat["chat_id"]
    n = await db.count_subs(cid)
    live = await db.live_names(cid)
    live_line = "🔴 В эфире: " + ", ".join(f"<b>{esc(x)}</b>" for x in live) + "\n\n" if live else ""
    text = tr(
        "chat_menu",
        title=esc(chat["title"]),
        live=live_line,
        count=n,
        style=esc(style_name(chat)),
        image=IMAGE_MODE_NAMES[chat["image_mode"]],
        footer=snippet(chat["footer"]) or "нет",
        paused=tr("paused_note") if chat["paused"] else "",
    )
    rows = [
        [btn(label("btn_add"), f"add:{cid}")],
        [btn(label("btn_list", count=n), f"list:{cid}")],
        [btn(label("btn_look"), f"look:{cid}"), btn(label("btn_settings"), f"set:{cid}")],
        [btn(label("btn_preview"), f"prev:{cid}")],
        [btn(label("btn_resume" if chat["paused"] else "btn_pause"), f"pz:{cid}")],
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
        footer=snippet(chat["footer"]) or "нет",
    )
    rows = []
    buttons = []
    for pid, name, _tpl in PRESETS:
        on = not custom and (chat["template_id"] or "classic") == pid
        buttons.append(btn(f"{_mark(on)} {name}", f"tpl:{cid}:{pid}"))
    for i in range(0, len(buttons), 2):
        rows.append(buttons[i : i + 2])
    rows.append([btn(f"{_mark(custom)} {label('btn_template_custom')}", f"tplc:{cid}")])
    rows.append([btn(label("btn_headline"), f"hl:{cid}"), btn(label("btn_footer"), f"foot:{cid}")])
    rows.append([btn(label("btn_img", mode=IMAGE_MODE_NAMES[chat["image_mode"]]), f"imgc:{cid}")])
    rows.append([btn(label("btn_preview"), f"prev:{cid}")])
    rows.append([btn(label("btn_back"), f"c:{cid}")])
    return V(text, kb(rows), "look")


def changes_label(chat: dict) -> str:
    edit, msg = chat["change_edit"], chat["change_msg"]
    if edit and msg:
        return "обновлять пост и писать отдельно"
    if edit:
        return "обновлять пост"
    if msg:
        return "писать отдельным сообщением"
    return "не следить"


async def settings_view(chat: dict) -> V:
    cid = chat["chat_id"]
    end_name = label(f"btn_end{chat['end_mode']}")
    text = tr("settings_menu", title=esc(chat["title"]), end=esc(end_name), changes=esc(changes_label(chat)))
    rows = [[btn(f"{_mark(chat['watch_button'])} {label('btn_tg_watch')}", f"tg:{cid}:watch_button")]]
    if chat["watch_button"]:
        rows.append([btn(label("btn_button_text"), f"btxt:{cid}")])
    rows += [
        [btn(f"{_mark(chat['silent'])} {label('btn_tg_silent')}", f"tg:{cid}:silent")],
        [btn(f"{_mark(chat['pin'])} {label('btn_tg_pin')}", f"tg:{cid}:pin")],
        [btn(f"{_mark(chat['link_preview'])} {label('btn_tg_link')}", f"tg:{cid}:link_preview")],
        [btn(label("btn_changes"), f"chg:{cid}")],
        [btn(label("btn_end", mode=end_name), f"endm:{cid}")],
    ]
    if chat["end_mode"] == 2:
        rows.append([btn(label("btn_end_text"), f"etxt:{cid}")])
    rows.append([btn(label("btn_back"), f"c:{cid}")])
    return V(text, kb(rows), "settings")


async def changes_view(chat: dict) -> V:
    cid = chat["chat_id"]
    what = label(f"btn_what{chat['change_what']}")
    text = tr(
        "changes_menu",
        title=esc(chat["title"]),
        edit=_yes(chat["change_edit"]),
        msg=_yes(chat["change_msg"]),
        what=esc(what),
    )
    rows = [
        [btn(f"{_mark(chat['change_edit'])} {label('btn_chg_edit')}", f"cgl:{cid}:change_edit")],
        [btn(f"{_mark(chat['change_msg'])} {label('btn_chg_msg')}", f"cgl:{cid}:change_msg")],
        [btn(label("btn_chg_what", what=what), f"cgw:{cid}")],
        [btn(label("btn_back"), f"set:{cid}")],
    ]
    return V(text, kb(rows), "changes")


async def list_view(chat: dict) -> V:
    cid = chat["chat_id"]
    subs = await db.q("SELECT login, name FROM subs WHERE chat_id=? ORDER BY login", (cid,))
    live = set(await db.live_names(cid))
    rows = []
    for i in range(0, len(subs), 2):
        rows.append([btn(f"❌ {s['name']}", f"del:{cid}:{s['login']}") for s in subs[i : i + 2]])
    rows.append([btn(label("btn_back"), f"c:{cid}")])
    if subs:
        lines = [f"{'🔴' if s['name'] in live else '⚪️'} {esc(s['name'])}" for s in subs]
        text = f"<b>Стримеры</b> · {esc(chat['title'])}\n\n" + "\n".join(lines) + "\n\n" + tr("list_menu")
    else:
        text = tr("list_empty")
    return V(text, kb(rows), "list")


def prompt_view(key: str, back: str, extra: list[list[InlineKeyboardButton]] | None = None) -> V:
    rows = list(extra or [])
    rows.append([btn(label("btn_cancel"), back)])
    return V(tr(key), kb(rows), "prompt")


async def sample_stream(chat_id: int) -> dict:
    """Пример стрима для предпросмотра: первый привязанный канал (заставка будет настоящей), а если каналов нет, то nuslyaa."""
    first = await db.one("SELECT login, name FROM subs WHERE chat_id=? ORDER BY login LIMIT 1", (chat_id,))
    login = first["login"] if first else EXAMPLE_LOGIN
    return {
        "id": "sample",
        "user_login": login,
        "user_name": first["name"] if first else EXAMPLE_LOGIN,
        "title": "Название стрима",
        "game_name": "Just Chatting",
        "thumbnail_url": f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-{{width}}x{{height}}.jpg",
    }

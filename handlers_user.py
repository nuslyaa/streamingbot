"""Обработчики для обычных пользователей: подключение чатов, каналы, вид поста, настройки."""
import logging
import re
from contextlib import suppress

import httpx
from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

import config
import db
import ui
from access import resolve_and_check, save_chat
from notify import notify_owner, placeholder_png, send_post
from render import PRESET_TEMPLATES, esc, parse_logins, visible_len
from texts import tr
from twitch import fetch_thumb, tw
from ui import btn, kb, label

log = logging.getLogger("user")
router = Router()         # основные обработчики
custom_router = Router()  # свои команды админа и «всё остальное»; подключается последним


class Wait(StatesGroup):
    connect = State()
    add = State()
    footer = State()
    template = State()
    headline = State()
    button_text = State()
    end_text = State()
    photo = State()


CHAT_ACTIONS = {
    "c", "look", "tpl", "tplc", "hl", "hlr", "foot", "footclr", "imgm", "set", "tg", "endm",
    "btxt", "btxtr", "etxt", "etxtr", "add", "list", "del", "prev", "rm", "rmok", "chg", "cgl", "cgw", "pz", "imgc",
}
TOGGLES = {"watch_button", "silent", "pin", "link_preview"}
PRESET_IDS = set(PRESET_TEMPLATES)
THANKS = re.compile(r"(?i)\b(спасибо|спс|благодар\w*|thanks?|thx)\b")
HELLO = re.compile(r"(?i)^\s*(привет\w*|здаров\w*|здравствуй\w*|хай|ку|hi|hello)\W*$")


def _num(s: str) -> int:
    return int(s) if s.lstrip("-").isdigit() else 0


# ── команды
@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
@router.message(Command("settings"), F.chat.type == ChatType.PRIVATE)
async def cmd_start(m: Message, state: FSMContext) -> None:
    await state.clear()
    await ui.show(m, await ui.home_view(m.from_user.id))


@router.message(Command("help"), F.chat.type == ChatType.PRIVATE)
async def cmd_help(m: Message, state: FSMContext) -> None:
    await state.clear()
    await ui.show(m, ui.V(tr("help"), kb([[btn(label("btn_back"), "home")]]), "home"))


@router.message(Command("live"), F.chat.type == ChatType.PRIVATE)
async def cmd_live(m: Message, state: FSMContext) -> None:
    """Кто из стримеров твоих чатов сейчас в эфире."""
    await state.clear()
    rows = await db.live_streams(m.from_user.id)
    if not rows:
        text = tr("live_none")
    else:
        lines = [tr("live_head"), ""]
        for r in rows:
            link = f'<a href="https://twitch.tv/{r["login"]}">{esc(r["name"])}</a>'
            lines.append(f"🔴 {link}" + (f" · {esc(r['game'])}" if r["game"] else ""))
            if r["title"]:
                lines.append(f"<i>{esc(r['title'])}</i>")
            lines.append("")
        text = "\n".join(lines).strip()
    await ui.show(m, ui.V(text, kb([[btn(label("btn_back"), "home")]]), None))


@router.message(Command("connect"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def cmd_connect_group(m: Message, bot: Bot) -> None:
    if not m.from_user:
        return
    chat_id, title, err = await resolve_and_check(bot, m.chat.id, m.from_user.id)
    if err:
        await m.reply(f"⚠️ {esc(err)}")
        return
    if not await save_chat(chat_id, title, m.from_user.id):
        await m.reply(tr("connect_exists"))
        return
    await m.reply("✅ Чат подключён. Настройки — в личке со мной: /settings")


# ── кнопки
@router.callback_query()
async def on_callback(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    toast = ""
    try:
        toast = (await route(cb, state, bot)) or ""
    except Exception:
        log.exception("callback %s failed", cb.data)
        toast = "Что-то пошло не так, попробуй ещё раз"
    with suppress(TelegramAPIError):
        await cb.answer(toast or None)


async def route(cb: CallbackQuery, state: FSMContext, bot: Bot) -> str | None:
    uid = cb.from_user.id
    if not isinstance(cb.message, Message):
        return "Сообщение устарело, нажми /start"
    action, a, b = (str(cb.data or "").split(":") + ["", ""])[:3]
    cid = _num(a)

    if action == "home":
        await state.clear()
        return await ui.show(cb, await ui.home_view(uid))
    if action == "conn":
        await state.set_state(Wait.connect)
        return await ui.show(cb, ui.prompt_view("connect_prompt", "home"))

    chat = await db.get_own(cid, uid) if cid else None
    if action in CHAT_ACTIONS and not chat:
        return "Чат не найден"

    async def back_to(view_fn):
        fresh = await db.get_own(cid, uid)
        await ui.show(cb, await view_fn(fresh))

    async def ask(st: State, prompt_key: str, back: str, extra=None):
        await state.set_state(st)
        await state.update_data(chat_id=cid)
        await ui.show(cb, ui.prompt_view(prompt_key, back, extra))

    if action == "c":
        await state.clear()
        return await ui.show(cb, await ui.chat_view(chat))
    if action == "look":
        await state.clear()
        return await ui.show(cb, await ui.look_view(chat))
    if action == "set":
        await state.clear()
        return await ui.show(cb, await ui.settings_view(chat))

    # ── вид поста
    if action == "tpl":
        if b not in PRESET_IDS:
            return "Ошибка"
        await db.set_chat(cid, template_id=b)
        return await back_to(ui.look_view)
    if action == "tplc":
        return await ask(Wait.template, "template_prompt", f"look:{cid}")
    if action == "hl":
        return await ask(Wait.headline, "headline_prompt", f"look:{cid}", [[btn(label("btn_reset"), f"hlr:{cid}")]])
    if action == "hlr":
        await state.clear()
        await db.set_chat(cid, headline="")
        await back_to(ui.look_view)
        return "Заголовок сброшен"
    if action == "foot":
        return await ask(Wait.footer, "footer_prompt", f"look:{cid}", [[btn(label("btn_footer_clear"), f"footclr:{cid}")]])
    if action == "footclr":
        await state.clear()
        await db.set_chat(cid, footer="")
        await back_to(ui.look_view)
        return "Подвал убран"
    if action == "pz":
        paused = 0 if chat["paused"] else 1
        await db.set_chat(cid, paused=paused, fail_count=0)
        await back_to(ui.chat_view)
        return "Оповещения на паузе" if paused else "Оповещения снова включены"
    if action == "imgc":
        mode = (chat["image_mode"] + 1) % 3
        if mode == 2 and not chat["custom_photo"]:
            return await ask(Wait.photo, "photo_prompt", f"look:{cid}")
        await db.set_chat(cid, image_mode=mode)
        return await back_to(ui.look_view)
    if action == "imgm":
        mode = _num(b)
        if mode not in (0, 1, 2):
            return "Ошибка"
        if mode == 2 and not chat["custom_photo"]:
            return await ask(Wait.photo, "photo_prompt", f"look:{cid}")
        await db.set_chat(cid, image_mode=mode)
        return await back_to(ui.look_view)

    # ── настройки
    if action == "tg":
        if b not in TOGGLES:
            return "Ошибка"
        await db.set_chat(cid, **{b: 0 if chat[b] else 1})
        return await back_to(ui.settings_view)
    if action == "endm":
        await db.set_chat(cid, end_mode=(chat["end_mode"] + 1) % 3)
        return await back_to(ui.settings_view)
    if action == "btxt":
        return await ask(Wait.button_text, "button_text_prompt", f"set:{cid}", [[btn(label("btn_reset"), f"btxtr:{cid}")]])
    if action == "btxtr":
        await state.clear()
        await db.set_chat(cid, button_text="")
        await back_to(ui.settings_view)
        return "Текст кнопки сброшен"
    if action == "etxt":
        return await ask(Wait.end_text, "end_text_prompt", f"set:{cid}", [[btn(label("btn_reset"), f"etxtr:{cid}")]])
    if action == "etxtr":
        await state.clear()
        await db.set_chat(cid, end_text="")
        await back_to(ui.settings_view)
        return "Пометка сброшена"

    # ── смена игры и названия во время стрима
    if action == "chg":
        await state.clear()
        return await ui.show(cb, await ui.changes_view(chat))
    if action == "cgl":
        if b not in ("change_edit", "change_msg"):
            return "Ошибка"
        await db.set_chat(cid, **{b: 0 if chat[b] else 1})
        return await back_to(ui.changes_view)
    if action == "cgw":
        await db.set_chat(cid, change_what=(chat["change_what"] + 1) % 3)
        return await back_to(ui.changes_view)

    # ── каналы Twitch
    if action == "add":
        return await ask(Wait.add, "add_prompt", f"c:{cid}")
    if action == "list":
        return await ui.show(cb, await ui.list_view(chat))
    if action == "del":
        await db.x("DELETE FROM subs WHERE chat_id=? AND login=?", (cid, b))
        return await ui.show(cb, await ui.list_view(chat))

    # ── предпросмотр
    if action == "prev":
        await send_sample(bot, chat, uid)
        return "Предпросмотр отправлен"

    # ── отключение чата
    if action == "rm":
        rows = [[btn(label("btn_remove_yes"), f"rmok:{cid}"), btn(label("btn_cancel"), f"c:{cid}")]]
        return await ui.show(cb, ui.V(tr("remove_confirm", title=esc(chat["title"])), kb(rows), "prompt"))
    if action == "rmok":
        await db.purge_chat(cid)
        await ui.show(cb, await ui.home_view(uid))
        return "Отключено"
    return None


async def send_sample(bot: Bot, chat: dict, uid: int) -> None:
    """Пример поста по настройкам чата — приходит пользователю в личку, а не в канал."""
    s = await ui.sample_stream(chat["chat_id"])
    thumb = None
    if chat["image_mode"] == 1:
        thumb = await fetch_thumb(s, retries=1) or placeholder_png()  # стрима нет — покажем заглушку
    await send_post(bot, chat, s, thumb, target=uid)


@router.my_chat_member()
async def on_my_chat_member(upd: ChatMemberUpdated, bot: Bot) -> None:
    """Бота удалили из канала/группы или пользователь заблокировал бота: ставим чат на паузу и сообщаем владельцу."""
    if upd.new_chat_member.status not in ("left", "kicked"):
        return
    chat = await db.one("SELECT * FROM chats WHERE chat_id = ?", (upd.chat.id,))
    if not chat or chat["paused"]:
        return
    await db.set_chat(chat["chat_id"], paused=1)
    if chat["owner_id"] != chat["chat_id"]:
        await notify_owner(bot, chat)


# ── ввод текста (шаги диалога)
async def _chat_from_state(m: Message, state: FSMContext) -> dict | None:
    cid = (await state.get_data()).get("chat_id")
    chat = await db.get_own(cid, m.from_user.id) if cid else None
    if not chat:
        await state.clear()
    return chat


@router.message(Wait.connect)
async def on_connect(m: Message, state: FSMContext, bot: Bot) -> None:
    uid = m.from_user.id
    ident: int | str | None = None
    if m.forward_origin and m.forward_origin.type == "channel":
        ident = m.forward_origin.chat.id
    elif m.text:
        t = m.text.strip()
        if re.fullmatch(r"(?i)me|я", t):
            ident = uid
        elif re.fullmatch(r"-?\d+", t):
            ident = int(t)
        else:
            ident = "@" + re.sub(r"^https?://t\.me/", "", t).lstrip("@")
    if ident is None:
        await m.answer("Перешли сообщение из канала или пришли @username.")
        return
    chat_id, title, err = await resolve_and_check(bot, ident, uid)
    if err:
        await m.answer(f"⚠️ {esc(err)}")
        return
    if not await save_chat(chat_id, title, uid):
        await m.answer(tr("connect_exists"))
        return
    await state.clear()
    await m.answer(tr("connect_ok", title=esc(title)))
    await ui.show(m, await ui.chat_view(await db.get_own(chat_id, uid)))


@router.message(Wait.add)
async def on_add(m: Message, state: FSMContext) -> None:
    chat = await _chat_from_state(m, state)
    if not chat:
        return
    cid = chat["chat_id"]
    logins = parse_logins(m.text or "")
    if not logins:
        await m.answer(tr("add_none"))
        return
    count = await db.count_subs(cid)
    added, dup, bad = [], [], []
    for login in logins:
        if count >= config.MAX_LOGINS_PER_CHAT:
            bad.append(f"{login} (лимит {config.MAX_LOGINS_PER_CHAT})")
            continue
        try:
            user = await tw.user(login)
        except (httpx.HTTPError, RuntimeError):
            bad.append(f"{login} (Twitch не ответил)")
            continue
        if not user:
            bad.append(f"{login} (не найден)")
            continue
        if await db.one("SELECT 1 AS x FROM subs WHERE chat_id=? AND login=?", (cid, login)):
            dup.append(user["display_name"])
            continue
        await db.x("INSERT INTO subs(chat_id, login, name) VALUES(?,?,?)", (cid, login, user["display_name"]))
        added.append(user["display_name"])
        count += 1
    await state.clear()
    lines = []
    if added:
        lines.append("✅ Добавил: " + esc(", ".join(added)))
    if dup:
        lines.append("ℹ️ Уже в списке: " + esc(", ".join(dup)))
    if bad:
        lines.append("⚠️ Не вышло: " + esc(", ".join(bad)))
    rows = [[btn(label("btn_more"), f"add:{cid}"), btn(label("btn_back"), f"c:{cid}")]]
    await ui.show(m, ui.V("\n".join(lines), kb(rows), None))


async def _need_text(m: Message, limit_key: str | None = None) -> bool:
    if not m.text:
        await m.answer("Пришли текстом.")
        return False
    return True


@router.message(Wait.footer)
async def on_footer(m: Message, state: FSMContext) -> None:
    chat = await _chat_from_state(m, state)
    if not chat or not await _need_text(m):
        return
    body = m.html_text
    if len(body) > config.MAX_FOOTER_LEN:
        await m.answer(f"Слишком длинно ({len(body)}). Максимум {config.MAX_FOOTER_LEN}.")
        return
    await db.set_chat(chat["chat_id"], footer=body)
    await state.clear()
    await m.answer(tr("footer_saved"))
    await ui.show(m, await ui.look_view(await db.get_own(chat["chat_id"], m.from_user.id)))


@router.message(Wait.template)
async def on_template(m: Message, state: FSMContext, bot: Bot) -> None:
    chat = await _chat_from_state(m, state)
    if not chat or not await _need_text(m):
        return
    body = m.html_text
    if len(body) > config.MAX_TEMPLATE_LEN:
        await m.answer(f"Слишком длинно ({len(body)}). Максимум {config.MAX_TEMPLATE_LEN}.")
        return
    await db.set_chat(chat["chat_id"], custom_template=body, template_id="custom")
    await state.clear()
    fresh = await db.get_own(chat["chat_id"], m.from_user.id)
    await m.answer(tr("template_saved"))
    with suppress(TelegramAPIError):
        await send_sample(bot, fresh, m.from_user.id)
    await ui.show(m, await ui.look_view(fresh))


@router.message(Wait.headline)
async def on_headline(m: Message, state: FSMContext) -> None:
    chat = await _chat_from_state(m, state)
    if not chat or not await _need_text(m):
        return
    body = m.html_text
    if visible_len(body) > config.MAX_SHORT_LEN:
        await m.answer(f"Слишком длинно. Максимум {config.MAX_SHORT_LEN} символов.")
        return
    await db.set_chat(chat["chat_id"], headline=body)
    await state.clear()
    await ui.show(m, await ui.look_view(await db.get_own(chat["chat_id"], m.from_user.id)))


@router.message(Wait.button_text)
async def on_button_text(m: Message, state: FSMContext) -> None:
    chat = await _chat_from_state(m, state)
    if not chat or not await _need_text(m):
        return
    text = m.text.strip()
    if len(text) > config.MAX_BUTTON_LEN:
        await m.answer(f"Слишком длинно. Максимум {config.MAX_BUTTON_LEN} символов.")
        return
    await db.set_chat(chat["chat_id"], button_text=text)
    await state.clear()
    await ui.show(m, await ui.settings_view(await db.get_own(chat["chat_id"], m.from_user.id)))


@router.message(Wait.end_text)
async def on_end_text(m: Message, state: FSMContext) -> None:
    chat = await _chat_from_state(m, state)
    if not chat or not await _need_text(m):
        return
    body = m.html_text
    if visible_len(body) > config.MAX_SHORT_LEN:
        await m.answer(f"Слишком длинно. Максимум {config.MAX_SHORT_LEN} символов.")
        return
    await db.set_chat(chat["chat_id"], end_text=body)
    await state.clear()
    await ui.show(m, await ui.settings_view(await db.get_own(chat["chat_id"], m.from_user.id)))


@router.message(Wait.photo)
async def on_photo(m: Message, state: FSMContext) -> None:
    chat = await _chat_from_state(m, state)
    if not chat:
        return
    if not m.photo:
        await m.answer("Пришли именно картинку (как фото, не файлом).")
        return
    await db.set_chat(chat["chat_id"], custom_photo=m.photo[-1].file_id, image_mode=2)
    await state.clear()
    await ui.show(m, await ui.look_view(await db.get_own(chat["chat_id"], m.from_user.id)))


# ── свои команды админа и всё остальное (подключается последним)
@custom_router.message(F.chat.type == ChatType.PRIVATE)
async def fallback(m: Message, state: FSMContext) -> None:
    text = m.text or ""
    if text.startswith("/"):
        name = text.split()[0][1:].split("@")[0].lower()
        cmd = await db.get_command(name)
        if cmd:
            if cmd["photo"]:
                await m.answer_photo(cmd["photo"], caption=cmd["text"] or None)
            else:
                await m.answer(cmd["text"] or "…")
            return
    await state.clear()
    if THANKS.search(text):
        await m.answer(tr("thanks"))
        return
    if HELLO.match(text):
        await m.answer(tr("hello"))
        return
    await ui.show(m, await ui.home_view(m.from_user.id))

"""Админ-панель: тексты бота, картинки экранов, свои команды, статистика, рассылка."""
import asyncio
import logging
import os
import re
import time
from contextlib import suppress

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BotCommand, CallbackQuery, Message

import config
import db
import httpx
import poller
import ui
from render import esc, parse_logins, snippet
from texts import REG, raw
from twitch import tw
from ui import IMAGE_SCREENS, V, btn, kb

log = logging.getLogger("admin")
router = Router()

PAGE = 8
RESERVED = {"start", "help", "settings", "admin", "connect"}
BASE_COMMANDS = [("start", "Главное меню"), ("live", "Кто сейчас в эфире"), ("help", "Как это работает")]
_tasks: set = set()


class Adm(StatesGroup):
    text = State()
    image = State()
    cmd_name = State()
    cmd_body = State()
    broadcast = State()


def is_admin(uid: int) -> bool:
    return uid in config.ADMIN_IDS


async def refresh_commands(bot: Bot) -> None:
    """Список команд в меню Telegram: стандартные + свои команды админа."""
    cmds = [BotCommand(command=c, description=d) for c, d in BASE_COMMANDS]
    for r in await db.list_commands():
        cmds.append(BotCommand(command=r["name"], description=f"Команда /{r['name']}"))
    with suppress(TelegramAPIError):
        await bot.set_my_commands(cmds)


# ── экраны
def home_view() -> V:
    rows = [
        [btn("📝 Тексты и кнопки", "adm_t:0")],
        [btn("🖼 Картинки экранов", "adm_i")],
        [btn("⌨️ Свои команды", "adm_c")],
        [btn("📊 Статистика и состояние", "adm_s")],
        [btn("📣 Рассылка", "adm_b")],
        [btn("⬅️ В меню", "home")],
    ]
    return V("🛠 <b>Админ-панель</b>\n\nЗдесь можно менять тексты бота, прикреплять картинки к экранам, добавлять свои команды.", kb(rows), None)


def texts_view(page: int) -> V:
    keys = list(REG)
    pages = (len(keys) + PAGE - 1) // PAGE
    page = max(0, min(page, pages - 1))
    chunk = keys[page * PAGE : (page + 1) * PAGE]
    lines = [f"📝 <b>Тексты и кнопки</b> ({page + 1}/{pages})", "✅ — уже изменён тобой", ""]
    for k in chunk:
        lines.append(f"{'✅ ' if k in db.TEXTS else ''}<code>{k}</code> — {esc(REG[k][0])}")
    rows = []
    for i in range(0, len(chunk), 2):
        rows.append([btn(("✅ " if k in db.TEXTS else "") + k, f"adm_te:{k}") for k in chunk[i : i + 2]])
    nav = []
    if page > 0:
        nav.append(btn("◀️", f"adm_t:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("▶️", f"adm_t:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([btn("⬅️ Назад", "adm")])
    return V("\n".join(lines), kb(rows), None)


def text_edit_view(key: str, note: str = "") -> V:
    cur = raw(key)
    shown = esc(cur) if key.startswith("btn_") else cur
    hint = "Пришли новый текст." if key.startswith("btn_") else "Пришли новый текст — форматирование Telegram сохранится."
    text = (
        (f"{note}\n\n" if note else "")
        + f"<b>{key}</b>\n<i>{esc(REG[key][0])}</i>\n\nСейчас:\n{shown}\n\n{hint}"
    )
    page = list(REG).index(key) // PAGE
    rows = []
    if key in db.TEXTS:
        rows.append([btn("↩️ Сбросить к стандартному", f"adm_tr:{key}")])
    rows.append([btn("⬅️ К списку", f"adm_t:{page}")])
    return V(text, kb(rows), None)


def images_view() -> V:
    rows = [[btn(f"{'✅' if k in db.IMAGES else '⬜️'} {name}", f"adm_ie:{k}")] for k, name in IMAGE_SCREENS.items()]
    rows.append([btn("⬅️ Назад", "adm")])
    return V("🖼 <b>Картинки экранов</b>\n\nВыбери экран, к которому нужно прикрепить картинку.", kb(rows), None)


def image_edit_view(key: str) -> V:
    rows = []
    if key in db.IMAGES:
        rows.append([btn("🗑 Убрать картинку", f"adm_id:{key}")])
    rows.append([btn("⬅️ Назад", "adm_i")])
    return V(f"Экран: <b>{esc(IMAGE_SCREENS[key])}</b>\n\nПришли картинку (как фото).", kb(rows), None)


async def commands_view() -> V:
    cmds = await db.list_commands()
    rows = []
    for i in range(0, len(cmds), 2):
        rows.append([btn(f"/{c['name']}", f"adm_ce:{c['name']}") for c in cmds[i : i + 2]])
    rows.append([btn("➕ Новая команда", "adm_cn")])
    rows.append([btn("⬅️ Назад", "adm")])
    text = "⌨️ <b>Свои команды</b>\n\nБот будет отвечать на них заданным текстом и картинкой."
    if not cmds:
        text += "\n\nПока ни одной."
    return V(text, kb(rows), None)


def command_view(cmd: dict) -> V:
    text = (
        f"Команда <b>/{cmd['name']}</b>\n"
        f"Текст: {snippet(cmd['text'], 150) or '—'}\n"
        f"Картинка: {'есть' if cmd['photo'] else 'нет'}"
    )
    rows = [
        [btn("✏️ Изменить ответ", f"adm_cb:{cmd['name']}")],
        [btn("🗑 Удалить", f"adm_cd:{cmd['name']}")],
        [btn("⬅️ Назад", "adm_c")],
    ]
    return V(text, kb(rows), None)


def _ago(ts: float) -> str:
    if not ts:
        return "ещё не было"
    sec = int(time.time() - ts)
    return f"{sec} сек назад" if sec < 120 else f"{sec // 60} мин назад"


async def stats_view() -> V:
    s = await db.stats()
    h = poller.HEALTH
    twitch_mode = "официальный API" if config.USE_OFFICIAL_API else f"GraphQL без ключей (запрос №{tw.level})"
    size = os.path.getsize(config.DB_PATH) // 1024 if os.path.exists(config.DB_PATH) else 0
    uptime = int(time.time() - h["started"]) // 60
    lines = [
        "📊 <b>Статистика</b>",
        f"Пользователей: {s['users']} (за сутки: {s['users_day']})",
        f"Подключённых чатов: {s['chats']} (на паузе: {s['paused']})",
        f"Подписок на Twitch-каналы: {s['subs']} (уникальных каналов: {s['logins']})",
        f"Идёт стримов, о которых уже написали: {s['live']}",
        "",
        "🩺 <b>Состояние</b>",
        f"Twitch: {twitch_mode}",
        f"Последний успешный опрос: {_ago(h['last_ok'])}",
        f"Опросов: {h['polls']}, сбоев подряд: {h['fails']}",
        f"Сейчас в эфире (по Twitch): {h['live']}",
        f"База: {size} КБ, бот работает {uptime} мин",
    ]
    if h["last_error"]:
        lines.append(f"Последняя ошибка: <code>{esc(h['last_error'])}</code>")
    return V("\n".join(lines), kb([[btn("⬅️ Назад", "adm")]]), None)


# ── диагностика
@router.message(Command("status"), F.chat.type == ChatType.PRIVATE)
async def cmd_status(m: Message) -> None:
    if is_admin(m.from_user.id):
        await ui.show(m, await stats_view())


@router.message(Command("check"), F.chat.type == ChatType.PRIVATE)
async def cmd_check(m: Message) -> None:
    """/check ник — что бот видит у этого стримера на Twitch (удобно, когда что-то не так с названием или игрой)."""
    if not is_admin(m.from_user.id):
        return
    logins = parse_logins((m.text or "").partition(" ")[2])
    if not logins:
        await m.answer("Напиши ник: <code>/check nuslyaa</code>")
        return
    login = logins[0]
    try:
        user = await tw.user(login)
        live = await tw.streams([login]) if user else []
    except (httpx.HTTPError, RuntimeError) as e:
        await m.answer(f"Twitch не ответил: <code>{esc(str(e))}</code>")
        return
    if not user:
        await m.answer(f"Канала <b>{esc(login)}</b> на Twitch нет.")
        return
    lines = [f"<b>{esc(user['display_name'])}</b> (<code>{esc(login)}</code>)"]
    if not live:
        lines.append("Сейчас не в эфире.")
    else:
        s = live[0]
        lines += [
            "🔴 В эфире",
            f"Название: {esc(s['title']) if s['title'] else '⚠️ пусто'}",
            f"Игра: {esc(s['game_name']) if s['game_name'] else '⚠️ пусто'}",
            f"Началось: <code>{esc(str(s['started_at']))}</code>",
            f"Заставка: <code>{esc(s['thumbnail_url'])}</code>",
        ]
    lines.append(f"Режим Twitch: {'API' if config.USE_OFFICIAL_API else 'GraphQL №%d' % tw.level}")
    await m.answer("\n".join(lines), link_preview_options=ui.NO_PREVIEW)


# ── команда /admin
@router.message(Command("admin"), F.chat.type == ChatType.PRIVATE)
async def cmd_admin(m: Message, state: FSMContext) -> None:
    uid = m.from_user.id
    if not config.ADMIN_IDS:
        await m.answer(
            f"Админ ещё не назначен. Твой Telegram ID: <code>{uid}</code>\n\n"
            "Добавь его в переменную окружения <code>ADMIN_IDS</code> на хостинге и перезапусти бота."
        )
        return
    if not is_admin(uid):
        return
    await state.clear()
    await ui.show(m, home_view())


# ── кнопки админ-панели
@router.callback_query(F.data.startswith("adm"))
async def on_admin_callback(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    toast = ""
    try:
        if not is_admin(cb.from_user.id):
            toast = "Нет доступа"
        else:
            toast = (await route(cb, state, bot)) or ""
    except Exception:
        log.exception("admin callback %s failed", cb.data)
        toast = "Что-то пошло не так"
    with suppress(TelegramAPIError):
        await cb.answer(toast or None)


async def route(cb: CallbackQuery, state: FSMContext, bot: Bot) -> str | None:
    if not isinstance(cb.message, Message):
        return "Сообщение устарело, нажми /admin"
    action, arg = (str(cb.data).split(":", 1) + [""])[:2]

    if action == "adm":
        await state.clear()
        return await ui.show(cb, home_view())

    # тексты
    if action == "adm_t":
        await state.clear()
        return await ui.show(cb, texts_view(int(arg) if arg.isdigit() else 0))
    if action == "adm_te":
        if arg not in REG:
            return "Нет такого текста"
        await state.set_state(Adm.text)
        await state.update_data(key=arg)
        return await ui.show(cb, text_edit_view(arg))
    if action == "adm_tr":
        if arg not in REG:
            return "Нет такого текста"
        await db.del_text(arg)
        await ui.show(cb, text_edit_view(arg))
        return "Сброшено"

    # картинки
    if action == "adm_i":
        await state.clear()
        return await ui.show(cb, images_view())
    if action == "adm_ie":
        if arg not in IMAGE_SCREENS:
            return "Нет такого экрана"
        await state.set_state(Adm.image)
        await state.update_data(key=arg)
        return await ui.show(cb, image_edit_view(arg))
    if action == "adm_id":
        await db.del_image(arg)
        await state.clear()
        await ui.show(cb, images_view())
        return "Картинка убрана"

    # свои команды
    if action == "adm_c":
        await state.clear()
        return await ui.show(cb, await commands_view())
    if action == "adm_cn":
        await state.set_state(Adm.cmd_name)
        rows = [[btn("Отмена", "adm_c")]]
        return await ui.show(cb, V("Пришли название команды латиницей, без «/» (например: <code>rules</code>).", kb(rows), None))
    if action == "adm_ce":
        cmd = await db.get_command(arg)
        return await ui.show(cb, command_view(cmd)) if cmd else "Команда не найдена"
    if action == "adm_cb":
        if not await db.get_command(arg):
            return "Команда не найдена"
        await state.set_state(Adm.cmd_body)
        await state.update_data(name=arg)
        rows = [[btn("Отмена", "adm_c")]]
        return await ui.show(cb, V(f"Пришли ответ для /{esc(arg)}: текст или картинку с подписью.", kb(rows), None))
    if action == "adm_cd":
        await db.del_command(arg)
        await refresh_commands(bot)
        await ui.show(cb, await commands_view())
        return "Удалено"

    # статистика
    if action == "adm_s":
        await state.clear()
        return await ui.show(cb, await stats_view())

    # рассылка
    if action == "adm_b":
        await state.set_state(Adm.broadcast)
        rows = [[btn("Отмена", "adm")]]
        text = "📣 Пришли сообщение для рассылки (текст или картинку с подписью). Получат все, кто запускал бота."
        return await ui.show(cb, V(text, kb(rows), None))
    if action == "adm_bgo":
        data = await state.get_data()
        await state.clear()
        if "mid" not in data:
            return "Нечего отправлять"
        task = asyncio.create_task(_broadcast(bot, cb.from_user.id, data["src"], data["mid"]))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        await ui.show(cb, V("📣 Рассылка запущена. Когда закончу, пришлю итог.", kb([[btn("⬅️ Назад", "adm")]]), None))
        return None
    return None


async def _broadcast(bot: Bot, admin_id: int, src_chat: int, mid: int) -> None:
    ok = failed = 0
    for uid in await db.all_user_ids():
        for attempt in range(2):
            try:
                await bot.copy_message(chat_id=uid, from_chat_id=src_chat, message_id=mid)
                ok += 1
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
            except (TelegramForbiddenError, TelegramAPIError):
                failed += 1
                break
        await asyncio.sleep(0.05)
    with suppress(TelegramAPIError):
        await bot.send_message(admin_id, f"📣 Рассылка завершена. Доставлено: {ok}, не доставлено: {failed}.")


# ── ввод админа
@router.message(Adm.text)
async def on_text(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    key = (await state.get_data()).get("key")
    if key not in REG or not m.text:
        await m.answer("Пришли текстом.")
        return
    is_button = key.startswith("btn_")
    value = m.text.strip() if is_button else m.html_text
    if len(value) > (64 if is_button else 3500):
        await m.answer("Слишком длинно.")
        return
    await db.set_text(key, value)
    await state.clear()
    await ui.show(m, text_edit_view(key, "✅ Сохранено"))


@router.message(Adm.image)
async def on_image(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    key = (await state.get_data()).get("key")
    if key not in IMAGE_SCREENS or not m.photo:
        await m.answer("Пришли картинку (как фото, не файлом).")
        return
    await db.set_image(key, m.photo[-1].file_id)
    await state.clear()
    await m.answer("✅ Картинка сохранена")
    await ui.show(m, images_view())


@router.message(Adm.cmd_name)
async def on_cmd_name(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    name = (m.text or "").strip().lstrip("/").lower()
    if not re.fullmatch(r"[a-z0-9_]{1,32}", name):
        await m.answer("Название — только латиница, цифры и «_», до 32 символов.")
        return
    if name in RESERVED:
        await m.answer("Это название занято стандартной командой.")
        return
    await state.set_state(Adm.cmd_body)
    await state.update_data(name=name)
    await m.answer(f"Теперь пришли ответ для /{name}: текст или картинку с подписью.")


@router.message(Adm.cmd_body)
async def on_cmd_body(m: Message, bot: Bot, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    name = (await state.get_data()).get("name")
    text = m.html_text if (m.text or m.caption) else ""
    photo = m.photo[-1].file_id if m.photo else ""
    if not name or not (text or photo):
        await m.answer("Пришли текст или картинку.")
        return
    await db.set_command(name, text, photo)
    await refresh_commands(bot)
    await state.clear()
    await m.answer(f"✅ Команда /{name} сохранена")
    await ui.show(m, await commands_view())


@router.message(Adm.broadcast)
async def on_broadcast(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    if not (m.text or m.photo):
        await m.answer("Пришли текст или картинку с подписью.")
        return
    await state.update_data(src=m.chat.id, mid=m.message_id)
    n = len(await db.all_user_ids())
    rows = [[btn(f"📣 Отправить ({n})", "adm_bgo")], [btn("Отмена", "adm")]]
    await ui.show(m, V(f"Отправить это сообщение {n} пользователям?", kb(rows), None))

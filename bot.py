"""Telegram-бот оповещений о стримах Twitch.

Шаблон оповещения:
    {title}
    {game}

    {url}

    {подвал}   <- редактируется для каждого канала/чата отдельно

К одному каналу/чату можно привязать много Twitch-аккаунтов.
Ключи Twitch необязательны: без них бот использует неофициальный GraphQL-запрос.
"""
import asyncio
import html
import logging
import os
import re
import time
from contextlib import suppress

import aiosqlite
import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

BOT_TOKEN = os.environ["BOT_TOKEN"]
# Ключи Twitch необязательны. Есть оба — работаем через официальный API (Helix);
# нет — через неофициальный GraphQL-запрос, которым пользуется сам сайт twitch.tv.
TWITCH_CLIENT_ID = os.getenv("TWITCH_CLIENT_ID", "").strip()
TWITCH_CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
USE_OFFICIAL_API = bool(TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET)
GQL_URL = "https://gql.twitch.tv/gql"
GQL_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # публичный Client-Id веб-клиента twitch.tv
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "45"))
MAX_LOGINS_PER_CHAT = int(os.getenv("MAX_LOGINS_PER_CHAT", "50"))
DB_PATH = os.getenv("DB_PATH", "bot.db")
END_GRACE_POLLS = 3  # сколько опросов подряд стрим должен отсутствовать, чтобы считаться завершённым
MAX_FOOTER_LEN = 500

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("twitch-bot")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(
    chat_id       INTEGER PRIMARY KEY,
    owner_id      INTEGER NOT NULL,
    title         TEXT    NOT NULL,
    footer        TEXT    NOT NULL DEFAULT '',
    send_photo    INTEGER NOT NULL DEFAULT 1,
    watch_button  INTEGER NOT NULL DEFAULT 1,
    delete_on_end INTEGER NOT NULL DEFAULT 0,
    silent        INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS subs(
    chat_id INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE,
    login   TEXT    NOT NULL,
    name    TEXT    NOT NULL,
    PRIMARY KEY(chat_id, login)
);
CREATE TABLE IF NOT EXISTS sent(
    chat_id    INTEGER NOT NULL,
    login      TEXT    NOT NULL,
    stream_id  TEXT    NOT NULL,
    message_id INTEGER,
    ended      INTEGER NOT NULL DEFAULT 0,
    created    INTEGER NOT NULL,
    PRIMARY KEY(chat_id, login, stream_id)
);
"""

TOGGLES = {
    "send_photo": "🖼 Картинка стрима",
    "watch_button": "▶️ Кнопка «Смотреть»",
    "delete_on_end": "🗑 Удалять после конца стрима",
    "silent": "🔕 Без звука",
}

db: aiosqlite.Connection
tw: "Twitch"
router = Router()
missing: dict[tuple[str, str], int] = {}


# ───────────────────────── база ─────────────────────────
async def q(sql: str, args: tuple = ()) -> list[dict]:
    async with db.execute(sql, args) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def x(sql: str, args: tuple = ()) -> int:
    cur = await db.execute(sql, args)
    await db.commit()
    return cur.rowcount


async def get_own(chat_id: int, uid: int) -> dict | None:
    rows = await q("SELECT * FROM chats WHERE chat_id=? AND owner_id=?", (chat_id, uid))
    return rows[0] if rows else None


async def purge_chat(chat_id: int) -> None:
    await x("DELETE FROM subs WHERE chat_id=?", (chat_id,))
    await x("DELETE FROM sent WHERE chat_id=?", (chat_id,))
    await x("DELETE FROM chats WHERE chat_id=?", (chat_id,))


# ───────────────────────── Twitch ─────────────────────────
class Twitch:
    """Клиент Twitch. Снаружи два метода: user(login) и streams(logins).
    Формат ответа одинаковый для обоих режимов (официальный Helix и неофициальный GraphQL)."""

    def __init__(self) -> None:
        self.http = httpx.AsyncClient(timeout=15)
        self.token: str | None = None

    # ── официальный API
    async def _auth(self) -> None:
        r = await self.http.post(
            "https://id.twitch.tv/oauth2/token",
            data={
                "client_id": TWITCH_CLIENT_ID,
                "client_secret": TWITCH_CLIENT_SECRET,
                "grant_type": "client_credentials",
            },
        )
        r.raise_for_status()
        self.token = r.json()["access_token"]

    async def _helix(self, path: str, params: list[tuple[str, str]]) -> list[dict]:
        if not self.token:
            await self._auth()
        for _ in range(2):
            r = await self.http.get(
                f"https://api.twitch.tv/helix/{path}",
                params=params,
                headers={"Client-Id": TWITCH_CLIENT_ID, "Authorization": f"Bearer {self.token}"},
            )
            if r.status_code == 401:
                await self._auth()
                continue
            r.raise_for_status()
            return r.json()["data"]
        raise RuntimeError("Twitch auth failed")

    # ── неофициальный GraphQL (без ключей)
    async def _gql(self, query: str, variables: dict) -> dict:
        r = await self.http.post(
            GQL_URL,
            json={"query": query, "variables": variables},
            headers={"Client-Id": GQL_CLIENT_ID},
        )
        r.raise_for_status()
        body = r.json()
        if isinstance(body, dict) and body.get("errors"):
            raise RuntimeError(f"Twitch GraphQL: {body['errors'][0].get('message')}")
        return body["data"]

    # ── публичные методы
    async def user(self, login: str) -> dict | None:
        if USE_OFFICIAL_API:
            data = await self._helix("users", [("login", login)])
            return data[0] if data else None
        data = await self._gql(
            "query($login: String!) { user(login: $login) { login displayName } }",
            {"login": login},
        )
        u = data.get("user")
        return {"login": u["login"], "display_name": u["displayName"]} if u else None

    async def streams(self, logins: list[str]) -> list[dict]:
        out: list[dict] = []
        if USE_OFFICIAL_API:
            for i in range(0, len(logins), 100):
                params = [("user_login", l) for l in logins[i : i + 100]]
                params += [("type", "live"), ("first", "100")]
                out += await self._helix("streams", params)
            return out

        query = """
        query($logins: [String!]!) {
          users(logins: $logins) {
            login
            stream {
              id
              title
              createdAt
              game { name }
              previewImageURL(width: 1280, height: 720)
            }
          }
        }"""
        for i in range(0, len(logins), 30):
            data = await self._gql(query, {"logins": logins[i : i + 30]})
            for u in data.get("users") or []:
                st = (u or {}).get("stream")
                if not st:
                    continue
                out.append(
                    {
                        "id": str(st["id"]),
                        "user_login": u["login"],
                        "title": st.get("title") or "",
                        "game_name": (st.get("game") or {}).get("name") or "",
                        "started_at": st.get("createdAt"),
                        "thumbnail_url": st.get("previewImageURL")
                        or f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{u['login']}-{{width}}x{{height}}.jpg",
                    }
                )
        return out


LOGIN_RE = re.compile(r"^[a-z0-9_]{3,25}$")


def parse_logins(text: str) -> list[str]:
    out: list[str] = []
    for tok in re.split(r"[\s,;]+", text.strip().lower()):
        tok = re.sub(r"^(https?://)?(www\.|m\.)?twitch\.tv/", "", tok).strip("@/")
        tok = tok.split("/")[0].split("?")[0]
        if LOGIN_RE.match(tok) and tok not in out:
            out.append(tok)
    return out


async def fetch_thumb(s: dict, retries: int = 3) -> bytes | None:
    base = s["thumbnail_url"].replace("{width}", "1280").replace("{height}", "720")
    for attempt in range(retries):
        try:
            r = await tw.http.get(f"{base}?t={int(time.time())}", follow_redirects=True)
            ok = (
                r.status_code == 200
                and "404_preview" not in str(r.url)
                and r.headers.get("content-type", "").startswith("image")
            )
            if ok:
                return r.content
        except httpx.HTTPError:
            pass
        if attempt < retries - 1:
            await asyncio.sleep(4)  # превью на старте стрима может быть ещё не готово
    return None


# ───────────────────────── оповещения ─────────────────────────
def build_text(chat: dict, s: dict) -> str:
    url = f"https://twitch.tv/{s['user_login']}"
    title = html.escape((s.get("title") or "")[:200])
    game = html.escape(s.get("game_name") or "")
    head = "\n".join(p for p in (title, game) if p)
    text = f"{head}\n\n{url}" if head else url
    if chat["footer"]:
        text += f"\n\n{chat['footer']}"
    return text


async def send_notification(
    bot: Bot, chat: dict, s: dict, thumb: bytes | None, target: int | None = None
) -> int:
    text = build_text(chat, s)
    markup = None
    if chat["watch_button"]:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="▶️ Смотреть", url=f"https://twitch.tv/{s['user_login']}")]
            ]
        )
    kw = dict(
        chat_id=target or chat["chat_id"],
        disable_notification=bool(chat["silent"]),
        reply_markup=markup,
    )
    if chat["send_photo"] and thumb and len(text) <= 1024:
        try:
            m = await bot.send_photo(photo=BufferedInputFile(thumb, "preview.jpg"), caption=text, **kw)
            return m.message_id
        except TelegramBadRequest:
            log.exception("send_photo failed, falling back to text")
    m = await bot.send_message(text=text, **kw)
    return m.message_id


async def poll_once(bot: Bot) -> None:
    logins = [r["login"] for r in await q("SELECT DISTINCT login FROM subs")]
    if not logins:
        return
    live = {s["user_login"]: s for s in await tw.streams(logins)}  # при ошибке API цикл просто пропускается

    # 1) новые стримы → оповещения
    for login, s in live.items():
        chats = await q(
            """SELECT c.* FROM chats c JOIN subs b ON b.chat_id = c.chat_id
               WHERE b.login = ? AND NOT EXISTS (
                   SELECT 1 FROM sent x WHERE x.chat_id = c.chat_id AND x.login = ? AND x.stream_id = ?)""",
            (login, login, s["id"]),
        )
        if not chats:
            continue
        thumb = await fetch_thumb(s) if any(c["send_photo"] for c in chats) else None
        for chat in chats:
            mid: int | None
            try:
                mid = await send_notification(bot, chat, s, thumb)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                continue  # попробуем на следующем опросе
            except TelegramForbiddenError:
                log.warning("бот потерял доступ к %s — чат отключён", chat["chat_id"])
                await purge_chat(chat["chat_id"])
                continue
            except TelegramAPIError:
                log.exception("не удалось отправить в %s", chat["chat_id"])
                mid = None  # запоминаем, чтобы не повторять бесконечно
            await x(
                "INSERT OR IGNORE INTO sent(chat_id, login, stream_id, message_id, created) VALUES(?,?,?,?,?)",
                (chat["chat_id"], login, s["id"], mid, int(time.time())),
            )
            await asyncio.sleep(0.05)

    # 2) завершённые стримы → (опционально) удаляем оповещения
    ended: list[tuple[str, str]] = []
    for r in await q("SELECT DISTINCT login, stream_id FROM sent WHERE ended = 0"):
        key = (r["login"], r["stream_id"])
        cur = live.get(r["login"])
        if cur and cur["id"] == r["stream_id"]:
            missing.pop(key, None)
            continue
        missing[key] = missing.get(key, 0) + 1
        if missing[key] >= END_GRACE_POLLS:
            missing.pop(key)
            ended.append(key)
    for login, sid in ended:
        rows = await q(
            """SELECT s.chat_id, s.message_id, c.delete_on_end FROM sent s
               LEFT JOIN chats c ON c.chat_id = s.chat_id WHERE s.login = ? AND s.stream_id = ?""",
            (login, sid),
        )
        for r in rows:
            if r["delete_on_end"] and r["message_id"]:
                with suppress(TelegramAPIError):
                    await bot.delete_message(r["chat_id"], r["message_id"])
        await x("UPDATE sent SET ended = 1 WHERE login = ? AND stream_id = ?", (login, sid))

    await x("DELETE FROM sent WHERE ended = 1 AND created < ?", (int(time.time()) - 30 * 86400,))


async def poll_loop(bot: Bot) -> None:
    while True:
        try:
            await poll_once(bot)
        except Exception:
            log.exception("опрос Twitch не удался")
        await asyncio.sleep(POLL_SECONDS)


# ───────────────────────── интерфейс ─────────────────────────
class St(StatesGroup):
    connect = State()
    add = State()
    footer = State()


async def show(target: Message | CallbackQuery, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    if isinstance(target, CallbackQuery):
        with suppress(TelegramBadRequest):  # "message is not modified"
            await target.message.edit_text(text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


async def home_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    chats = await q("SELECT * FROM chats WHERE owner_id=? ORDER BY title", (uid,))
    b = InlineKeyboardBuilder()
    for c in chats:
        b.button(text=c["title"], callback_data=f"c:{c['chat_id']}")
    b.button(text="➕ Подключить канал / чат", callback_data="conn")
    b.adjust(1)
    text = "Я присылаю оповещения о начале стримов Twitch в твои Telegram-каналы и чаты.\n\n"
    text += "Выбери, что настроить:" if chats else "Для начала подключи канал или чат."
    return text, b.as_markup()


async def chat_view(chat: dict) -> tuple[str, InlineKeyboardMarkup]:
    cid = chat["chat_id"]
    n = (await q("SELECT COUNT(*) AS n FROM subs WHERE chat_id=?", (cid,)))[0]["n"]
    text = (
        f"<b>{html.escape(chat['title'])}</b>\n"
        f"Twitch-каналов: {n}\n\n"
        "Шаблон оповещения:\n"
        "<code>{title}\n{game}\n\n{url}\n\n{подвал}</code>\n\n"
        f"Подвал: {chat['footer'] or '—'}"
    )
    b = InlineKeyboardBuilder()
    b.button(text="➕ Добавить Twitch-каналы", callback_data=f"add:{cid}")
    b.button(text=f"📋 Список каналов ({n})", callback_data=f"list:{cid}")
    b.button(text="✏️ Изменить подвал", callback_data=f"foot:{cid}")
    for field, label in TOGGLES.items():
        b.button(text=f"{'✅' if chat[field] else '⬜️'} {label}", callback_data=f"tg:{cid}:{field}")
    b.button(text="👀 Предпросмотр", callback_data=f"prev:{cid}")
    b.button(text="🔌 Отключить чат", callback_data=f"rm:{cid}")
    b.button(text="⬅️ Назад", callback_data="home")
    b.adjust(1, 1, 1, 1, 1, 1, 1, 1, 1, 1)
    return text, b.as_markup()


async def resolve_and_check(bot: Bot, ident: int | str, uid: int) -> tuple[int | None, str, str | None]:
    """Возвращает (chat_id, название, ошибка)."""
    if ident == uid:
        return uid, "Личные сообщения", None
    try:
        chat = await bot.get_chat(ident)
        user = await bot.get_chat_member(chat.id, uid)
        if user.status not in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR):
            return None, "", "Ты не админ этого чата."
        me = await bot.get_chat_member(chat.id, bot.id)
        if chat.type == ChatType.CHANNEL:
            if me.status != ChatMemberStatus.ADMINISTRATOR or not getattr(me, "can_post_messages", False):
                return None, "", "Сделай бота админом канала с правом публикации сообщений."
        elif me.status not in (
            ChatMemberStatus.CREATOR,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.MEMBER,
        ):
            return None, "", "Бота нет в этом чате."
        return chat.id, chat.title or chat.full_name, None
    except TelegramAPIError:
        return None, "", "Не удалось найти чат. Добавь бота в него (в канал — админом) и попробуй снова."


async def save_chat(chat_id: int, title: str, uid: int) -> bool:
    existing = await q("SELECT owner_id FROM chats WHERE chat_id=?", (chat_id,))
    if existing and existing[0]["owner_id"] != uid:
        return False
    await x(
        "INSERT INTO chats(chat_id, owner_id, title) VALUES(?,?,?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
        (chat_id, uid, title),
    )
    return True


# ── главное меню
@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
@router.message(Command("settings"), F.chat.type == ChatType.PRIVATE)
async def cmd_start(m: Message, state: FSMContext) -> None:
    await state.clear()
    text, kb = await home_view(m.from_user.id)
    await show(m, text, kb)


@router.callback_query(F.data == "home")
async def cb_home(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text, kb = await home_view(cb.from_user.id)
    await show(cb, text, kb)
    await cb.answer()


# ── подключение чата
@router.callback_query(F.data == "conn")
async def cb_conn(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(St.connect)
    kb = InlineKeyboardBuilder().button(text="Отмена", callback_data="home").as_markup()
    await show(
        cb,
        "Сначала добавь меня в канал админом с правом публикации.\n\n"
        "Потом перешли сюда <b>любое сообщение из канала</b> или пришли его @username / id.\n"
        "Чтобы получать оповещения в личку — напиши <code>me</code>.\n"
        "Для группы: добавь меня в группу и отправь там /connect.",
        kb,
    )
    await cb.answer()


@router.message(St.connect)
async def on_connect(m: Message, state: FSMContext, bot: Bot) -> None:
    ident: int | str | None = None
    if m.forward_origin and m.forward_origin.type == "channel":
        ident = m.forward_origin.chat.id
    elif m.text:
        t = m.text.strip()
        if t.lower() in ("me", "я"):
            ident = m.from_user.id
        elif t.lstrip("-").isdigit():
            ident = int(t)
        else:
            t = re.sub(r"^https?://t\.me/", "", t).lstrip("@")
            ident = f"@{t}"
    if ident is None:
        await m.answer("Перешли сообщение из канала или пришли @username.")
        return
    chat_id, title, err = await resolve_and_check(bot, ident, m.from_user.id)
    if err:
        await m.answer(f"⚠️ {err}")
        return
    if not await save_chat(chat_id, title, m.from_user.id):
        await m.answer("⚠️ Этот чат уже подключён другим пользователем.")
        return
    await state.clear()
    chat = await get_own(chat_id, m.from_user.id)
    text, kb = await chat_view(chat)
    await m.answer(f"✅ Подключено: {html.escape(title)}")
    await m.answer(text, reply_markup=kb)


@router.message(Command("connect"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def cmd_connect_group(m: Message, bot: Bot) -> None:
    if not m.from_user:
        return
    chat_id, title, err = await resolve_and_check(bot, m.chat.id, m.from_user.id)
    if err:
        await m.reply(f"⚠️ {err}")
        return
    if not await save_chat(chat_id, title, m.from_user.id):
        await m.reply("⚠️ Этот чат уже подключён другим пользователем.")
        return
    await m.reply("✅ Чат подключён. Настройки — в личке со мной: /settings")


# ── меню чата
@router.callback_query(F.data.startswith("c:"))
async def cb_chat(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    chat = await get_own(int(cb.data.split(":")[1]), cb.from_user.id)
    if not chat:
        await cb.answer("Чат не найден", show_alert=True)
        return
    text, kb = await chat_view(chat)
    await show(cb, text, kb)
    await cb.answer()


@router.callback_query(F.data.startswith("tg:"))
async def cb_toggle(cb: CallbackQuery) -> None:
    _, cid, field = cb.data.split(":")
    chat = await get_own(int(cid), cb.from_user.id)
    if not chat or field not in TOGGLES:
        await cb.answer("Ошибка", show_alert=True)
        return
    await x(f"UPDATE chats SET {field} = 1 - {field} WHERE chat_id=?", (chat["chat_id"],))
    text, kb = await chat_view(await get_own(chat["chat_id"], cb.from_user.id))
    await show(cb, text, kb)
    await cb.answer()


# ── добавление Twitch-каналов
@router.callback_query(F.data.startswith("add:"))
async def cb_add(cb: CallbackQuery, state: FSMContext) -> None:
    cid = int(cb.data.split(":")[1])
    if not await get_own(cid, cb.from_user.id):
        await cb.answer("Чат не найден", show_alert=True)
        return
    await state.set_state(St.add)
    await state.update_data(chat_id=cid)
    kb = InlineKeyboardBuilder().button(text="Отмена", callback_data=f"c:{cid}").as_markup()
    await show(
        cb,
        "Пришли ники или ссылки на Twitch-каналы — можно сразу несколько, через пробел, запятую или с новой строки.\n\n"
        "<i>Например: shroud, https://twitch.tv/pokimane</i>",
        kb,
    )
    await cb.answer()


@router.message(St.add, F.text)
async def on_add(m: Message, state: FSMContext) -> None:
    cid = (await state.get_data())["chat_id"]
    chat = await get_own(cid, m.from_user.id)
    if not chat:
        await state.clear()
        return
    logins = parse_logins(m.text)
    if not logins:
        await m.answer("Не нашёл ников. Пришли ник или ссылку на канал.")
        return
    count = (await q("SELECT COUNT(*) AS n FROM subs WHERE chat_id=?", (cid,)))[0]["n"]
    added, dup, bad = [], [], []
    for login in logins:
        if count + len(added) >= MAX_LOGINS_PER_CHAT:
            bad.append(f"{login} (лимит {MAX_LOGINS_PER_CHAT})")
            continue
        try:
            u = await tw.user(login)
        except (httpx.HTTPError, RuntimeError):
            bad.append(f"{login} (ошибка Twitch)")
            continue
        if not u:
            bad.append(f"{login} (не найден)")
            continue
        if await x("INSERT OR IGNORE INTO subs(chat_id, login, name) VALUES(?,?,?)", (cid, login, u["display_name"])):
            added.append(u["display_name"])
        else:
            dup.append(u["display_name"])
    await state.clear()
    lines = []
    if added:
        lines.append("✅ Добавлено: " + ", ".join(added))
    if dup:
        lines.append("ℹ️ Уже были: " + ", ".join(dup))
    if bad:
        lines.append("⚠️ Не добавлено: " + ", ".join(bad))
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Ещё", callback_data=f"add:{cid}")
    kb.button(text="⬅️ К настройкам", callback_data=f"c:{cid}")
    kb.adjust(2)
    await m.answer(html.escape("\n".join(lines)), reply_markup=kb.as_markup())


# ── список / удаление Twitch-каналов
@router.callback_query(F.data.startswith("list:"))
async def cb_list(cb: CallbackQuery) -> None:
    cid = int(cb.data.split(":")[1])
    if not await get_own(cid, cb.from_user.id):
        await cb.answer("Чат не найден", show_alert=True)
        return
    subs = await q("SELECT login, name FROM subs WHERE chat_id=? ORDER BY login", (cid,))
    b = InlineKeyboardBuilder()
    for s in subs:
        b.button(text=f"❌ {s['name']}", callback_data=f"del:{cid}:{s['login']}")
    b.adjust(2)
    b.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"c:{cid}"))
    text = "Нажми на канал, чтобы удалить его из оповещений:" if subs else "Каналов пока нет."
    await show(cb, text, b.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("del:"))
async def cb_del(cb: CallbackQuery) -> None:
    _, cid, login = cb.data.split(":")
    if not await get_own(int(cid), cb.from_user.id):
        await cb.answer("Чат не найден", show_alert=True)
        return
    await x("DELETE FROM subs WHERE chat_id=? AND login=?", (int(cid), login))
    cb.data = f"list:{cid}"
    await cb_list(cb)


# ── подвал
@router.callback_query(F.data.startswith("foot:"))
async def cb_footer(cb: CallbackQuery, state: FSMContext) -> None:
    cid = int(cb.data.split(":")[1])
    if not await get_own(cid, cb.from_user.id):
        await cb.answer("Чат не найден", show_alert=True)
        return
    await state.set_state(St.footer)
    await state.update_data(chat_id=cid)
    kb = InlineKeyboardBuilder()
    kb.button(text="🧹 Убрать подвал", callback_data=f"footclr:{cid}")
    kb.button(text="Отмена", callback_data=f"c:{cid}")
    kb.adjust(1)
    await show(
        cb,
        "Пришли текст подвала — он добавляется в конец каждого оповещения.\n"
        "Работает форматирование Telegram: жирный, курсив, ссылки, спойлеры и т. д.\n"
        f"Максимум {MAX_FOOTER_LEN} символов.",
        kb.as_markup(),
    )
    await cb.answer()


@router.message(St.footer, F.text)
async def on_footer(m: Message, state: FSMContext) -> None:
    cid = (await state.get_data())["chat_id"]
    chat = await get_own(cid, m.from_user.id)
    if not chat:
        await state.clear()
        return
    footer = m.html_text
    if len(footer) > MAX_FOOTER_LEN:
        await m.answer(f"Слишком длинно ({len(footer)}). Максимум {MAX_FOOTER_LEN}.")
        return
    await x("UPDATE chats SET footer=? WHERE chat_id=?", (footer, cid))
    await state.clear()
    text, kb = await chat_view(await get_own(cid, m.from_user.id))
    await m.answer("✅ Подвал сохранён")
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("footclr:"))
async def cb_footer_clear(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    cid = int(cb.data.split(":")[1])
    if not await get_own(cid, cb.from_user.id):
        await cb.answer("Чат не найден", show_alert=True)
        return
    await x("UPDATE chats SET footer='' WHERE chat_id=?", (cid,))
    text, kb = await chat_view(await get_own(cid, cb.from_user.id))
    await show(cb, text, kb)
    await cb.answer("Подвал убран")


# ── предпросмотр (приходит тебе в личку, а не в канал)
@router.callback_query(F.data.startswith("prev:"))
async def cb_preview(cb: CallbackQuery, bot: Bot) -> None:
    cid = int(cb.data.split(":")[1])
    chat = await get_own(cid, cb.from_user.id)
    if not chat:
        await cb.answer("Чат не найден", show_alert=True)
        return
    subs = await q("SELECT login FROM subs WHERE chat_id=? LIMIT 1", (cid,))
    login = subs[0]["login"] if subs else "twitch"
    sample = {
        "user_login": login,
        "title": "Название стрима",
        "game_name": "Just Chatting",
        "thumbnail_url": f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-{{width}}x{{height}}.jpg",
    }
    thumb = await fetch_thumb(sample, retries=1) if chat["send_photo"] else None
    try:
        await send_notification(bot, chat, sample, thumb, target=cb.from_user.id)
    except TelegramAPIError:
        log.exception("preview failed")
        await cb.answer("Не получилось отправить предпросмотр", show_alert=True)
        return
    await cb.answer("Предпросмотр отправлен")


# ── отключение чата
@router.callback_query(F.data.startswith("rm:"))
async def cb_remove(cb: CallbackQuery) -> None:
    cid = int(cb.data.split(":")[1])
    if not await get_own(cid, cb.from_user.id):
        await cb.answer("Чат не найден", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, отключить", callback_data=f"rmok:{cid}")
    kb.button(text="Отмена", callback_data=f"c:{cid}")
    kb.adjust(2)
    await show(cb, "Отключить чат? Список Twitch-каналов и подвал будут удалены.", kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("rmok:"))
async def cb_remove_ok(cb: CallbackQuery) -> None:
    cid = int(cb.data.split(":")[1])
    if await get_own(cid, cb.from_user.id):
        await purge_chat(cid)
    text, kb = await home_view(cb.from_user.id)
    await show(cb, text, kb)
    await cb.answer("Отключено")


# ───────────────────────── запуск ─────────────────────────
async def main() -> None:
    global db, tw
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA foreign_keys = ON")
    await db.executescript(SCHEMA)
    tw = Twitch()
    log.info("Twitch: %s", "официальный API (Helix)" if USE_OFFICIAL_API else "неофициальный GraphQL (без ключей)")

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    poller = asyncio.create_task(poll_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        poller.cancel()
        await tw.http.aclose()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

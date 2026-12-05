"""Фоновая проверка Twitch: новые стримы -> посты, смена игры/названия, закончившиеся стримы."""
import asyncio
import datetime as dt
import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter

import config
import db
from notify import edit_post, finish_post, notify_owner, pin, send_change, send_post
from render import build_post, esc
from twitch import fetch_thumb, tw

log = logging.getLogger("poller")
missing: dict[tuple[str, str], int] = {}
pending: dict[tuple, tuple] = {}  # (чат, канал, стрим) -> новые (название, игра), ждём подтверждения следующим опросом

PREVIEW_WAIT_SECONDS = 240  # столько ждём готовую заставку у только что начавшегося стрима
ALERT_AFTER_FAILS = 5       # столько неудачных опросов Twitch подряд — и админу уходит тревога
ACCESS_FAILS_TO_PAUSE = 2   # столько раз подряд бот не смог написать в чат — ставим чат на паузу

HEALTH = {"started": time.time(), "last_ok": 0.0, "last_error": "", "fails": 0, "polls": 0, "live": 0, "alerted": False}


def _ts(iso) -> int:
    try:
        return int(dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return 0


async def poll_once(bot: Bot) -> None:
    logins = [r["login"] for r in await db.q("SELECT DISTINCT login FROM subs")]
    if not logins:
        return
    live = {s["user_login"]: s for s in await tw.streams(logins)}  # при ошибке Twitch цикл просто пропускается
    HEALTH["live"] = len(live)

    await announce_new(bot, live)
    await track_changes(bot, live)
    await finish_ended(bot, live)
    await db.x("DELETE FROM sent WHERE ended = 1 AND created < ?", (int(time.time()) - 30 * 86400,))


# ── 1) новые стримы -> посты
async def announce_new(bot: Bot, live: dict) -> None:
    for login, s in live.items():
        chats = await db.q(
            """SELECT c.* FROM chats c JOIN subs b ON b.chat_id = c.chat_id
               WHERE b.login = ? AND c.paused = 0 AND NOT EXISTS (
                   SELECT 1 FROM sent x WHERE x.chat_id = c.chat_id AND x.login = ? AND x.stream_id = ?)""",
            (login, login, s["id"]),
        )
        if not chats:
            continue
        started = _ts(s.get("started_at")) or int(time.time())

        thumb = None
        if any(c["image_mode"] == 1 for c in chats):
            thumb = await fetch_thumb(s)
            if thumb is None and time.time() - started < PREVIEW_WAIT_SECONDS:
                # стрим только начался и заставка ещё не готова: тем, кому нужна картинка, напишем на следующем опросе
                chats = [c for c in chats if c["image_mode"] != 1]

        for chat in chats:
            try:
                mid, body, is_photo = await send_post(bot, chat, s, thumb)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                continue  # повторим на следующем опросе
            except TelegramForbiddenError:
                fails = chat["fail_count"] + 1
                log.warning("бот не может писать в %s (%d)", chat["chat_id"], fails)
                if fails >= ACCESS_FAILS_TO_PAUSE:
                    await db.set_chat(chat["chat_id"], paused=1, fail_count=0)  # данные не удаляем, владелец сам включит
                    await notify_owner(bot, chat)
                else:
                    await db.set_chat(chat["chat_id"], fail_count=fails)
                continue
            except TelegramAPIError:
                log.exception("не удалось отправить пост в %s", chat["chat_id"])
                mid, body, is_photo = None, "", False  # запоминаем, чтобы не повторять бесконечно
            await db.x(
                "INSERT OR IGNORE INTO sent(chat_id, login, stream_id, message_id, created, body, is_photo, title, game, started) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    chat["chat_id"], login, s["id"], mid, int(time.time()), body, int(is_photo),
                    (s.get("title") or "").strip(), (s.get("game_name") or "").strip(), started,
                ),
            )
            if chat["fail_count"]:
                await db.set_chat(chat["chat_id"], fail_count=0)
            if mid and chat["pin"]:
                await pin(bot, chat["chat_id"], mid)
            await asyncio.sleep(0.05)


# ── 2) стример сменил название или игру
async def track_changes(bot: Bot, live: dict) -> None:
    for login, s in live.items():
        new_title = (s.get("title") or "").strip()
        new_game = (s.get("game_name") or "").strip()
        rows = await db.q("SELECT * FROM sent WHERE login = ? AND stream_id = ? AND ended = 0", (login, s["id"]))
        for row in rows:
            key = (row["chat_id"], login, s["id"])
            title_changed = bool(new_title) and new_title != row["title"]
            game_changed = bool(new_game) and new_game != row["game"]
            if not (title_changed or game_changed):
                pending.pop(key, None)
                continue
            # меняем только если новое значение продержалось два опроса подряд (не реагируем на сбои API)
            if pending.get(key) != (new_title, new_game):
                pending[key] = (new_title, new_game)
                continue
            pending.pop(key, None)

            chat = await db.one("SELECT * FROM chats WHERE chat_id = ?", (row["chat_id"],))
            was_empty = not row["title"] and not row["game"]  # запись из старой версии: просто запоминаем
            if chat and not chat["paused"] and row["message_id"] and not was_empty:
                what = chat["change_what"]  # 0 — игра и название, 1 — только игра, 2 — только название
                rel_title = title_changed and what in (0, 2)
                rel_game = game_changed and what in (0, 1)
                if rel_title or rel_game:
                    if chat["change_edit"]:
                        body = build_post(chat, s)
                        if body != row["body"] and await edit_post(bot, chat, row, s, body):
                            await db.x(
                                "UPDATE sent SET body = ? WHERE chat_id = ? AND login = ? AND stream_id = ?",
                                (body, row["chat_id"], login, s["id"]),
                            )
                    if chat["change_msg"]:
                        try:
                            await send_change(bot, chat, row, s, rel_title, rel_game)
                        except TelegramForbiddenError:
                            await db.purge_chat(chat["chat_id"])
                            continue
                        except TelegramAPIError:
                            log.exception("не удалось написать о смене в %s", chat["chat_id"])
            await db.x(
                "UPDATE sent SET title = ?, game = ? WHERE chat_id = ? AND login = ? AND stream_id = ?",
                (new_title or row["title"], new_game or row["game"], row["chat_id"], login, s["id"]),
            )


# ── 3) закончившиеся стримы
async def finish_ended(bot: Bot, live: dict) -> None:
    ended: list[tuple[str, str]] = []
    for r in await db.q("SELECT DISTINCT login, stream_id FROM sent WHERE ended = 0"):
        key = (r["login"], r["stream_id"])
        cur = live.get(r["login"])
        if cur and cur["id"] == r["stream_id"]:
            missing.pop(key, None)
            continue
        missing[key] = missing.get(key, 0) + 1
        if missing[key] >= config.END_GRACE_POLLS:
            missing.pop(key)
            ended.append(key)
    for login, sid in ended:
        rows = await db.q(
            """SELECT s.chat_id, s.login, s.message_id, s.body, s.is_photo, s.started,
                      COALESCE(b.name, s.login) AS name,
                      c.end_mode, c.end_text, c.pin, c.link_preview
               FROM sent s JOIN chats c ON c.chat_id = s.chat_id
               LEFT JOIN subs b ON b.chat_id = s.chat_id AND b.login = s.login
               WHERE s.login = ? AND s.stream_id = ?""",
            (login, sid),
        )
        for r in rows:
            if r["message_id"] and (r["end_mode"] or r["pin"]):
                await finish_post(bot, r)
        await db.x("UPDATE sent SET ended = 1 WHERE login = ? AND stream_id = ?", (login, sid))
        for k in [k for k in pending if k[1] == login and k[2] == sid]:
            pending.pop(k, None)


async def alert_admins(bot: Bot, text: str) -> None:
    for uid in config.ADMIN_IDS:
        try:
            await bot.send_message(chat_id=uid, text=text)
        except TelegramAPIError:
            log.info("не удалось отправить тревогу админу %s", uid)


async def poll_cycle(bot: Bot) -> None:
    """Один опрос с учётом здоровья: если Twitch долго не отвечает, админы узнают об этом (и когда всё наладится)."""
    try:
        await poll_once(bot)
    except Exception as e:
        HEALTH["fails"] += 1
        HEALTH["last_error"] = f"{type(e).__name__}: {e}"[:300]
        log.exception("опрос Twitch не удался")
        if HEALTH["fails"] >= ALERT_AFTER_FAILS and not HEALTH["alerted"]:
            HEALTH["alerted"] = True
            await alert_admins(
                bot,
                f"⚠️ Не могу получить данные Twitch уже {HEALTH['fails']} раз подряд.\n<code>{esc(HEALTH['last_error'])}</code>",
            )
        return
    HEALTH.update(last_ok=time.time(), fails=0, polls=HEALTH["polls"] + 1)
    if HEALTH["alerted"]:
        HEALTH["alerted"] = False
        await alert_admins(bot, "✅ Twitch снова отвечает, оповещения идут как обычно.")


async def poll_loop(bot: Bot) -> None:
    while True:
        await poll_cycle(bot)
        await asyncio.sleep(config.POLL_SECONDS)

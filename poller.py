"""Фоновая проверка Twitch: новые стримы -> посты, закончившиеся -> удаление/пометка."""
import asyncio
import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter

import config
import db
from notify import finish_post, pin, send_post
from twitch import fetch_thumb, tw

log = logging.getLogger("poller")
missing: dict[tuple[str, str], int] = {}


async def poll_once(bot: Bot) -> None:
    logins = [r["login"] for r in await db.q("SELECT DISTINCT login FROM subs")]
    if not logins:
        return
    live = {s["user_login"]: s for s in await tw.streams(logins)}  # при ошибке Twitch цикл просто пропускается

    # 1) новые стримы -> посты
    for login, s in live.items():
        chats = await db.q(
            """SELECT c.* FROM chats c JOIN subs b ON b.chat_id = c.chat_id
               WHERE b.login = ? AND NOT EXISTS (
                   SELECT 1 FROM sent x WHERE x.chat_id = c.chat_id AND x.login = ? AND x.stream_id = ?)""",
            (login, login, s["id"]),
        )
        if not chats:
            continue
        thumb = await fetch_thumb(s) if any(c["image_mode"] == 1 for c in chats) else None
        for chat in chats:
            try:
                mid, body, is_photo = await send_post(bot, chat, s, thumb)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                continue  # повторим на следующем опросе
            except TelegramForbiddenError:
                log.warning("бот потерял доступ к %s, чат отключён", chat["chat_id"])
                await db.purge_chat(chat["chat_id"])
                continue
            except TelegramAPIError:
                log.exception("не удалось отправить пост в %s", chat["chat_id"])
                mid, body, is_photo = None, "", False  # запоминаем, чтобы не повторять бесконечно
            await db.x(
                "INSERT OR IGNORE INTO sent(chat_id, login, stream_id, message_id, created, body, is_photo) "
                "VALUES(?,?,?,?,?,?,?)",
                (chat["chat_id"], login, s["id"], mid, int(time.time()), body, int(is_photo)),
            )
            if mid and chat["pin"]:
                await pin(bot, chat["chat_id"], mid)
            await asyncio.sleep(0.05)

    # 2) закончившиеся стримы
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
            """SELECT s.chat_id, s.message_id, s.body, s.is_photo,
                      c.end_mode, c.end_text, c.pin
               FROM sent s JOIN chats c ON c.chat_id = s.chat_id
               WHERE s.login = ? AND s.stream_id = ?""",
            (login, sid),
        )
        for r in rows:
            if r["message_id"] and (r["end_mode"] or r["pin"]):
                await finish_post(bot, r)
        await db.x("UPDATE sent SET ended = 1 WHERE login = ? AND stream_id = ?", (login, sid))

    await db.x("DELETE FROM sent WHERE ended = 1 AND created < ?", (int(time.time()) - 30 * 86400,))


async def poll_loop(bot: Bot) -> None:
    while True:
        try:
            await poll_once(bot)
        except Exception:
            log.exception("опрос Twitch не удался")
        await asyncio.sleep(config.POLL_SECONDS)

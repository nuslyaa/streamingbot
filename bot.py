"""Telegram-бот оповещений о стримах Twitch.

Подключение каналов/чатов, много Twitch-каналов на чат, свои шаблоны постов,
заставка стрима, админ-панель для настройки текстов, картинок и команд.
Ключи Twitch необязательны: без них бот использует неофициальный GraphQL-запрос.
"""
import asyncio
import logging

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

import config
import db
import handlers_admin
import handlers_user
from poller import poll_loop
from twitch import tw

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")


class Track(BaseMiddleware):
    """Запоминает пользователей (для статистики и рассылки)."""

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        chat = getattr(event, "chat", None)
        if user and not user.is_bot and (chat is None or chat.type == "private"):
            try:
                await db.touch_user(user.id, user.username or "")
            except Exception:
                log.exception("touch_user failed")
        return await handler(event, data)


async def main() -> None:
    await db.init(config.DB_PATH)
    log.info("Twitch: %s", "официальный API (Helix)" if config.USE_OFFICIAL_API else "неофициальный GraphQL (без ключей)")
    log.info("Админов: %d", len(config.ADMIN_IDS))

    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.outer_middleware(Track())
    dp.callback_query.outer_middleware(Track())
    dp.include_router(handlers_admin.router)
    dp.include_router(handlers_user.router)
    dp.include_router(handlers_user.custom_router)  # последним: свои команды и «всё остальное»

    await handlers_admin.refresh_commands(bot)
    poller = asyncio.create_task(poll_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        poller.cancel()
        await tw.http.aclose()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

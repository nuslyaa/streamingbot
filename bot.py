"""Telegram-бот оповещений о стримах Twitch.

Подключение каналов/чатов, много Twitch-каналов на чат, свои шаблоны постов,
заставка стрима, админ-панель для настройки текстов, картинок и команд.
Ключи Twitch необязательны: без них бот использует неофициальный GraphQL-запрос.
"""
import asyncio
import logging
from contextlib import suppress

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError

import config
import db
import handlers_admin
import handlers_user
from poller import poll_loop
from twitch import tw

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")


DESCRIPTION = (
    "Слежу за Twitch и пишу в твои Telegram-каналы, как только стример выходит в эфир 🔴\n\n"
    "Свои шаблоны постов, заставка стрима, смена игры и названия прямо в эфире. "
    "Подключи канал, добавь стримеров, остальное я сделаю сам."
)
SHORT_DESCRIPTION = "Оповещения о стримах Twitch в твой Telegram-канал 🟣"


async def set_profile(bot: Bot) -> None:
    with suppress(TelegramAPIError):
        await bot.set_my_description(description=DESCRIPTION)
    with suppress(TelegramAPIError):
        await bot.set_my_short_description(short_description=SHORT_DESCRIPTION)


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
    await set_profile(bot)
    poller = asyncio.create_task(poll_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        poller.cancel()
        await tw.http.aclose()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

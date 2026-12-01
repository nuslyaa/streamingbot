"""Проверка прав при подключении чата."""
from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError

import db


async def resolve_and_check(bot: Bot, ident: int | str, uid: int) -> tuple[int | None, str, str | None]:
    """Возвращает (chat_id, название, ошибка). Пользователь должен быть админом чата, бот — мочь там писать."""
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
        title = chat.title or " ".join(p for p in (chat.first_name, chat.last_name) if p) or str(chat.id)
        return chat.id, title, None
    except TelegramAPIError:
        return None, "", "Не удалось найти чат. Добавь бота в него (в канал — админом) и попробуй снова."


async def save_chat(chat_id: int, title: str, uid: int) -> bool:
    existing = await db.one("SELECT owner_id FROM chats WHERE chat_id=?", (chat_id,))
    if existing and existing["owner_id"] != uid:
        return False
    await db.x(
        "INSERT INTO chats(chat_id, owner_id, title) VALUES(?,?,?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
        (chat_id, uid, title),
    )
    return True

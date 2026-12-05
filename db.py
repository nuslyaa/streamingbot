"""SQLite: схема, миграции старой базы и мелкие помощники."""
import time

import aiosqlite

_conn: aiosqlite.Connection | None = None

# Кэш переопределённых админом текстов и картинок экранов (бот один процесс, кэш всегда актуален).
TEXTS: dict[str, str] = {}
IMAGES: dict[str, str] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(
    chat_id         INTEGER PRIMARY KEY,
    owner_id        INTEGER NOT NULL,
    title           TEXT    NOT NULL,
    footer          TEXT    NOT NULL DEFAULT '',
    send_photo      INTEGER NOT NULL DEFAULT 1,
    watch_button    INTEGER NOT NULL DEFAULT 1,
    delete_on_end   INTEGER NOT NULL DEFAULT 0,
    silent          INTEGER NOT NULL DEFAULT 0,
    template_id     TEXT    NOT NULL DEFAULT 'classic',
    custom_template TEXT    NOT NULL DEFAULT '',
    headline        TEXT    NOT NULL DEFAULT '',
    image_mode      INTEGER NOT NULL DEFAULT 1,
    custom_photo    TEXT    NOT NULL DEFAULT '',
    button_text     TEXT    NOT NULL DEFAULT '',
    end_mode        INTEGER NOT NULL DEFAULT 0,
    end_text        TEXT    NOT NULL DEFAULT '',
    pin             INTEGER NOT NULL DEFAULT 0,
    link_preview    INTEGER NOT NULL DEFAULT 1,
    change_edit     INTEGER NOT NULL DEFAULT 0,
    change_msg      INTEGER NOT NULL DEFAULT 0,
    change_what     INTEGER NOT NULL DEFAULT 0,
    paused          INTEGER NOT NULL DEFAULT 0,
    fail_count      INTEGER NOT NULL DEFAULT 0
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
    body       TEXT    NOT NULL DEFAULT '',
    is_photo   INTEGER NOT NULL DEFAULT 0,
    title      TEXT    NOT NULL DEFAULT '',
    game       TEXT    NOT NULL DEFAULT '',
    started    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, login, stream_id)
);
CREATE TABLE IF NOT EXISTS texts(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS images(key TEXT PRIMARY KEY, file_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS commands(
    name  TEXT PRIMARY KEY,
    text  TEXT NOT NULL DEFAULT '',
    photo TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS users(
    user_id    INTEGER PRIMARY KEY,
    username   TEXT    NOT NULL DEFAULT '',
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL
);
"""

# Колонки, которых нет в базе, созданной прошлой версией бота.
NEW_COLUMNS = {
    "chats": {
        "template_id": "TEXT NOT NULL DEFAULT 'classic'",
        "custom_template": "TEXT NOT NULL DEFAULT ''",
        "headline": "TEXT NOT NULL DEFAULT ''",
        "image_mode": "INTEGER NOT NULL DEFAULT 1",
        "custom_photo": "TEXT NOT NULL DEFAULT ''",
        "button_text": "TEXT NOT NULL DEFAULT ''",
        "end_mode": "INTEGER NOT NULL DEFAULT 0",
        "end_text": "TEXT NOT NULL DEFAULT ''",
        "pin": "INTEGER NOT NULL DEFAULT 0",
        "link_preview": "INTEGER NOT NULL DEFAULT 1",
        "change_edit": "INTEGER NOT NULL DEFAULT 0",
        "change_msg": "INTEGER NOT NULL DEFAULT 0",
        "change_what": "INTEGER NOT NULL DEFAULT 0",
        "paused": "INTEGER NOT NULL DEFAULT 0",
        "fail_count": "INTEGER NOT NULL DEFAULT 0",
    },
    "sent": {
        "body": "TEXT NOT NULL DEFAULT ''",
        "is_photo": "INTEGER NOT NULL DEFAULT 0",
        "title": "TEXT NOT NULL DEFAULT ''",
        "game": "TEXT NOT NULL DEFAULT ''",
        "started": "INTEGER NOT NULL DEFAULT 0",
    },
}

CHAT_FIELDS = {
    "title", "footer", "watch_button", "silent", "template_id", "custom_template", "headline",
    "image_mode", "custom_photo", "button_text", "end_mode", "end_text", "pin", "link_preview",
    "change_edit", "change_msg", "change_what", "paused", "fail_count",
}


async def init(path: str) -> None:
    global _conn
    _conn = await aiosqlite.connect(path)
    _conn.row_factory = aiosqlite.Row
    await _conn.execute("PRAGMA foreign_keys = ON")
    await _conn.executescript(SCHEMA)
    await _migrate()
    await load_overrides()


async def close() -> None:
    if _conn is not None:
        await _conn.close()


async def _migrate() -> None:
    for table, cols in NEW_COLUMNS.items():
        have = {r["name"] for r in await q(f"PRAGMA table_info({table})")}
        added = []
        for name, ddl in cols.items():
            if name not in have:
                await x(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                added.append(name)
        if table == "chats":
            # переносим смысл старых переключателей в новые
            if "image_mode" in added and "send_photo" in have:
                await x("UPDATE chats SET image_mode = CASE WHEN send_photo = 1 THEN 1 ELSE 0 END")
            if "end_mode" in added and "delete_on_end" in have:
                await x("UPDATE chats SET end_mode = 1 WHERE delete_on_end = 1")


# ── базовые помощники
async def q(sql: str, args: tuple = ()) -> list[dict]:
    async with _conn.execute(sql, args) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def one(sql: str, args: tuple = ()) -> dict | None:
    rows = await q(sql, args)
    return rows[0] if rows else None


async def x(sql: str, args: tuple = ()) -> int:
    cur = await _conn.execute(sql, args)
    await _conn.commit()
    return cur.rowcount


# ── чаты
async def get_own(chat_id: int, uid: int) -> dict | None:
    return await one("SELECT * FROM chats WHERE chat_id=? AND owner_id=?", (chat_id, uid))


async def set_chat(chat_id: int, **fields) -> None:
    bad = set(fields) - CHAT_FIELDS
    if bad:
        raise ValueError(f"unknown chat fields: {bad}")
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    await x(f"UPDATE chats SET {sets} WHERE chat_id = ?", (*fields.values(), chat_id))


async def count_subs(chat_id: int) -> int:
    return (await q("SELECT COUNT(*) AS n FROM subs WHERE chat_id=?", (chat_id,)))[0]["n"]


async def purge_chat(chat_id: int) -> None:
    await x("DELETE FROM subs WHERE chat_id=?", (chat_id,))
    await x("DELETE FROM sent WHERE chat_id=?", (chat_id,))
    await x("DELETE FROM chats WHERE chat_id=?", (chat_id,))


# ── тексты и картинки экранов (переопределения админа)
async def load_overrides() -> None:
    TEXTS.clear()
    TEXTS.update({r["key"]: r["value"] for r in await q("SELECT key, value FROM texts")})
    IMAGES.clear()
    IMAGES.update({r["key"]: r["file_id"] for r in await q("SELECT key, file_id FROM images")})


async def set_text(key: str, value: str) -> None:
    await x("INSERT INTO texts(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    TEXTS[key] = value


async def del_text(key: str) -> None:
    await x("DELETE FROM texts WHERE key=?", (key,))
    TEXTS.pop(key, None)


async def set_image(key: str, file_id: str) -> None:
    await x("INSERT INTO images(key, file_id) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET file_id=excluded.file_id", (key, file_id))
    IMAGES[key] = file_id


async def del_image(key: str) -> None:
    await x("DELETE FROM images WHERE key=?", (key,))
    IMAGES.pop(key, None)


# ── свои команды
async def list_commands() -> list[dict]:
    return await q("SELECT * FROM commands ORDER BY name")


async def get_command(name: str) -> dict | None:
    return await one("SELECT * FROM commands WHERE name=?", (name,))


async def set_command(name: str, text: str, photo: str) -> None:
    await x(
        "INSERT INTO commands(name, text, photo) VALUES(?,?,?) "
        "ON CONFLICT(name) DO UPDATE SET text=excluded.text, photo=excluded.photo",
        (name, text, photo),
    )


async def del_command(name: str) -> None:
    await x("DELETE FROM commands WHERE name=?", (name,))


# ── пользователи и статистика
async def touch_user(user_id: int, username: str) -> None:
    now = int(time.time())
    await x(
        "INSERT INTO users(user_id, username, first_seen, last_seen) VALUES(?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, last_seen=excluded.last_seen",
        (user_id, username or "", now, now),
    )


async def all_user_ids() -> list[int]:
    return [r["user_id"] for r in await q("SELECT user_id FROM users")]


async def stats() -> dict:
    day = int(time.time()) - 86400
    return {
        "users": (await q("SELECT COUNT(*) AS n FROM users"))[0]["n"],
        "users_day": (await q("SELECT COUNT(*) AS n FROM users WHERE last_seen > ?", (day,)))[0]["n"],
        "chats": (await q("SELECT COUNT(*) AS n FROM chats"))[0]["n"],
        "paused": (await q("SELECT COUNT(*) AS n FROM chats WHERE paused = 1"))[0]["n"],
        "subs": (await q("SELECT COUNT(*) AS n FROM subs"))[0]["n"],
        "logins": (await q("SELECT COUNT(DISTINCT login) AS n FROM subs"))[0]["n"],
        "live": (await q("SELECT COUNT(DISTINCT login || stream_id) AS n FROM sent WHERE ended = 0"))[0]["n"],
    }


# ── кто сейчас в эфире (по журналу отправленных постов)
async def live_names(chat_id: int) -> list[str]:
    rows = await q(
        """SELECT DISTINCT s.login AS login, COALESCE(b.name, s.login) AS name
           FROM sent s LEFT JOIN subs b ON b.chat_id = s.chat_id AND b.login = s.login
           WHERE s.chat_id = ? AND s.ended = 0 ORDER BY name""",
        (chat_id,),
    )
    return [r["name"] for r in rows]


async def live_streams(owner_id: int) -> list[dict]:
    return await q(
        """SELECT s.login AS login, s.stream_id AS stream_id,
                  MAX(s.title) AS title, MAX(s.game) AS game, MAX(s.started) AS started,
                  COALESCE(MAX(b.name), s.login) AS name
           FROM sent s JOIN chats c ON c.chat_id = s.chat_id
           LEFT JOIN subs b ON b.chat_id = s.chat_id AND b.login = s.login
           WHERE c.owner_id = ? AND s.ended = 0
           GROUP BY s.login, s.stream_id ORDER BY name""",
        (owner_id,),
    )

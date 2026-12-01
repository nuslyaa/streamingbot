"""Настройки из переменных окружения."""
import os
import re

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

# Telegram ID админов бота через запятую: ADMIN_IDS=123456789,987654321
ADMIN_IDS = {
    int(x) for x in re.split(r"[,\s;]+", os.getenv("ADMIN_IDS", "")) if x.strip().lstrip("-").isdigit()
}

END_GRACE_POLLS = 3      # сколько опросов подряд стрим должен отсутствовать, чтобы считаться завершённым
MAX_FOOTER_LEN = 700     # длина подвала (в HTML)
MAX_TEMPLATE_LEN = 1500  # длина своего шаблона (в HTML)
MAX_SHORT_LEN = 300      # заголовок, пометка об окончании стрима
MAX_BUTTON_LEN = 30      # текст кнопки под постом

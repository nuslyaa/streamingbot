"""Сборка текста поста по шаблону. Чистые функции, без Telegram и базы."""
import html
import re

DEFAULT_HEADLINE = "{channel} начал стрим"
EXAMPLE_LOGIN = "nuslyaa"  # канал, на котором показываем примеры

# id, название, шаблон (HTML Telegram). Подстановки: см. PLACEHOLDERS.
PRESETS = [
    ("classic", "Классика", "{title}\n{game}\n\n{url}\n\n{footer}"),
    ("headline", "С заголовком", "{headline}\n\n{title}\n{game}\n\n{url}\n\n{footer}"),
    ("short", "Коротко", "{headline}\n{url}\n\n{footer}"),
    ("title_only", "Только название", "{title}\n{url}"),
    ("bold", "Выделенный", "🔴 <b>{headline}</b>\n\n<b>{title}</b>\n🎮 {game}\n\n{url}\n\n{footer}"),
    ("card", "Карточка", "🔴 <b>{headline}</b>\n\n<blockquote>{title}</blockquote>\n🎮 {game}\n\n{url}\n\n{footer}"),
    ("live", "LIVE", "🔴 <b>LIVE</b> · {channel}\n{title}\n🎮 {game}\n\n▶️ {url}\n\n{footer}"),
]
PRESET_TEMPLATES = {pid: tpl for pid, _name, tpl in PRESETS}
PRESET_NAMES = {pid: name for pid, name, _tpl in PRESETS}

PLACEHOLDERS = ("channel", "login", "title", "game", "url", "headline", "footer")
_PH = re.compile(r"\{(" + "|".join(PLACEHOLDERS) + r")\}")

LOGIN_RE = re.compile(r"^[a-z0-9_]{3,25}$")


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=False)


def visible_len(h: str) -> int:
    """Длина текста без тегов в единицах UTF-16 (так Telegram считает лимиты)."""
    text = html.unescape(re.sub(r"<[^>]*>", "", h or ""))
    return len(text.encode("utf-16-le")) // 2


def snippet(h: str, n: int = 60) -> str:
    """Короткий безопасный (экранированный) фрагмент HTML-текста без тегов."""
    text = html.unescape(re.sub(r"<[^>]*>", "", h or "")).replace("\n", " ").strip()
    if len(text) > n:
        text = text[: n - 1] + "…"
    return esc(text)


def parse_logins(text: str) -> list[str]:
    """Ники и ссылки на Twitch через пробел, запятую или перенос строки."""
    out: list[str] = []
    for tok in re.split(r"[\s,;]+", (text or "").strip().lower()):
        tok = re.sub(r"^(https?://)?(www\.|m\.)?twitch\.tv/", "", tok).strip("@/")
        tok = tok.split("/")[0].split("?")[0]
        if LOGIN_RE.match(tok) and tok not in out:
            out.append(tok)
    return out


def fill(text: str, values: dict[str, str]) -> str:
    for key, val in values.items():
        text = text.replace("{" + key + "}", val)
    return text


def stream_values(chat: dict, s: dict) -> dict[str, str]:
    """Значения подстановок (уже в виде безопасного HTML)."""
    login = s["user_login"]
    plain = {
        "channel": s.get("user_name") or login,
        "login": login,
        "title": (s.get("title") or "").strip()[:200],
        "game": (s.get("game_name") or "").strip(),
        "url": f"https://twitch.tv/{login}",
    }
    vals = {k: esc(v) for k, v in plain.items()}
    vals["headline"] = fill((chat.get("headline") or "").strip() or DEFAULT_HEADLINE, vals)
    vals["footer"] = chat.get("footer") or ""
    return vals


def pick_template(chat: dict) -> str:
    tid = chat.get("template_id") or "classic"
    if tid == "custom" and (chat.get("custom_template") or "").strip():
        return chat["custom_template"]
    return PRESET_TEMPLATES.get(tid, PRESET_TEMPLATES["classic"])


def apply_template(template: str, values: dict[str, str]) -> str:
    """Подставляет значения. Строка, где ВСЕ подстановки пустые, выбрасывается целиком."""
    out_lines = []
    for line in template.split("\n"):
        names = _PH.findall(line)
        if names and all(not values.get(n, "").strip() for n in names):
            continue
        out_lines.append(_PH.sub(lambda m: values.get(m.group(1), ""), line))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()
    return text or values.get("url", "")


def build_post(chat: dict, s: dict, classic: bool = False) -> str:
    template = PRESET_TEMPLATES["classic"] if classic else pick_template(chat)
    return apply_template(template, stream_values(chat, s))


def style_name(chat: dict) -> str:
    tid = chat.get("template_id") or "classic"
    if tid == "custom" and (chat.get("custom_template") or "").strip():
        return "Свой шаблон"
    return PRESET_NAMES.get(tid, PRESET_NAMES["classic"])


def format_duration(seconds: int) -> str:
    """«2 ч 15 мин», «45 мин», «меньше минуты»."""
    minutes = max(0, int(seconds)) // 60
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} ч {m} мин"
    if h:
        return f"{h} ч"
    return f"{m} мин" if m else "меньше минуты"

"""Клиент Twitch: официальный API (если есть ключи) или неофициальный GraphQL (без ключей)."""
import asyncio
import logging
import time

import httpx

import config

log = logging.getLogger("twitch")

# Запросы GraphQL от полного к минимальному: если Twitch уберёт поле, бот сам перейдёт на следующий уровень.
_STREAM_BASE = "id title createdAt game { name } previewImageURL(width: 1280, height: 720)"
_STREAM_MIN = "id createdAt game { name } previewImageURL(width: 1280, height: 720)"
GQL_STREAM_QUERIES = [
    "query($logins: [String!]!) { users(logins: $logins) { login displayName "
    "broadcastSettings { title game { name } } stream { " + _STREAM_BASE + " } } }",
    "query($logins: [String!]!) { users(logins: $logins) { login displayName stream { " + _STREAM_BASE + " } } }",
    "query($logins: [String!]!) { users(logins: $logins) { login displayName stream { " + _STREAM_MIN + " } } }",
]
GQL_USER_QUERY = "query($login: String!) { user(login: $login) { login displayName } }"


class SchemaError(RuntimeError):
    """Twitch не знает какое-то поле запроса."""


class Twitch:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(timeout=15)
        self.token: str | None = None
        self.level = 0  # какой из GQL_STREAM_QUERIES сейчас используется

    # ── официальный API
    async def _auth(self) -> None:
        r = await self.http.post(
            "https://id.twitch.tv/oauth2/token",
            data={
                "client_id": config.TWITCH_CLIENT_ID,
                "client_secret": config.TWITCH_CLIENT_SECRET,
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
                headers={"Client-Id": config.TWITCH_CLIENT_ID, "Authorization": f"Bearer {self.token}"},
            )
            if r.status_code == 401:
                await self._auth()
                continue
            r.raise_for_status()
            return r.json()["data"]
        raise RuntimeError("Twitch auth failed")

    # ── неофициальный GraphQL
    async def _gql(self, query: str, variables: dict) -> dict:
        r = await self.http.post(
            config.GQL_URL,
            json={"query": query, "variables": variables},
            headers={"Client-Id": config.GQL_CLIENT_ID},
        )
        r.raise_for_status()
        body = r.json()
        if isinstance(body, dict) and body.get("errors"):
            msg = str(body["errors"][0].get("message"))
            if "Cannot query field" in msg or "Unknown field" in msg or "Validation" in msg:
                raise SchemaError(msg)
            raise RuntimeError(f"Twitch GraphQL: {msg}")
        return body["data"]

    async def _gql_streams(self, logins: list[str]) -> list[dict]:
        while True:
            try:
                data = await self._gql(GQL_STREAM_QUERIES[self.level], {"logins": logins})
                return data.get("users") or []
            except SchemaError as e:
                if self.level >= len(GQL_STREAM_QUERIES) - 1:
                    raise RuntimeError(f"Twitch GraphQL: {e}")
                self.level += 1
                log.warning("GraphQL: поле не найдено (%s), перехожу на упрощённый запрос №%d", e, self.level)

    # ── публичные методы
    async def user(self, login: str) -> dict | None:
        if config.USE_OFFICIAL_API:
            data = await self._helix("users", [("login", login)])
            return data[0] if data else None
        data = await self._gql(GQL_USER_QUERY, {"login": login})
        u = data.get("user")
        return {"login": u["login"], "display_name": u["displayName"]} if u else None

    async def streams(self, logins: list[str]) -> list[dict]:
        out: list[dict] = []
        if config.USE_OFFICIAL_API:
            for i in range(0, len(logins), 100):
                params = [("user_login", l) for l in logins[i : i + 100]]
                params += [("type", "live"), ("first", "100")]
                out += await self._helix("streams", params)
            return out

        for i in range(0, len(logins), 30):
            for u in await self._gql_streams(logins[i : i + 30]):
                st = (u or {}).get("stream")
                if not st:
                    continue
                bs = u.get("broadcastSettings") or {}
                out.append(
                    {
                        "id": str(st["id"]),
                        "user_login": u["login"],
                        "user_name": u.get("displayName") or u["login"],
                        # берём из настроек трансляции (меняются сразу), запасной вариант — поля самого стрима
                        "title": bs.get("title") or st.get("title") or "",
                        "game_name": (bs.get("game") or {}).get("name") or (st.get("game") or {}).get("name") or "",
                        "started_at": st.get("createdAt"),
                        "thumbnail_url": st.get("previewImageURL")
                        or f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{u['login']}-{{width}}x{{height}}.jpg",
                    }
                )
        return out


tw = Twitch()


async def fetch_thumb(s: dict, retries: int = 3) -> bytes | None:
    """Скачивает заставку стрима. Пока превью не готово, Twitch отдаёт заглушку — тогда ждём и пробуем снова."""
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
            await asyncio.sleep(4)
    return None

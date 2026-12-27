from __future__ import annotations

import base64
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("bot-de-discord.spotify")

SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"

_SPOTIFY_URL_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?|spotify:)"
    r"(track|album|playlist)[/:]([A-Za-z0-9]+)"
)


@dataclass(frozen=True, slots=True)
class SpotifyTrack:
    title: str
    artists: tuple[str, ...]
    duration_ms: int
    url: str = ""

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else ""

    @property
    def search_query(self) -> str:
        if self.primary_artist:
            return f"{self.title} {self.primary_artist}"
        return self.title

    @property
    def display_name(self) -> str:
        if self.artists:
            return f"{self.title} — {', '.join(self.artists[:2])}"
        return self.title


@dataclass(frozen=True, slots=True)
class SpotifyPlaylist:
    playlist_id: str
    name: str
    total: int
    url: str = ""


class SpotifyClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        token_path: str = ".spotify_token.json",
    ) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.token_path = Path(token_path)
        self._http = httpx.AsyncClient(timeout=15.0)
        self._app_token: str | None = None
        self._app_token_exp: float = 0.0
        self._user_token: str | None = None
        self._user_token_exp: float = 0.0
        self._refresh_token: str | None = None
        self._search_cache: dict[str, tuple[float, list[SpotifyTrack]]] = {}
        self._load_user_token()

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def user_authenticated(self) -> bool:
        self._load_user_token()
        return bool(self.configured and self._refresh_token)

    async def close(self) -> None:
        await self._http.aclose()

    @staticmethod
    def parse_url(text: str) -> tuple[str, str] | None:
        match = _SPOTIFY_URL_RE.search(text.strip())
        if not match:
            return None
        return match.group(1), match.group(2)

    def _basic_auth_header(self) -> str:
        raw = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def _load_user_token(self) -> None:
        if not self.token_path.exists():
            return
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("No pude leer %s: %s", self.token_path, exc)
            return
        refresh = data.get("refresh_token")
        if isinstance(refresh, str) and refresh.strip():
            self._refresh_token = refresh.strip()
        access = data.get("access_token")
        exp = data.get("expires_at", 0.0)
        if isinstance(access, str) and isinstance(exp, (int, float)) and exp > time.time() + 30:
            self._user_token = access
            self._user_token_exp = float(exp)

    def _save_user_token(self, access_token: str, expires_at: float, refresh_token: str) -> None:
        payload = {
            "access_token": access_token,
            "expires_at": expires_at,
            "refresh_token": refresh_token,
        }
        self.token_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        try:
            self.token_path.chmod(0o600)
        except OSError:
            pass

    async def _get_app_token(self) -> str:
        if not self.configured:
            raise RuntimeError("Faltan SPOTIFY_CLIENT_ID y SPOTIFY_CLIENT_SECRET en .env.")
        if self._app_token and time.time() < self._app_token_exp - 30:
            return self._app_token
        resp = await self._http.post(
            SPOTIFY_TOKEN_URL,
            headers={"Authorization": self._basic_auth_header()},
            data={"grant_type": "client_credentials"},
        )
        resp.raise_for_status()
        data = resp.json()
        self._app_token = data["access_token"]
        self._app_token_exp = time.time() + int(data.get("expires_in", 3600))
        return self._app_token

    async def _get_user_token(self) -> str:
        if not self.configured:
            raise RuntimeError("Faltan SPOTIFY_CLIENT_ID y SPOTIFY_CLIENT_SECRET en .env.")
        self._load_user_token()
        if self._user_token and time.time() < self._user_token_exp - 30:
            return self._user_token
        if not self._refresh_token:
            raise RuntimeError(
                "Tu cuenta de Spotify aún no está vinculada. "
                "Ejecuta `.venv/bin/python -m src.music.spotify_auth`."
            )
        resp = await self._http.post(
            SPOTIFY_TOKEN_URL,
            headers={"Authorization": self._basic_auth_header()},
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        self._user_token = data["access_token"]
        self._user_token_exp = time.time() + int(data.get("expires_in", 3600))
        if data.get("refresh_token"):
            self._refresh_token = data["refresh_token"]
        self._save_user_token(self._user_token, self._user_token_exp, self._refresh_token)
        return self._user_token

    async def _api_get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        use_user_token: bool = False,
    ) -> dict[str, Any]:
        token = await (self._get_user_token() if use_user_token else self._get_app_token())
        resp = await self._http.get(
            f"{SPOTIFY_API_BASE}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _parse_track_obj(obj: dict[str, Any]) -> SpotifyTrack | None:
        if not obj or obj.get("is_local"):
            return None
        title = (obj.get("name") or "").strip()
        if not title:
            return None
        artists = tuple(
            a.get("name", "").strip()
            for a in obj.get("artists", [])
            if isinstance(a, dict) and a.get("name")
        )
        duration_ms = int(obj.get("duration_ms") or 0)
        url = (obj.get("external_urls") or {}).get("spotify", "")
        return SpotifyTrack(title=title, artists=artists, duration_ms=duration_ms, url=url)

    async def resolve_url(self, url: str, limit: int = 30) -> tuple[str | None, list[SpotifyTrack]]:
        parsed = self.parse_url(url)
        if not parsed:
            return None, []
        kind, item_id = parsed
        use_user = self.user_authenticated

        if kind == "track":
            data = await self._api_get(f"/tracks/{item_id}", use_user_token=use_user)
            track = self._parse_track_obj(data)
            return None, ([track] if track else [])

        if kind == "album":
            data = await self._api_get(f"/albums/{item_id}", use_user_token=use_user)
            album_name = data.get("name") or "Álbum de Spotify"
            items = (data.get("tracks") or {}).get("items") or []
            tracks: list[SpotifyTrack] = []
            for item in items[:limit]:
                parsed_track = self._parse_track_obj(item)
                if parsed_track:
                    tracks.append(parsed_track)
            return album_name, tracks

        if kind == "playlist":
            return await self.get_playlist_tracks(item_id, limit=limit)

        return None, []

    async def get_playlist_tracks(
        self,
        playlist_id: str,
        limit: int = 50,
    ) -> tuple[str, list[SpotifyTrack]]:
        use_user = self.user_authenticated
        meta = await self._api_get(
            f"/playlists/{playlist_id}",
            params={
                "fields": "name,tracks.items(track(name,artists(name),duration_ms,external_urls,is_local))"
            },
            use_user_token=use_user,
        )
        name = (meta.get("name") or "Playlist de Spotify").strip()
        items = (meta.get("tracks") or {}).get("items") or []
        tracks: list[SpotifyTrack] = []
        for entry in items:
            if len(tracks) >= limit:
                break
            track_obj = entry.get("track") if isinstance(entry, dict) else None
            if isinstance(track_obj, dict):
                parsed = self._parse_track_obj(track_obj)
                if parsed:
                    tracks.append(parsed)
        return name, tracks

    async def get_user_playlists(self, limit: int = 25) -> list[SpotifyPlaylist]:
        data = await self._api_get(
            "/me/playlists",
            params={"limit": min(max(limit, 1), 50)},
            use_user_token=True,
        )
        playlists: list[SpotifyPlaylist] = []
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            pid = item.get("id")
            name = (item.get("name") or "").strip()
            if not pid or not name:
                continue
            total = int((item.get("tracks") or {}).get("total") or 0)
            url = (item.get("external_urls") or {}).get("spotify", "")
            playlists.append(SpotifyPlaylist(playlist_id=pid, name=name, total=total, url=url))
        return playlists

    async def get_liked_tracks(self, limit: int = 50) -> list[SpotifyTrack]:
        tracks: list[SpotifyTrack] = []
        offset = 0
        while len(tracks) < limit:
            batch_size = min(50, limit - len(tracks))
            data = await self._api_get(
                "/me/tracks",
                params={"limit": batch_size, "offset": offset},
                use_user_token=True,
            )
            items = data.get("items") or []
            if not items:
                break
            for entry in items:
                track_obj = entry.get("track") if isinstance(entry, dict) else None
                if isinstance(track_obj, dict):
                    parsed = self._parse_track_obj(track_obj)
                    if parsed:
                        tracks.append(parsed)
            if len(items) < batch_size:
                break
            offset += len(items)
        return tracks

    async def search_tracks(self, query: str, limit: int = 5) -> list[SpotifyTrack]:
        cleaned = query.strip()
        if not cleaned or not self.configured:
            return []
        key = f"{cleaned.lower()}:{limit}"
        now = time.monotonic()
        cached = self._search_cache.get(key)
        if cached and now - cached[0] < 60.0:
            return cached[1]

        data = await self._api_get(
            "/search",
            params={"q": cleaned, "type": "track", "limit": min(max(limit, 1), 10)},
            use_user_token=False,
        )
        items = (data.get("tracks") or {}).get("items") or []
        results: list[SpotifyTrack] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            parsed = self._parse_track_obj(item)
            if parsed:
                results.append(parsed)
        self._search_cache[key] = (now, results)
        if len(self._search_cache) > 128:
            self._search_cache.pop(next(iter(self._search_cache)))
        return results

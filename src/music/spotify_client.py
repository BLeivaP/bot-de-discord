from __future__ import annotations

import base64
import json
import logging
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("acria-discord.spotify")

SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"

_SPOTIFY_URL_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?|spotify:)"
    r"(track|album|playlist)[/:]([A-Za-z0-9]+)"
)
_SPOTIFY_TRACK_URI_RE = re.compile(r"^spotify:track:[A-Za-z0-9]+$")


@dataclass(frozen=True, slots=True)
class SpotifyTrack:
    title: str
    artists: tuple[str, ...]
    duration_ms: int
    url: str = ""
    image_url: str = ""
    uri: str = ""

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


@dataclass(frozen=True, slots=True)
class SpotifyMirrorResult:
    playlist_id: str
    name: str
    url: str
    total_liked: int
    synced_count: int
    skipped_count: int
    created_new: bool
    shuffled: bool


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
        self._token_scope: str = ""
        self._search_cache: dict[str, tuple[float, list[SpotifyTrack]]] = {}
        self._liked_cache: tuple[float, list[SpotifyTrack]] | None = None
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
        scope = data.get("scope")
        if isinstance(scope, str):
            self._token_scope = scope.strip()

    def _save_user_token(
        self,
        access_token: str,
        expires_at: float,
        refresh_token: str,
        scope: str | None = None,
    ) -> None:
        effective_scope = scope.strip() if isinstance(scope, str) and scope.strip() else self._token_scope
        payload: dict[str, Any] = {
            "access_token": access_token,
            "expires_at": expires_at,
            "refresh_token": refresh_token,
        }
        if effective_scope:
            payload["scope"] = effective_scope
            self._token_scope = effective_scope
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
                "Tu cuenta de Spotify aún no está vinculada. Ejecuta `.venv/bin/python -m src.music.spotify_auth`."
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
        self._save_user_token(
            self._user_token,
            self._user_token_exp,
            self._refresh_token,
            scope=data.get("scope"),
        )
        return self._user_token

    async def _api_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        use_user_token: bool = False,
    ) -> dict[str, Any]:
        token = await (self._get_user_token() if use_user_token else self._get_app_token())
        resp = await self._http.request(
            method,
            f"{SPOTIFY_API_BASE}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            json=json_body,
        )
        if resp.status_code == 403:
            detail = ""
            try:
                err_obj = resp.json().get("error")
                if isinstance(err_obj, dict):
                    detail = str(err_obj.get("message") or "")
            except Exception:
                detail = resp.text[:200]
            if "insufficient client scope" in detail.lower() or "scope" in detail.lower():
                raise RuntimeError(
                    "Faltan permisos de escritura en tu token de Spotify. "
                    "Re-autoriza una vez con `.venv/bin/python -m src.music.spotify_auth`."
                )
            raise RuntimeError(f"Spotify rechazó la operación (403): {detail or 'sin permisos'}")
        resp.raise_for_status()
        if not resp.content:
            return {}
        return resp.json()

    async def _api_get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        use_user_token: bool = False,
    ) -> dict[str, Any]:
        return await self._api_request(
            "GET",
            path,
            params=params,
            use_user_token=use_user_token,
        )

    @staticmethod
    def _parse_track_obj(
        obj: dict[str, Any],
        *,
        fallback_image_url: str = "",
    ) -> SpotifyTrack | None:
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
        images = (obj.get("album") or {}).get("images") or []
        image_url = ""
        if isinstance(images, list) and images:
            first_img = images[0]
            if isinstance(first_img, dict) and first_img.get("url"):
                image_url = str(first_img["url"])
        if not image_url:
            image_url = fallback_image_url
        uri = str(obj.get("uri") or "").strip()
        if not uri and obj.get("id"):
            uri = f"spotify:track:{obj['id']}"
        return SpotifyTrack(
            title=title,
            artists=artists,
            duration_ms=duration_ms,
            url=url,
            image_url=image_url,
            uri=uri,
        )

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
            album_images = data.get("images") or []
            album_img = (
                str(album_images[0]["url"])
                if isinstance(album_images, list)
                and album_images
                and isinstance(album_images[0], dict)
                and album_images[0].get("url")
                else ""
            )
            items = (data.get("tracks") or {}).get("items") or []
            tracks: list[SpotifyTrack] = []
            for item in items[:limit]:
                parsed_track = self._parse_track_obj(item, fallback_image_url=album_img)
                if parsed_track:
                    tracks.append(parsed_track)
            return album_name, tracks

        if kind == "playlist":
            return await self.get_playlist_tracks(item_id, limit=limit)

        return None, []

    async def get_playlist_tracks(
        self,
        playlist_id: str,
        limit: int | None = 500,
    ) -> tuple[str, list[SpotifyTrack]]:
        use_user = self.user_authenticated
        meta = await self._api_get(
            f"/playlists/{playlist_id}",
            params={"fields": "name,tracks.total"},
            use_user_token=use_user,
        )
        name = (meta.get("name") or "Playlist de Spotify").strip()
        max_items = 500 if limit is None else max(1, min(limit, 1000))
        tracks: list[SpotifyTrack] = []
        offset = 0
        while len(tracks) < max_items:
            batch_size = min(100, max_items - len(tracks))
            data = await self._api_get(
                f"/playlists/{playlist_id}/tracks",
                params={
                    "limit": batch_size,
                    "offset": offset,
                    "fields": "items(track(name,artists(name),duration_ms,external_urls,is_local,album(images))),next",
                },
                use_user_token=use_user,
            )
            items = data.get("items") or []
            if not items:
                break
            for entry in items:
                if len(tracks) >= max_items:
                    break
                track_obj = entry.get("track") if isinstance(entry, dict) else None
                if isinstance(track_obj, dict):
                    parsed = self._parse_track_obj(track_obj)
                    if parsed:
                        tracks.append(parsed)
            if not data.get("next") or len(items) < batch_size:
                break
            offset += len(items)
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

    async def get_liked_tracks(
        self,
        limit: int | None = None,
        *,
        use_cache: bool = False,
    ) -> list[SpotifyTrack]:
        max_items = 1000 if limit is None else max(1, min(limit, 1000))
        now = time.monotonic()
        if use_cache and self._liked_cache and (now - self._liked_cache[0]) < 300.0:
            cached_tracks = self._liked_cache[1]
            if len(cached_tracks) >= max_items or limit is None:
                return list(cached_tracks[:max_items])

        tracks: list[SpotifyTrack] = []
        offset = 0
        while len(tracks) < max_items:
            batch_size = min(50, max_items - len(tracks))
            data = await self._api_get(
                "/me/tracks",
                params={"limit": batch_size, "offset": offset},
                use_user_token=True,
            )
            items = data.get("items") or []
            if not items:
                break
            for entry in items:
                if len(tracks) >= max_items:
                    break
                track_obj = entry.get("track") if isinstance(entry, dict) else None
                if isinstance(track_obj, dict):
                    parsed = self._parse_track_obj(track_obj)
                    if parsed:
                        tracks.append(parsed)
            if not data.get("next") or len(items) < batch_size:
                break
            offset += len(items)

        if limit is None or len(tracks) < max_items:
            self._liked_cache = (now, list(tracks))
        return tracks

    async def search_artist_tracks(
        self,
        artist: str,
        *,
        limit: int = 10,
        offset: int = 0,
    ) -> list[SpotifyTrack]:
        cleaned = artist.strip()
        if not cleaned or not self.configured:
            return []
        data = await self._api_get(
            "/search",
            params={
                "q": f'artist:"{cleaned}"',
                "type": "track",
                "limit": min(max(limit, 1), 10),
                "offset": max(0, min(offset, 40)),
            },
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
        return results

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

    @staticmethod
    def _mirror_state_file(mirror_state_path: str | Path) -> Path:
        return Path(mirror_state_path)

    def get_mirror_playlist_info(
        self,
        mirror_state_path: str | Path = ".spotify_mirror.json",
    ) -> dict[str, Any] | None:
        path = self._mirror_state_file(mirror_state_path)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("playlist_id") and data.get("url"):
                return data
        except Exception as exc:
            log.warning("No pude leer %s: %s", path, exc)
        return None

    async def _create_user_playlist(
        self,
        *,
        name: str,
        public: bool,
        description: str,
    ) -> dict[str, Any]:
        body = {
            "name": name,
            "public": public,
            "description": description,
        }
        try:
            return await self._api_request(
                "POST",
                "/me/playlists",
                json_body=body,
                use_user_token=True,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405}:
                raise
            me = await self._api_get("/me", use_user_token=True)
            user_id = str(me.get("id") or "").strip()
            if not user_id:
                raise RuntimeError("No pude obtener tu user_id de Spotify.") from exc
            return await self._api_request(
                "POST",
                f"/users/{user_id}/playlists",
                json_body=body,
                use_user_token=True,
            )

    async def _write_playlist_chunk(
        self,
        playlist_id: str,
        method: str,
        uris: list[str],
    ) -> None:
        body = {"uris": uris}
        try:
            await self._api_request(
                method,
                f"/playlists/{playlist_id}/items",
                json_body=body,
                use_user_token=True,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405}:
                raise
            await self._api_request(
                method,
                f"/playlists/{playlist_id}/tracks",
                json_body=body,
                use_user_token=True,
            )

    async def sync_liked_to_playlist(
        self,
        *,
        name: str = "Me Gusta (Acria)",
        public: bool = True,
        shuffle: bool = False,
        mirror_state_path: str | Path = ".spotify_mirror.json",
    ) -> SpotifyMirrorResult:
        if not self.user_authenticated:
            raise RuntimeError(
                "Tu cuenta de Spotify aún no está vinculada. Ejecuta `.venv/bin/python -m src.music.spotify_auth`."
            )

        liked_tracks = await self.get_liked_tracks(limit=None, use_cache=False)
        valid_uris: list[str] = []
        seen_uris: set[str] = set()
        skipped = 0
        for track in liked_tracks:
            uri = track.uri.strip()
            if _SPOTIFY_TRACK_URI_RE.match(uri):
                if uri not in seen_uris:
                    seen_uris.add(uri)
                    valid_uris.append(uri)
            else:
                skipped += 1

        if shuffle and len(valid_uris) > 1:
            random.shuffle(valid_uris)

        target_name = name.strip() or "Me Gusta (Acria)"
        state_file = self._mirror_state_file(mirror_state_path)
        playlist_id = ""
        playlist_url = ""
        playlist_name = target_name
        created_new = False

        # 1) Intentar reusar playlist guardada en estado local
        saved = self.get_mirror_playlist_info(state_file)
        if saved and saved.get("playlist_id"):
            candidate_id = str(saved["playlist_id"]).strip()
            try:
                meta = await self._api_get(
                    f"/playlists/{candidate_id}",
                    params={"fields": "id,name,external_urls"},
                    use_user_token=True,
                )
                if meta.get("id"):
                    playlist_id = str(meta["id"])
                    playlist_name = str(meta.get("name") or target_name)
                    playlist_url = str((meta.get("external_urls") or {}).get("spotify") or saved.get("url") or "")
            except Exception as exc:
                log.info("Playlist espejo guardada %s no accesible (%s), buscando alternativa.", candidate_id, exc)

        # 2) Si no existe en estado local, buscar en las playlists del usuario por nombre
        if not playlist_id:
            try:
                existing = await self.get_user_playlists(limit=50)
                match = next((pl for pl in existing if pl.name.lower() == target_name.lower()), None)
                if match:
                    playlist_id = match.playlist_id
                    playlist_name = match.name
                    playlist_url = match.url
            except Exception as exc:
                log.warning("Error listando playlists para buscar espejo: %s", exc)

        # 3) Crear la playlist si aún no existe
        if not playlist_id:
            created = await self._create_user_playlist(
                name=target_name,
                public=public,
                description="Espejo de Tus Me Gusta sincronizado automáticamente por Acria (listo para FlaviBot).",
            )
            playlist_id = str(created["id"])
            playlist_name = str(created.get("name") or target_name)
            playlist_url = str((created.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/playlist/{playlist_id}")
            created_new = True

        if not playlist_url:
            playlist_url = f"https://open.spotify.com/playlist/{playlist_id}"

        # 4) Reemplazar el contenido en bloques de 100 (PUT reemplaza todo; POST agrega el resto)
        if not valid_uris:
            await self._write_playlist_chunk(playlist_id, "PUT", [])
        else:
            first_batch = valid_uris[:100]
            await self._write_playlist_chunk(playlist_id, "PUT", first_batch)
            for idx in range(100, len(valid_uris), 100):
                batch = valid_uris[idx : idx + 100]
                await self._write_playlist_chunk(playlist_id, "POST", batch)

        state_payload = {
            "playlist_id": playlist_id,
            "name": playlist_name,
            "url": playlist_url,
            "public": public,
            "total_liked": len(liked_tracks),
            "synced_count": len(valid_uris),
            "skipped_count": skipped,
            "shuffled": shuffle,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        try:
            state_file.write_text(json.dumps(state_payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            log.warning("No pude guardar %s: %s", state_file, exc)

        return SpotifyMirrorResult(
            playlist_id=playlist_id,
            name=playlist_name,
            url=playlist_url,
            total_liked=len(liked_tracks),
            synced_count=len(valid_uris),
            skipped_count=skipped,
            created_new=created_new,
            shuffled=shuffle,
        )

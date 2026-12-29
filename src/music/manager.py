from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import discord
import wavelink
import yt_dlp

from src.music.spotify_client import SpotifyClient, SpotifyTrack
from src.music.stream_proxy import LocalStreamProxy

log = logging.getLogger("acria-discord.music")

_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_SOUNDCLOUD_URL_RE = re.compile(r"^https?://(?:www\.|m\.)?soundcloud\.com/", re.IGNORECASE)
_MIN_FULL_TRACK_MS = 45_000
_PREFETCH_MAX_AGE_SEC = 180.0
_MAX_CONSECUTIVE_FAILURES = 5
_VARIANT_KEYWORDS = (
    "remix",
    "cover",
    "slowed",
    "sped up",
    "speed up",
    "nightcore",
    "8d",
    "karaoke",
    "instrumental",
    "acapella",
    "mashup",
    "reverb",
    "live",
    "acoustic",
    "piano",
    "guitar",
    "violin",
    "orchestra",
    "tribute",
    "8-bit",
    "8 bit",
    "parody",
    "bootleg",
)


@dataclass(frozen=True, slots=True)
class SoundCloudEntry:
    title: str
    uploader: str
    duration_ms: int
    webpage_url: str
    thumbnail: str = ""

    @property
    def display_title(self) -> str:
        if self.uploader and self.uploader.lower() not in self.title.lower():
            return f"{self.title} — {self.uploader}"
        return self.title


@dataclass(slots=True)
class QueuedItem:
    item_id: str
    display_title: str
    requested_by: str | None = None
    spotify_track: SpotifyTrack | None = None
    query: str | None = None
    expected_duration_ms: int | None = None
    artwork_url: str = ""
    external_url: str = ""
    is_autoplay: bool = False


@dataclass(slots=True)
class PrefetchedTrack:
    item_id: str
    playable: wavelink.Playable
    resolved_at: float


@dataclass(slots=True)
class AlternativeState:
    query: str
    display_override: str | None
    expected_duration_ms: int | None
    artwork_url: str
    external_url: str
    requested_by: str | None
    candidates: list[SoundCloudEntry]
    current_index: int


def _format_duration_ms(ms: int | None) -> str:
    if not ms:
        return ""
    total = int(ms // 1000)
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _normalize_text(text: str) -> str:
    return re.sub(r"[^a-z0-9áéíóúñü\s]+", " ", text.lower()).strip()


def _is_too_short_preview(duration_ms: int, expected_duration_ms: int | None) -> bool:
    if not duration_ms or duration_ms >= _MIN_FULL_TRACK_MS:
        return False
    return expected_duration_ms is None or expected_duration_ms > 55_000


def _is_preview_url(url: str, fmt_id: str = "") -> bool:
    url_l = url.lower()
    fmt_l = fmt_id.lower()
    return (
        "cf-preview-media" in url_l
        or "/preview/" in url_l
        or "preview" in fmt_l
    )


def _track_key(track: wavelink.Playable) -> str:
    if track.extras:
        webpage = getattr(track.extras, "webpage_url", None)
        if webpage:
            return str(webpage).lower()
        display = getattr(track.extras, "display_title", None)
        if display:
            return str(display).lower()
    return (track.uri or f"{track.title}|{track.author}").lower()


def _detect_match_warning(
    query: str,
    entry: SoundCloudEntry,
    expected_duration_ms: int | None = None,
) -> str:
    """Devuelve un aviso legible si SoundCloud entregó una posible versión distinta a la buscada."""
    q_norm = _normalize_text(query)
    t_norm = _normalize_text(f"{entry.title} {entry.uploader}")
    reasons: list[str] = []

    unrequested_variants = [kw for kw in _VARIANT_KEYWORDS if kw in t_norm and kw not in q_norm]
    if unrequested_variants:
        reasons.append(f"variante detectada: {', '.join(unrequested_variants[:2])}")

    if expected_duration_ms and entry.duration_ms:
        diff_sec = abs(entry.duration_ms - expected_duration_ms) / 1000.0
        if diff_sec > 25:
            exp_s = _format_duration_ms(expected_duration_ms)
            got_s = _format_duration_ms(entry.duration_ms)
            reasons.append(f"duración distinta (esperada {exp_s}, encontrada {got_s})")

    q_words = [w for w in q_norm.split() if len(w) > 2]
    if q_words:
        hits = sum(1 for w in q_words if w in t_norm)
        ratio = hits / len(q_words)
        if ratio < 0.6:
            reasons.append("coincidencia parcial en título/artista")

    if not reasons:
        return ""
    return " · ".join(reasons)


def _score_entry(
    title: str,
    author: str,
    duration_ms: int,
    query: str,
    expected_duration_ms: int | None = None,
) -> float:
    """Ordena candidatos priorizando coincidencia exacta sin prohibir ningún estilo."""
    score = 0.0
    query_norm = _normalize_text(query)
    title_norm = _normalize_text(f"{title} {author}")

    if _is_too_short_preview(duration_ms, expected_duration_ms):
        score -= 100.0

    # Prioriza coincidencias sin etiquetas de variante si el usuario no las pidió.
    for kw in _VARIANT_KEYWORDS:
        if kw in title_norm and kw not in query_norm:
            score -= 16.0

    q_words = [w for w in query_norm.split() if len(w) > 1]
    if q_words:
        hits = sum(1 for w in q_words if w in title_norm)
        score += (hits / len(q_words)) * 35.0

    # Pequeño bono si el uploader aparece en la consulta (ej. cuenta oficial del artista).
    author_norm = _normalize_text(author)
    if author_norm and len(author_norm) > 2 and author_norm in query_norm:
        score += 12.0

    if expected_duration_ms and duration_ms:
        diff_sec = abs(duration_ms - expected_duration_ms) / 1000.0
        if diff_sec <= 8:
            score += 28.0
        elif diff_sec <= 20:
            score += 14.0
        elif diff_sec > 60:
            score -= 15.0

    return score


_YTDLP_CACHE_DIR = "/tmp/acria-ytdlp-cache"


def _ytdlp_search_soundcloud_flat(query: str, limit: int = 10) -> list[SoundCloudEntry]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "socket_timeout": 8,
        "cachedir": _YTDLP_CACHE_DIR,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
    if not info:
        return []
    raw_entries = info.get("entries") or []
    entries: list[SoundCloudEntry] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        url = item.get("webpage_url") or item.get("url") or ""
        title = (item.get("title") or "").strip()
        if not url or not title:
            continue
        uploader = (item.get("uploader") or item.get("artist") or "").strip()
        dur_sec = item.get("duration") or 0
        duration_ms = int(float(dur_sec) * 1000) if dur_sec else 0
        thumb = str(item.get("thumbnail") or "")
        entries.append(
            SoundCloudEntry(
                title=title,
                uploader=uploader,
                duration_ms=duration_ms,
                webpage_url=url,
                thumbnail=thumb,
            )
        )
    return entries


def _pick_stream_url(info: dict[str, Any]) -> tuple[str, bool, str] | None:
    """Devuelve (url, needs_transcode, format_desc). Rechaza previews de 30s."""
    formats = info.get("formats") or []

    def _rank(fmt: dict[str, Any]) -> tuple[int, float, bool]:
        proto = str(fmt.get("protocol") or "").lower()
        ext = str(fmt.get("ext") or "").lower()
        acodec = str(fmt.get("acodec") or "").lower()
        fmt_id = str(fmt.get("format_id") or "").lower()
        url = str(fmt.get("url") or "")
        url_l = url.lower()
        if not url or acodec == "none" or _is_preview_url(url, fmt_id):
            return (-100, 0.0, True)
        abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
        is_hls = "m3u8" in proto or ".m3u8" in url_l

        if not is_hls and proto in {"http", "https"} and ext in {"ogg", "opus"}:
            return (70, abr, False)
        if not is_hls and proto in {"http", "https"} and ext == "mp3" and abr >= 160:
            return (65, abr, False)

        if is_hls and ("aac" in fmt_id or "aac" in acodec or "/aac_" in url_l) and (abr >= 128 or "160" in fmt_id or "160" in url_l):
            return (60, abr or 160.0, True)

        if not is_hls and proto in {"http", "https"} and ext == "mp3":
            return (50, abr, False)
        if not is_hls and proto in {"http", "https"}:
            return (40, abr, False)

        if is_hls and ("aac" in fmt_id or "aac" in acodec or "/aac_" in url_l):
            return (30, abr, True)
        if is_hls and (ext == "mp3" or "mp3" in fmt_id):
            return (25, abr, True)
        if is_hls:
            return (20, abr, True)
        return (10, abr, True)

    best_fmt = max(formats, key=lambda f: _rank(f)[:2], default=None) if formats else None
    if best_fmt:
        prio, abr, needs_transcode = _rank(best_fmt)
        if prio > 0 and best_fmt.get("url"):
            fmt_id = str(best_fmt.get("format_id") or "?")
            acodec = str(best_fmt.get("acodec") or "?")
            abr_str = f"{int(round(abr))}k" if abr else "?k"
            return str(best_fmt["url"]), needs_transcode, f"{fmt_id}/{acodec}/{abr_str}"

    direct = str(info.get("url") or "")
    if direct and not _is_preview_url(direct):
        needs_transcode = ".m3u8" in direct.lower() or "/aac_" in direct.lower()
        return direct, needs_transcode, "direct"
    return None


def _ytdlp_extract_soundcloud_stream(
    url: str,
    expected_duration_ms: int | None = None,
) -> tuple[str, bool, SoundCloudEntry, str] | None:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 10,
        "cachedir": _YTDLP_CACHE_DIR,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not isinstance(info, dict):
        return None
    if "entries" in info and info["entries"]:
        first = next((e for e in info["entries"] if isinstance(e, dict)), None)
        if not first:
            return None
        info = first

    dur_sec = info.get("duration") or 0
    duration_ms = int(float(dur_sec) * 1000) if dur_sec else 0
    if _is_too_short_preview(duration_ms, expected_duration_ms):
        log.debug("Descartado preview corto (%d ms) en %s", duration_ms, url)
        return None

    picked = _pick_stream_url(info)
    if not picked:
        return None
    stream_url, needs_transcode, fmt_desc = picked
    title = (info.get("title") or "Pista de SoundCloud").strip()
    uploader = (info.get("uploader") or info.get("artist") or "").strip()
    webpage = str(info.get("webpage_url") or url)
    thumb = str(info.get("thumbnail") or "")
    entry = SoundCloudEntry(
        title=title,
        uploader=uploader,
        duration_ms=duration_ms,
        webpage_url=webpage,
        thumbnail=thumb,
    )
    return stream_url, needs_transcode, entry, fmt_desc


class MusicManager:
    def __init__(
        self,
        bot: discord.Client,
        uri: str,
        password: str,
        spotify: SpotifyClient | None = None,
    ) -> None:
        self.bot = bot
        self.uri = uri
        self.password = password
        self.spotify = spotify
        self._text_channels: dict[int, int] = {}
        self._autoplay_enabled: dict[int, bool] = {}
        self._history: dict[int, deque[str]] = {}
        self._pending_queue: dict[int, deque[QueuedItem]] = {}
        self._prefetched: dict[int, PrefetchedTrack] = {}
        self._prefetch_tasks: dict[int, tuple[str, asyncio.Task[None]]] = {}
        self._autoplay_fill_tasks: dict[int, asyncio.Task[None]] = {}
        self._guild_locks: dict[int, asyncio.Lock] = {}
        self._consecutive_failures: dict[int, int] = {}
        self._suggest_cache: dict[str, tuple[float, list[tuple[str, str]]]] = {}
        self._pick_cache: dict[str, tuple[float, SoundCloudEntry]] = {}
        self._alternatives: dict[int, AlternativeState] = {}
        self._pending_alternatives: dict[str, AlternativeState] = {}
        self._stream_proxy = LocalStreamProxy()

    def _get_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._guild_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._guild_locks[guild_id] = lock
        return lock

    def _get_queue(self, guild_id: int) -> deque[QueuedItem]:
        q = self._pending_queue.get(guild_id)
        if q is None:
            q = deque()
            self._pending_queue[guild_id] = q
        return q

    def get_queue_titles(self, guild_id: int, limit: int = 10) -> list[str]:
        q = self._pending_queue.get(guild_id)
        if not q:
            return []
        return [item.display_title for item in list(q)[:limit]]

    def get_queue_length(self, guild_id: int) -> int:
        q = self._pending_queue.get(guild_id)
        return len(q) if q else 0

    def has_alternatives(self, guild_id: int) -> bool:
        alt = self._alternatives.get(guild_id)
        return bool(alt and len(alt.candidates) > 1)

    async def connect_node(self) -> None:
        await self._stream_proxy.start()
        node = wavelink.Node(uri=self.uri, password=self.password)
        await wavelink.Pool.connect(nodes=[node], client=self.bot, cache_capacity=100)
        log.info("Nodo Lavalink conectado en %s", self.uri)
        asyncio.create_task(self._warmup_soundcloud())

    async def close(self) -> None:
        for _, task in self._prefetch_tasks.values():
            if not task.done():
                task.cancel()
        self._prefetch_tasks.clear()
        for task in self._autoplay_fill_tasks.values():
            if not task.done():
                task.cancel()
        self._autoplay_fill_tasks.clear()
        self._pending_queue.clear()
        self._prefetched.clear()
        self._alternatives.clear()
        self._pending_alternatives.clear()
        await self._stream_proxy.stop()

    async def _warmup_soundcloud(self) -> None:
        try:
            await asyncio.to_thread(_ytdlp_search_soundcloud_flat, "music", 1)
            log.info("Caché de búsqueda SoundCloud (yt-dlp) listo.")
        except Exception as exc:
            log.debug("Warmup SoundCloud omitido: %s", exc)

    def get_text_channel_id(self, guild_id: int) -> int | None:
        return self._text_channels.get(guild_id)

    def is_autoplay_enabled(self, guild_id: int) -> bool:
        return self._autoplay_enabled.get(guild_id, True)

    def _drop_autoplay_items(self, guild_id: int) -> None:
        self._cancel_autoplay_fill(guild_id)
        q = self._pending_queue.get(guild_id)
        if not q:
            return
        kept = deque(item for item in q if not item.is_autoplay)
        if len(kept) != len(q):
            self._pending_queue[guild_id] = kept
            cached = self._prefetched.get(guild_id)
            if cached and (not kept or kept[0].item_id != cached.item_id):
                self._prefetched.pop(guild_id, None)

    def set_autoplay(self, guild_id: int, enabled: bool) -> None:
        self._autoplay_enabled[guild_id] = enabled
        if not enabled:
            self._drop_autoplay_items(guild_id)
        else:
            guild = self.bot.get_guild(guild_id)
            player = self.get_player(guild) if guild else None
            if player and player.connected and player.current and self.get_queue_length(guild_id) == 0:
                self._schedule_autoplay_fill(guild_id, player.current)

    def remember_track(self, guild_id: int, track: wavelink.Playable) -> None:
        hist = self._history.setdefault(guild_id, deque(maxlen=100))
        key = _track_key(track)
        if key not in hist:
            hist.append(key)
        if track.extras:
            display = getattr(track.extras, "display_title", None)
            if display:
                norm_disp = _normalize_text(str(display))
                if norm_disp and norm_disp not in hist:
                    hist.append(norm_disp)

    def _cancel_autoplay_fill(self, guild_id: int) -> None:
        task = self._autoplay_fill_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()

    def _schedule_autoplay_fill(self, guild_id: int, seed_track: wavelink.Playable) -> None:
        """Si la cola quedó vacía y Autoplay está ON, pre-carga 1 pista recomendada para 0 pausas."""
        if not self.is_autoplay_enabled(guild_id):
            return
        q = self._pending_queue.get(guild_id)
        if q and len(q) > 0:
            return
        running = self._autoplay_fill_tasks.get(guild_id)
        if running and not running.done():
            return

        async def _fill() -> None:
            try:
                next_track = await self._pick_autoplay_track(guild_id, seed_track)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.debug("Pre-carga autoplay falló: %s", exc)
                return
            if next_track is None:
                return

            guild = self.bot.get_guild(guild_id)
            player = self.get_player(guild) if guild else None
            if not player or not player.connected or not self.is_autoplay_enabled(guild_id):
                return

            queue_now = self._get_queue(guild_id)
            if len(queue_now) > 0:
                return

            extras = dict(next_track.extras) if next_track.extras else {}
            extras["autoplay"] = True
            next_track.extras = extras
            display = str(extras.get("display_title") or next_track.title)
            webpage = extras.get("webpage_url")
            item = QueuedItem(
                item_id=secrets.token_hex(6),
                display_title=display,
                requested_by=None,
                query=str(webpage) if webpage else (next_track.uri or display),
                artwork_url=str(extras.get("artwork_url") or ""),
                external_url=str(extras.get("external_url") or ""),
                is_autoplay=True,
            )
            queue_now.append(item)
            self._prefetched[guild_id] = PrefetchedTrack(
                item_id=item.item_id,
                playable=next_track,
                resolved_at=time.monotonic(),
            )
            log.info("Autoplay pre-cargado en guild %s: %s", guild_id, display)

        self._autoplay_fill_tasks[guild_id] = asyncio.create_task(_fill())

    def on_track_started(self, guild_id: int, track: wavelink.Playable) -> None:
        self.remember_track(guild_id, track)
        self._consecutive_failures[guild_id] = 0
        alt_id = getattr(track.extras, "alt_state_id", None) if track.extras else None
        if alt_id and str(alt_id) in self._pending_alternatives:
            self._alternatives[guild_id] = self._pending_alternatives.pop(str(alt_id))
            if len(self._pending_alternatives) > 32:
                self._pending_alternatives.pop(next(iter(self._pending_alternatives)))
        else:
            self._alternatives.pop(guild_id, None)
        if self.get_queue_length(guild_id) > 0:
            self._schedule_prefetch(guild_id)
        else:
            self._schedule_autoplay_fill(guild_id, track)

    def get_player(self, guild: discord.Guild) -> wavelink.Player | None:
        vc = guild.voice_client
        if isinstance(vc, wavelink.Player):
            return vc
        return None

    async def ensure_player(self, interaction: discord.Interaction) -> wavelink.Player | None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return None
        if not interaction.user.voice or not interaction.user.voice.channel:
            return None

        target_channel = interaction.user.voice.channel
        player = self.get_player(interaction.guild)
        if player is None:
            player = await target_channel.connect(cls=wavelink.Player)  # type: ignore[assignment]
            player.autoplay = wavelink.AutoPlayMode.disabled
            self._autoplay_enabled.setdefault(interaction.guild.id, True)
        else:
            player.autoplay = wavelink.AutoPlayMode.disabled
            if player.channel != target_channel:
                await player.move_to(target_channel)

        if interaction.channel_id:
            self._text_channels[interaction.guild.id] = interaction.channel_id
        return player

    async def _load_soundcloud_url_into_lavalink(
        self,
        sc_url: str,
        *,
        display_override: str | None = None,
        expected_duration_ms: int | None = None,
        search_query: str = "",
        artwork_url: str = "",
        external_url: str = "",
    ) -> wavelink.Playable | None:
        extracted = await asyncio.to_thread(
            _ytdlp_extract_soundcloud_stream,
            sc_url,
            expected_duration_ms,
        )
        if extracted is None:
            return None
        stream_url, needs_transcode, entry, fmt_desc = extracted

        if needs_transcode:
            webpage_for_refresh = entry.webpage_url

            async def _refresh_stream_url() -> str | None:
                fresh = await asyncio.to_thread(
                    _ytdlp_extract_soundcloud_stream,
                    webpage_for_refresh,
                    expected_duration_ms,
                )
                return fresh[0] if fresh else None

            target_url = self._stream_proxy.register(stream_url, refresh_fn=_refresh_stream_url)
        else:
            target_url = stream_url

        loaded = await wavelink.Playable.search(target_url)
        if not loaded:
            return None
        track = loaded.tracks[0] if isinstance(loaded, wavelink.Playlist) else loaded[0]
        label = display_override or entry.display_title
        match_warning = (
            _detect_match_warning(search_query, entry, expected_duration_ms)
            if search_query
            else ""
        )
        log.info(
            "Audio resuelto: %s [%s, proxy=%s, dur=%s, sc='%s'%s]",
            label,
            fmt_desc,
            "sí" if needs_transcode else "no",
            _format_duration_ms(entry.duration_ms) or "?",
            entry.display_title,
            f", aviso={match_warning}" if match_warning else "",
        )
        track.extras = {
            "display_title": label,
            "source_title": entry.title,
            "source_author": entry.uploader,
            "webpage_url": entry.webpage_url,
            "external_url": external_url or entry.webpage_url,
            "artwork_url": artwork_url or entry.thumbnail,
            "duration_ms": entry.duration_ms or expected_duration_ms or 0,
            "format_desc": fmt_desc,
            "uses_proxy": needs_transcode,
            "match_warning": match_warning,
        }
        return track

    def _register_alt_state(
        self,
        track: wavelink.Playable,
        state: AlternativeState,
    ) -> None:
        if len(state.candidates) <= 1:
            return
        alt_id = secrets.token_hex(6)
        self._pending_alternatives[alt_id] = state
        extras: dict[str, object] = dict(track.extras) if track.extras else {}
        extras["alt_state_id"] = alt_id
        extras["alt_index"] = state.current_index + 1
        extras["alt_total"] = len(state.candidates)
        track.extras = extras

    async def search(
        self,
        query: str,
        *,
        expected_duration_ms: int | None = None,
        display_override: str | None = None,
        artwork_url: str = "",
        external_url: str = "",
        requested_by: str | None = None,
    ) -> list[wavelink.Playable]:
        cleaned = query.strip()
        if not cleaned:
            return []

        if cleaned.startswith("scpick:"):
            pick_id = cleaned.split(":", 1)[1].strip()
            picked = self._pick_cache.get(pick_id)
            if picked is not None:
                _, entry = picked
                track = await self._load_soundcloud_url_into_lavalink(
                    entry.webpage_url,
                    display_override=display_override,
                    expected_duration_ms=entry.duration_ms or expected_duration_ms,
                    artwork_url=artwork_url or entry.thumbnail,
                    external_url=external_url or entry.webpage_url,
                )
                return [track] if track else []
            return []

        if _SOUNDCLOUD_URL_RE.match(cleaned):
            track = await self._load_soundcloud_url_into_lavalink(
                cleaned,
                display_override=display_override,
                expected_duration_ms=expected_duration_ms,
                artwork_url=artwork_url,
                external_url=external_url,
            )
            return [track] if track else []

        if _URL_RE.match(cleaned):
            loaded = await wavelink.Playable.search(cleaned)
            if not loaded:
                return []
            if isinstance(loaded, wavelink.Playlist):
                return list(loaded.tracks)
            return list(loaded)

        entries = await asyncio.to_thread(_ytdlp_search_soundcloud_flat, cleaned, 10)
        if not entries:
            return []

        filtered = [e for e in entries if not _is_too_short_preview(e.duration_ms, expected_duration_ms)]
        if not filtered:
            return []

        filtered.sort(
            key=lambda e: _score_entry(
                e.title,
                e.uploader,
                e.duration_ms,
                cleaned,
                expected_duration_ms,
            ),
            reverse=True,
        )

        candidates = filtered[:8]
        for idx, candidate in enumerate(candidates):
            try:
                track = await self._load_soundcloud_url_into_lavalink(
                    candidate.webpage_url,
                    display_override=display_override,
                    expected_duration_ms=expected_duration_ms,
                    search_query=cleaned,
                    artwork_url=artwork_url,
                    external_url=external_url,
                )
            except Exception as exc:
                log.debug("Fallo cargando candidato '%s': %s", candidate.webpage_url, exc)
                continue
            if track is not None:
                self._register_alt_state(
                    track,
                    AlternativeState(
                        query=cleaned,
                        display_override=display_override,
                        expected_duration_ms=expected_duration_ms,
                        artwork_url=artwork_url,
                        external_url=external_url,
                        requested_by=requested_by,
                        candidates=candidates,
                        current_index=idx,
                    ),
                )
                return [track]
        return []

    async def search_best_soundcloud(
        self,
        sp_track: SpotifyTrack,
        *,
        requested_by: str | None = None,
    ) -> wavelink.Playable | None:
        candidates = await self.search(
            sp_track.search_query,
            expected_duration_ms=sp_track.duration_ms,
            display_override=sp_track.display_name,
            artwork_url=sp_track.image_url,
            external_url=sp_track.url,
            requested_by=requested_by,
        )
        if not candidates and sp_track.primary_artist:
            candidates = await self.search(
                sp_track.title,
                expected_duration_ms=sp_track.duration_ms,
                display_override=sp_track.display_name,
                artwork_url=sp_track.image_url,
                external_url=sp_track.url,
                requested_by=requested_by,
            )
        if not candidates:
            return None
        track = candidates[0]
        extras = dict(track.extras) if track.extras else {}
        extras["seed_title"] = sp_track.title
        extras["seed_artist"] = sp_track.primary_artist
        track.extras = extras
        return track

    async def search_suggestions(self, query: str, limit: int = 15) -> list[tuple[str, str]]:
        cleaned = query.strip()
        if not cleaned:
            return []
        fetch_limit = max(limit, 15)
        key = cleaned.lower()
        now = asyncio.get_running_loop().time()
        cached = self._suggest_cache.get(key)
        if cached and now - cached[0] < 30.0:
            return cached[1][:limit]

        entries = await asyncio.to_thread(_ytdlp_search_soundcloud_flat, cleaned, fetch_limit)
        if not entries:
            return []
        entries = [e for e in entries if not _is_too_short_preview(e.duration_ms, None)] or entries
        entries.sort(
            key=lambda e: _score_entry(e.title, e.uploader, e.duration_ms, cleaned),
            reverse=True,
        )
        results: list[tuple[str, str]] = []
        for entry in entries[:fetch_limit]:
            dur = _format_duration_ms(entry.duration_ms)
            meta_parts = [p for p in (entry.uploader, dur) if p]
            label = f"{entry.title} ({' · '.join(meta_parts)})" if meta_parts else entry.title
            if len(label) > 96:
                label = label[:93] + "..."
            if len(entry.webpage_url) <= 100:
                value = entry.webpage_url
            else:
                pick_id = hashlib.sha1(entry.webpage_url.encode("utf-8")).hexdigest()[:12]
                self._pick_cache[pick_id] = (now, entry)
                if len(self._pick_cache) > 256:
                    self._pick_cache.pop(next(iter(self._pick_cache)))
                value = f"scpick:{pick_id}"
            results.append((label, value))
        self._suggest_cache[key] = (now, results)
        if len(self._suggest_cache) > 64:
            self._suggest_cache.pop(next(iter(self._suggest_cache)))
        return results[:limit]

    async def _resolve_queued_item(self, item: QueuedItem) -> wavelink.Playable | None:
        playable: wavelink.Playable | None = None
        if item.spotify_track is not None:
            playable = await self.search_best_soundcloud(
                item.spotify_track,
                requested_by=item.requested_by,
            )
        elif item.query:
            tracks = await self.search(
                item.query,
                expected_duration_ms=item.expected_duration_ms,
                display_override=item.display_title,
                artwork_url=item.artwork_url,
                external_url=item.external_url,
                requested_by=item.requested_by,
            )
            playable = tracks[0] if tracks else None

        if playable is None:
            return None
        extras: dict[str, object] = dict(playable.extras) if playable.extras else {}
        if item.requested_by:
            extras["requested_by"] = item.requested_by
        if item.display_title:
            extras["display_title"] = item.display_title
        if item.is_autoplay:
            extras["autoplay"] = True
        playable.extras = extras
        return playable

    def _cancel_prefetch(self, guild_id: int) -> None:
        existing = self._prefetch_tasks.pop(guild_id, None)
        if existing and not existing[1].done():
            existing[1].cancel()

    def _schedule_prefetch(self, guild_id: int) -> None:
        q = self._pending_queue.get(guild_id)
        if not q:
            self._cancel_prefetch(guild_id)
            self._prefetched.pop(guild_id, None)
            return

        head = q[0]
        cached = self._prefetched.get(guild_id)
        if (
            cached is not None
            and cached.item_id == head.item_id
            and (time.monotonic() - cached.resolved_at) < _PREFETCH_MAX_AGE_SEC
        ):
            return

        running = self._prefetch_tasks.get(guild_id)
        if running is not None and running[0] == head.item_id and not running[1].done():
            return

        self._cancel_prefetch(guild_id)

        async def _run_prefetch(target: QueuedItem) -> None:
            try:
                playable = await self._resolve_queued_item(target)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.debug("Prefetch falló para '%s': %s", target.display_title, exc)
                playable = None

            queue_now = self._pending_queue.get(guild_id)
            if not queue_now or queue_now[0].item_id != target.item_id:
                return

            if playable is not None:
                self._prefetched[guild_id] = PrefetchedTrack(
                    item_id=target.item_id,
                    playable=playable,
                    resolved_at=time.monotonic(),
                )
            else:
                log.info("Omitida pista sin stream válido en cola: %s", target.display_title)
                queue_now.popleft()
                self._prefetched.pop(guild_id, None)
                self._schedule_prefetch(guild_id)

        task = asyncio.create_task(_run_prefetch(head))
        self._prefetch_tasks[guild_id] = (head.item_id, task)

    async def _pop_next_playable_locked(self, guild_id: int) -> wavelink.Playable | None:
        q = self._get_queue(guild_id)
        while q:
            head = q[0]

            running = self._prefetch_tasks.get(guild_id)
            if running is not None and running[0] == head.item_id and not running[1].done():
                try:
                    await running[1]
                except asyncio.CancelledError:
                    pass
                if not q or q[0].item_id != head.item_id:
                    continue

            item = q.popleft()
            cached = self._prefetched.pop(guild_id, None)
            if (
                cached is not None
                and cached.item_id == item.item_id
                and (time.monotonic() - cached.resolved_at) < _PREFETCH_MAX_AGE_SEC
            ):
                return cached.playable

            try:
                playable = await self._resolve_queued_item(item)
            except Exception as exc:
                log.warning("Error resolviendo '%s' de la cola: %s", item.display_title, exc)
                continue
            if playable is not None:
                return playable
            log.info("Omitida pista sin stream válido: %s", item.display_title)
        return None

    async def enqueue_and_play(
        self,
        player: wavelink.Player,
        track: wavelink.Playable,
        requested_by: str | None,
        *,
        display_title: str | None = None,
    ) -> bool:
        if not player.guild:
            return False
        guild_id = player.guild.id
        extras: dict[str, object] = dict(track.extras) if track.extras else {}
        if requested_by:
            extras["requested_by"] = requested_by
        if display_title:
            extras["display_title"] = display_title
        track.extras = extras

        final_title = str(extras.get("display_title") or track.title)
        webpage = extras.get("webpage_url")
        source_ref = str(webpage) if webpage else (track.uri or final_title)
        artwork = str(extras.get("artwork_url") or "")
        ext_url = str(extras.get("external_url") or "")

        async with self._get_lock(guild_id):
            self._consecutive_failures[guild_id] = 0
            if not player.playing and not player.current:
                await player.play(track)
                self._schedule_prefetch(guild_id)
                return True

            self._drop_autoplay_items(guild_id)
            q = self._get_queue(guild_id)
            item = QueuedItem(
                item_id=secrets.token_hex(6),
                display_title=final_title,
                requested_by=requested_by,
                query=source_ref,
                artwork_url=artwork,
                external_url=ext_url,
            )
            q.append(item)
            if len(q) == 1:
                self._prefetched[guild_id] = PrefetchedTrack(
                    item_id=item.item_id,
                    playable=track,
                    resolved_at=time.monotonic(),
                )
            return False

    async def enqueue_spotify_tracks(
        self,
        player: wavelink.Player,
        sp_tracks: list[SpotifyTrack],
        requested_by: str,
    ) -> tuple[str | None, bool, int]:
        if not sp_tracks or not player.guild:
            return None, False, 0
        guild_id = player.guild.id

        if player.playing or player.current:
            async with self._get_lock(guild_id):
                self._drop_autoplay_items(guild_id)
                q = self._get_queue(guild_id)
                for sp_track in sp_tracks:
                    q.append(
                        QueuedItem(
                            item_id=secrets.token_hex(6),
                            display_title=sp_track.display_name,
                            requested_by=requested_by,
                            spotify_track=sp_track,
                            expected_duration_ms=sp_track.duration_ms,
                            artwork_url=sp_track.image_url,
                            external_url=sp_track.url,
                        )
                    )
                self._schedule_prefetch(guild_id)
            return sp_tracks[0].display_name, False, max(0, len(sp_tracks) - 1)

        first_playable: wavelink.Playable | None = None
        first_title: str | None = None
        started_index = 0
        for idx, sp_track in enumerate(sp_tracks):
            try:
                playable = await self.search_best_soundcloud(sp_track, requested_by=requested_by)
            except Exception as exc:
                log.debug("No se pudo resolver '%s': %s", sp_track.search_query, exc)
                continue
            if playable is not None:
                extras = dict(playable.extras) if playable.extras else {}
                extras["requested_by"] = requested_by
                extras["display_title"] = sp_track.display_name
                playable.extras = extras
                first_playable = playable
                first_title = sp_track.display_name
                started_index = idx
                break

        if first_playable is None or first_title is None:
            return None, False, 0

        remaining = sp_tracks[started_index + 1 :]
        async with self._get_lock(guild_id):
            self._consecutive_failures[guild_id] = 0
            q = self._get_queue(guild_id)
            for item in remaining:
                q.append(
                    QueuedItem(
                        item_id=secrets.token_hex(6),
                        display_title=item.display_name,
                        requested_by=requested_by,
                        spotify_track=item,
                        expected_duration_ms=item.duration_ms,
                        artwork_url=item.image_url,
                        external_url=item.url,
                    )
                )
            await player.play(first_playable)
            self._schedule_prefetch(guild_id)

        return first_title, True, len(remaining)

    async def try_alternative_version(self, guild: discord.Guild) -> tuple[bool, str]:
        """Prueba el siguiente candidato de SoundCloud para la canción actual."""
        player = self.get_player(guild)
        if not player or not player.connected:
            return False, "No estoy conectada a un canal de voz."
        guild_id = guild.id

        async with self._get_lock(guild_id):
            alt = self._alternatives.get(guild_id)
            if not alt or len(alt.candidates) <= 1:
                return False, "No hay otras versiones alternativas guardadas para esta canción."

            total = len(alt.candidates)
            for offset in range(1, total):
                next_idx = (alt.current_index + offset) % total
                cand = alt.candidates[next_idx]
                try:
                    track = await self._load_soundcloud_url_into_lavalink(
                        cand.webpage_url,
                        display_override=alt.display_override,
                        expected_duration_ms=alt.expected_duration_ms,
                        search_query=alt.query,
                        artwork_url=alt.artwork_url,
                        external_url=alt.external_url,
                    )
                except Exception as exc:
                    log.debug("Candidato alternativo #%d falló: %s", next_idx + 1, exc)
                    continue
                if track is None:
                    continue

                alt.current_index = next_idx
                extras: dict[str, object] = dict(track.extras) if track.extras else {}
                if alt.requested_by:
                    extras["requested_by"] = alt.requested_by
                track.extras = extras
                self._register_alt_state(track, alt)
                await player.play(track, replace=True)
                return True, f"Probando opción {next_idx + 1}/{total}: **{cand.display_title}**"

            return False, "Ninguna otra versión alternativa de SoundCloud pudo reproducirse (DRM o preview)."

    async def toggle_pause(self, guild: discord.Guild) -> bool | None:
        """Alterna pausa/reanudación. Devuelve el nuevo estado (True=pausado, False=reproduciendo, None=inactivo)."""
        player = self.get_player(guild)
        if not player or not player.connected or not player.current:
            return None
        new_paused = not player.paused
        await player.pause(new_paused)
        return new_paused

    async def _play_next_locked(
        self,
        player: wavelink.Player,
        guild_id: int,
        seed_track: wavelink.Playable | None,
        *,
        replace_current: bool,
    ) -> bool:
        next_track = await self._pop_next_playable_locked(guild_id)
        if next_track is None and self.is_autoplay_enabled(guild_id) and seed_track is not None:
            next_track = await self._pick_autoplay_track(guild_id, seed_track)
            if next_track is not None:
                extras = dict(next_track.extras) if next_track.extras else {}
                extras["autoplay"] = True
                next_track.extras = extras

        if next_track is None:
            if replace_current and (player.playing or player.current):
                await player.stop()
            self._alternatives.pop(guild_id, None)
            await self.bot.change_presence(activity=None)
            return False

        await player.play(next_track, replace=replace_current)
        self._schedule_prefetch(guild_id)
        return True

    async def handle_track_end(
        self,
        player: wavelink.Player,
        ended_track: wavelink.Playable,
        reason: str,
    ) -> None:
        if not player.guild or not player.connected:
            return
        guild_id = player.guild.id
        self.remember_track(guild_id, ended_track)

        reason_l = reason.lower()
        if reason_l in {"replaced", "stopped", "cleanup"}:
            self._consecutive_failures[guild_id] = 0
            return

        async with self._get_lock(guild_id):
            if not player.connected or player.playing:
                return

            if reason_l == "load_failed":
                fails = self._consecutive_failures.get(guild_id, 0) + 1
                self._consecutive_failures[guild_id] = fails
                if fails >= _MAX_CONSECUTIVE_FAILURES:
                    log.warning(
                        "Reproducción pausada tras %d fallos seguidos en guild %s",
                        fails,
                        guild_id,
                    )
                    channel_id = self.get_text_channel_id(guild_id)
                    if channel_id:
                        channel = self.bot.get_channel(channel_id)
                        if isinstance(channel, (discord.TextChannel, discord.Thread)):
                            try:
                                await channel.send(
                                    "⚠️ Varias pistas fallaron seguidas al cargar. Usa `/skip` o `/play` para continuar."
                                )
                            except discord.HTTPException:
                                pass
                    return
            else:
                self._consecutive_failures[guild_id] = 0

            try:
                await self._play_next_locked(
                    player,
                    guild_id,
                    seed_track=ended_track,
                    replace_current=False,
                )
            except Exception as exc:
                log.warning("Error avanzando a la siguiente pista: %s", exc)

    async def _pick_autoplay_track(
        self,
        guild_id: int,
        seed_track: wavelink.Playable,
    ) -> wavelink.Playable | None:
        seen = set(self._history.get(guild_id, ()))
        seen.add(_track_key(seed_track))
        seed_display = (
            getattr(seed_track.extras, "display_title", None) if seed_track.extras else None
        ) or seed_track.title
        seen.add(_normalize_text(str(seed_display)))

        seed_author = (
            (getattr(seed_track.extras, "seed_artist", None) if seed_track.extras else None)
            or (getattr(seed_track.extras, "source_author", None) if seed_track.extras else None)
            or seed_track.author
        )
        seed_title = (
            (getattr(seed_track.extras, "seed_title", None) if seed_track.extras else None)
            or (getattr(seed_track.extras, "source_title", None) if seed_track.extras else None)
            or seed_track.title
        )

        # 1) Radio vía Spotify Search por el mismo artista (variando offset para variedad).
        if (
            self.spotify
            and self.spotify.configured
            and seed_author
            and str(seed_author).lower() not in {"unknown", "unknown artist", "various artists"}
        ):
            try:
                sp_artist_tracks = await self.spotify.search_artist_tracks(
                    str(seed_author),
                    limit=10,
                    offset=random.choice([0, 5, 10, 15]),
                )
                random.shuffle(sp_artist_tracks)
                for sp_track in sp_artist_tracks[:6]:
                    norm_name = _normalize_text(sp_track.display_name)
                    if norm_name in seen or _normalize_text(sp_track.title) == _normalize_text(str(seed_title)):
                        continue
                    cand = await self.search_best_soundcloud(sp_track)
                    if cand and _track_key(cand) not in seen:
                        return cand
            except Exception as exc:
                log.debug("Autoplay Spotify artista falló: %s", exc)

        # 2) Relacionados en SoundCloud por artista y palabras clave del título.
        queries: list[str] = []
        if seed_author and str(seed_author).lower() not in {"unknown", "unknown artist", "various artists"}:
            queries.append(str(seed_author))
        title_words = [w for w in _normalize_text(str(seed_title)).split() if len(w) > 3]
        if title_words:
            queries.append(" ".join(title_words[:3]))

        for q in queries:
            try:
                entries = await asyncio.to_thread(_ytdlp_search_soundcloud_flat, q, 12)
            except Exception:
                continue
            fresh = [
                e
                for e in entries
                if e.webpage_url.lower() not in seen
                and _normalize_text(e.display_title) not in seen
                and not _is_too_short_preview(e.duration_ms, None)
            ]
            random.shuffle(fresh)
            for candidate in fresh[:4]:
                try:
                    loaded = await self._load_soundcloud_url_into_lavalink(candidate.webpage_url)
                except Exception:
                    continue
                if loaded is not None:
                    return loaded

        # 3) Respaldo infinito: toda tu biblioteca de Me Gusta de Spotify (en caché 5 min).
        if self.spotify and self.spotify.user_authenticated:
            try:
                liked = await self.spotify.get_liked_tracks(limit=None, use_cache=True)
                if liked:
                    unseen_liked = [
                        tr for tr in liked if _normalize_text(tr.display_name) not in seen
                    ]
                    pool = unseen_liked if unseen_liked else list(liked)
                    random.shuffle(pool)
                    for sp_track in pool[:6]:
                        cand = await self.search_best_soundcloud(sp_track)
                        if cand is not None:
                            return cand
            except Exception as exc:
                log.debug("Respaldo autoplay desde Spotify Me Gusta falló: %s", exc)

        # 4) Último recurso: búsqueda general en SoundCloud para nunca quedar en silencio.
        try:
            fallback_entries = await asyncio.to_thread(_ytdlp_search_soundcloud_flat, "chill mix music", 8)
            fresh_fb = [
                e
                for e in fallback_entries
                if e.webpage_url.lower() not in seen and not _is_too_short_preview(e.duration_ms, None)
            ]
            random.shuffle(fresh_fb)
            for candidate in fresh_fb[:3]:
                loaded = await self._load_soundcloud_url_into_lavalink(candidate.webpage_url)
                if loaded is not None:
                    return loaded
        except Exception:
            pass

        return None

    async def skip(self, guild: discord.Guild) -> bool:
        player = self.get_player(guild)
        if not player or not player.connected:
            return False
        guild_id = guild.id
        async with self._get_lock(guild_id):
            had_something = bool(player.playing or player.current or self.get_queue_length(guild_id) > 0)
            if not had_something:
                return False
            self._consecutive_failures[guild_id] = 0
            seed = player.current
            await self._play_next_locked(
                player,
                guild_id,
                seed_track=seed,
                replace_current=True,
            )
            return True

    async def cleanup_guild_state(self, guild_id: int) -> None:
        self._cancel_prefetch(guild_id)
        self._cancel_autoplay_fill(guild_id)
        self._pending_queue.pop(guild_id, None)
        self._prefetched.pop(guild_id, None)
        self._alternatives.pop(guild_id, None)
        self._consecutive_failures.pop(guild_id, None)
        self._text_channels.pop(guild_id, None)

    async def stop_and_disconnect(self, guild: discord.Guild) -> None:
        guild_id = guild.id
        # Nota: NO sobreescribimos _autoplay_enabled aquí para respetar tu preferencia en la próxima sesión.
        await self.cleanup_guild_state(guild_id)
        player = self.get_player(guild)
        if player:
            player.queue.clear()
            await player.disconnect()
        elif guild.voice_client:
            await guild.voice_client.disconnect(force=True)
        else:
            await guild.change_voice_state(channel=None)
        await self.bot.change_presence(activity=None)

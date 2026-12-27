from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import tempfile
from collections import deque
from dataclasses import dataclass
from typing import Any

import discord
import wavelink
import yt_dlp

from src.music.spotify_client import SpotifyClient, SpotifyTrack
from src.music.stream_proxy import LocalStreamProxy

log = logging.getLogger("bot-de-discord.music")

_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_SOUNDCLOUD_URL_RE = re.compile(r"^https?://(?:www\.|m\.)?soundcloud\.com/", re.IGNORECASE)
_NOISE_KEYWORDS = (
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
)

_YTDLP_CACHE_DIR = os.path.join(tempfile.gettempdir(), "discord-music-ytdlp-cache")


@dataclass(frozen=True, slots=True)
class SoundCloudEntry:
    title: str
    uploader: str
    duration_ms: int
    webpage_url: str

    @property
    def display_title(self) -> str:
        if self.uploader and self.uploader.lower() not in self.title.lower():
            return f"{self.title} — {self.uploader}"
        return self.title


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


def _track_key(track: wavelink.Playable) -> str:
    if track.extras:
        webpage = getattr(track.extras, "webpage_url", None)
        if webpage:
            return str(webpage).lower()
        display = getattr(track.extras, "display_title", None)
        if display:
            return str(display).lower()
    return (track.uri or f"{track.title}|{track.author}").lower()


def _score_entry(
    title: str,
    author: str,
    duration_ms: int,
    query: str,
    expected_duration_ms: int | None = None,
) -> float:
    score = 0.0
    query_norm = _normalize_text(query)
    title_norm = _normalize_text(f"{title} {author}")

    # Evita previews de 30s (SoundCloud Go+) salvo que la canción esperada sea corta.
    if duration_ms and duration_ms < 45_000:
        if not expected_duration_ms or expected_duration_ms > 55_000:
            score -= 60.0

    # Penaliza remixes/covers/slowed si el usuario no los pidió.
    for kw in _NOISE_KEYWORDS:
        if kw in title_norm and kw not in query_norm:
            score -= 18.0

    # Coincidencia de palabras del query en título/artista.
    q_words = [w for w in query_norm.split() if len(w) > 1]
    if q_words:
        hits = sum(1 for w in q_words if w in title_norm)
        score += (hits / len(q_words)) * 30.0

    # Cercanía de duración si tenemos metadato de Spotify.
    if expected_duration_ms and duration_ms:
        diff_sec = abs(duration_ms - expected_duration_ms) / 1000.0
        if diff_sec <= 10:
            score += 25.0
        elif diff_sec <= 25:
            score += 12.0
        elif diff_sec > 90:
            score -= 15.0

    return score


def _ytdlp_search_soundcloud_flat(query: str, limit: int = 8) -> list[SoundCloudEntry]:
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
        entries.append(
            SoundCloudEntry(
                title=title,
                uploader=uploader,
                duration_ms=duration_ms,
                webpage_url=url,
            )
        )
    return entries


def _pick_stream_url(info: dict[str, Any]) -> tuple[str, bool] | None:
    """Devuelve (url, needs_transcode). Si solo hay HLS/AAC, needs_transcode=True para pasar por FFmpeg."""
    formats = info.get("formats") or []

    def _rank(fmt: dict[str, Any]) -> tuple[int, float, bool]:
        proto = str(fmt.get("protocol") or "").lower()
        ext = str(fmt.get("ext") or "").lower()
        acodec = str(fmt.get("acodec") or "").lower()
        fmt_id = str(fmt.get("format_id") or "").lower()
        url = str(fmt.get("url") or "")
        url_l = url.lower()
        if not url or acodec == "none":
            return (-100, 0.0, True)
        abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
        is_hls = "m3u8" in proto or ".m3u8" in url_l

        # 1) Directos sin transcode de alta calidad (Opus/OGG o MP3 >= 160 kbps):
        if not is_hls and proto in {"http", "https"} and ext in {"ogg", "opus"}:
            return (70, abr, False)
        if not is_hls and proto in {"http", "https"} and ext == "mp3" and abr >= 160:
            return (65, abr, False)

        # 2) HLS AAC de mayor bitrate (ej. aac_160k) -> FLAC 48kHz sin pérdida (mejor que MP3 128k):
        if (
            is_hls
            and ("aac" in fmt_id or "aac" in acodec or "/aac_" in url_l)
            and (abr >= 128 or "160" in fmt_id or "160" in url_l)
        ):
            return (60, abr or 160.0, True)

        # 3) Directos HTTP estándar (MP3 128k u otros):
        if not is_hls and proto in {"http", "https"} and ext == "mp3":
            return (50, abr, False)
        if not is_hls and proto in {"http", "https"}:
            return (40, abr, False)

        # 4) Resto de HLS (aac_96k, hls_mp3, etc.) -> FLAC 48kHz:
        if is_hls and ("aac" in fmt_id or "aac" in acodec or "/aac_" in url_l):
            return (30, abr, True)
        if is_hls and (ext == "mp3" or "mp3" in fmt_id):
            return (25, abr, True)
        if is_hls:
            return (20, abr, True)
        return (10, abr, True)

    best_fmt = max(formats, key=lambda f: _rank(f)[:2], default=None) if formats else None
    if best_fmt:
        prio, _, needs_transcode = _rank(best_fmt)
        if prio > 0 and best_fmt.get("url"):
            return str(best_fmt["url"]), needs_transcode

    direct = str(info.get("url") or "")
    if direct:
        needs_transcode = ".m3u8" in direct.lower() or "/aac_" in direct.lower()
        return direct, needs_transcode
    return None


def _ytdlp_extract_soundcloud_stream(url: str) -> tuple[str, bool, SoundCloudEntry] | None:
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
    picked = _pick_stream_url(info)
    if not picked:
        return None
    stream_url, needs_transcode = picked
    title = (info.get("title") or "Pista de SoundCloud").strip()
    uploader = (info.get("uploader") or info.get("artist") or "").strip()
    dur_sec = info.get("duration") or 0
    duration_ms = int(float(dur_sec) * 1000) if dur_sec else 0
    webpage = str(info.get("webpage_url") or url)
    entry = SoundCloudEntry(
        title=title,
        uploader=uploader,
        duration_ms=duration_ms,
        webpage_url=webpage,
    )
    return stream_url, needs_transcode, entry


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
        self._bg_tasks: dict[int, asyncio.Task[None]] = {}
        self._consecutive_failures: dict[int, int] = {}
        self._suggest_cache: dict[str, tuple[float, list[tuple[str, str]]]] = {}
        self._stream_proxy = LocalStreamProxy()

    async def connect_node(self) -> None:
        await self._stream_proxy.start()
        node = wavelink.Node(uri=self.uri, password=self.password)
        await wavelink.Pool.connect(nodes=[node], client=self.bot, cache_capacity=100)
        log.info("Nodo Lavalink conectado en %s", self.uri)
        # Pre-calienta el client_id de SoundCloud en yt-dlp para que el autocompletado responda rápido.
        asyncio.create_task(self._warmup_soundcloud())

    async def close(self) -> None:
        for task in self._bg_tasks.values():
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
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

    def set_autoplay(self, guild_id: int, enabled: bool) -> None:
        self._autoplay_enabled[guild_id] = enabled

    def remember_track(self, guild_id: int, track: wavelink.Playable) -> None:
        hist = self._history.setdefault(guild_id, deque(maxlen=30))
        hist.append(_track_key(track))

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
            # AutoPlayMode.partial avanza la cola automáticamente sin pedir recomendaciones a YouTube.
            player.autoplay = wavelink.AutoPlayMode.partial
            self._autoplay_enabled.setdefault(interaction.guild.id, True)
        elif player.channel != target_channel:
            await player.move_to(target_channel)

        if interaction.channel_id:
            self._text_channels[interaction.guild.id] = interaction.channel_id
        return player

    async def _load_soundcloud_url_into_lavalink(
        self,
        sc_url: str,
        *,
        display_override: str | None = None,
    ) -> wavelink.Playable | None:
        extracted = await asyncio.to_thread(_ytdlp_extract_soundcloud_stream, sc_url)
        if extracted is None:
            return None
        stream_url, needs_transcode, entry = extracted
        target_url = self._stream_proxy.register(stream_url) if needs_transcode else stream_url
        loaded = await wavelink.Playable.search(target_url)
        if not loaded:
            return None
        track = loaded.tracks[0] if isinstance(loaded, wavelink.Playlist) else loaded[0]
        track.extras = {
            "display_title": display_override or entry.display_title,
            "source_title": entry.title,
            "source_author": entry.uploader,
            "webpage_url": entry.webpage_url,
        }
        return track

    async def search(
        self,
        query: str,
        *,
        expected_duration_ms: int | None = None,
        display_override: str | None = None,
    ) -> list[wavelink.Playable]:
        cleaned = query.strip()
        if not cleaned:
            return []

        # URL directa de SoundCloud -> resolver stream con yt-dlp y entregar HTTP a Lavalink.
        if _SOUNDCLOUD_URL_RE.match(cleaned):
            track = await self._load_soundcloud_url_into_lavalink(
                cleaned,
                display_override=display_override,
            )
            return [track] if track else []

        # Otras URLs directas (Bandcamp, HTTP, etc.) -> Lavalink directo.
        if _URL_RE.match(cleaned):
            loaded = await wavelink.Playable.search(cleaned)
            if not loaded:
                return []
            if isinstance(loaded, wavelink.Playlist):
                return list(loaded.tracks)
            return list(loaded)

        # Búsqueda por texto -> SoundCloud vía yt-dlp (evita problemas de formatos en Lavaplayer 2.2.7).
        entries = await asyncio.to_thread(_ytdlp_search_soundcloud_flat, cleaned, 8)
        if not entries:
            return []

        entries.sort(
            key=lambda e: _score_entry(
                e.title,
                e.uploader,
                e.duration_ms,
                cleaned,
                expected_duration_ms,
            ),
            reverse=True,
        )

        for candidate in entries[:8]:
            try:
                track = await self._load_soundcloud_url_into_lavalink(
                    candidate.webpage_url,
                    display_override=display_override,
                )
            except Exception as exc:
                log.debug("Fallo cargando candidato '%s': %s", candidate.webpage_url, exc)
                continue
            if track is not None:
                return [track]
        return []

    async def search_best_soundcloud(self, sp_track: SpotifyTrack) -> wavelink.Playable | None:
        candidates = await self.search(
            sp_track.search_query,
            expected_duration_ms=sp_track.duration_ms,
            display_override=sp_track.display_name,
        )
        if not candidates and sp_track.primary_artist:
            candidates = await self.search(
                sp_track.title,
                expected_duration_ms=sp_track.duration_ms,
                display_override=sp_track.display_name,
            )
        return candidates[0] if candidates else None

    async def search_suggestions(self, query: str, limit: int = 5) -> list[tuple[str, str]]:
        cleaned = query.strip()
        if not cleaned:
            return []
        key = cleaned.lower()
        now = asyncio.get_running_loop().time()
        cached = self._suggest_cache.get(key)
        if cached and now - cached[0] < 30.0:
            return cached[1][:limit]

        entries = await asyncio.to_thread(_ytdlp_search_soundcloud_flat, cleaned, limit)
        if not entries:
            return []
        entries.sort(
            key=lambda e: _score_entry(e.title, e.uploader, e.duration_ms, cleaned),
            reverse=True,
        )
        results: list[tuple[str, str]] = []
        for entry in entries[:limit]:
            dur = _format_duration_ms(entry.duration_ms)
            meta_parts = [p for p in (entry.uploader, dur) if p]
            label = f"{entry.title} ({' · '.join(meta_parts)})" if meta_parts else entry.title
            if len(label) > 100:
                label = label[:97] + "..."
            value = entry.webpage_url if len(entry.webpage_url) <= 100 else entry.title[:100]
            results.append((label, value))
        self._suggest_cache[key] = (now, results)
        if len(self._suggest_cache) > 64:
            self._suggest_cache.pop(next(iter(self._suggest_cache)))
        return results

    async def enqueue_and_play(
        self,
        player: wavelink.Player,
        track: wavelink.Playable,
        requested_by: str | None,
        *,
        display_title: str | None = None,
    ) -> bool:
        extras: dict[str, object] = dict(track.extras) if track.extras else {}
        if requested_by:
            extras["requested_by"] = requested_by
        if display_title:
            extras["display_title"] = display_title
        track.extras = extras

        await player.queue.put_wait(track)
        if player.guild:
            self._consecutive_failures[player.guild.id] = 0
        if not player.playing:
            next_track = await player.queue.get_wait()
            await player.play(next_track)
            return True
        return False

    async def enqueue_spotify_tracks(
        self,
        player: wavelink.Player,
        sp_tracks: list[SpotifyTrack],
        requested_by: str,
    ) -> tuple[wavelink.Playable | None, bool, int]:
        """Resuelve la primera pista al instante y encola el resto en segundo plano."""
        if not sp_tracks:
            return None, False, 0

        first_playable: wavelink.Playable | None = None
        started_index = 0
        started = False
        for idx, sp_track in enumerate(sp_tracks):
            playable = await self.search_best_soundcloud(sp_track)
            if playable is not None:
                first_playable = playable
                started_index = idx
                started = await self.enqueue_and_play(
                    player,
                    playable,
                    requested_by,
                    display_title=sp_track.display_name,
                )
                break
        else:
            return None, False, 0

        remaining = sp_tracks[started_index + 1 :]
        if remaining and player.guild:
            guild_id = player.guild.id
            prev_task = self._bg_tasks.get(guild_id)
            if prev_task and not prev_task.done():
                prev_task.cancel()

            async def _enqueue_rest() -> None:
                added = 0
                for item in remaining:
                    if not player.connected:
                        break
                    try:
                        resolved = await self.search_best_soundcloud(item)
                    except Exception as exc:
                        log.debug("No se pudo resolver '%s' en SoundCloud: %s", item.search_query, exc)
                        continue
                    if resolved is None:
                        continue
                    extras = dict(resolved.extras) if resolved.extras else {}
                    extras["requested_by"] = requested_by
                    extras["display_title"] = item.display_name
                    resolved.extras = extras
                    await player.queue.put_wait(resolved)
                    added += 1
                    await asyncio.sleep(0.2)
                log.info("Cola Spotify→SoundCloud completada en guild %s: +%d pistas", guild_id, added)

            self._bg_tasks[guild_id] = asyncio.create_task(_enqueue_rest())

        return first_playable, started, len(remaining)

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

        if reason.lower() in {"replaced", "stopped"}:
            self._consecutive_failures[guild_id] = 0
            return
        if reason.lower() == "load_failed":
            fails = self._consecutive_failures.get(guild_id, 0) + 1
            self._consecutive_failures[guild_id] = fails
            if fails >= 3:
                log.warning("Autoplay detenido temporalmente tras %d fallos seguidos en guild %s", fails, guild_id)
                return
        else:
            self._consecutive_failures[guild_id] = 0

        if not self.is_autoplay_enabled(guild_id):
            return
        if player.playing or not player.queue.is_empty:
            return

        next_track = await self._pick_autoplay_track(guild_id, ended_track)
        if next_track is None:
            return
        try:
            extras = dict(next_track.extras) if next_track.extras else {}
            extras["autoplay"] = True
            next_track.extras = extras
            await player.play(next_track)
        except Exception as exc:
            log.warning("Error iniciando autoplay SoundCloud: %s", exc)

    async def _pick_autoplay_track(
        self,
        guild_id: int,
        seed_track: wavelink.Playable,
    ) -> wavelink.Playable | None:
        seen = set(self._history.get(guild_id, ()))
        seen.add(_track_key(seed_track))

        seed_author = (
            getattr(seed_track.extras, "source_author", None) if seed_track.extras else None
        ) or seed_track.author
        seed_title = (
            getattr(seed_track.extras, "source_title", None) if seed_track.extras else None
        ) or seed_track.title

        queries: list[str] = []
        if seed_author and str(seed_author).lower() not in {"unknown", "unknown artist", "various artists"}:
            queries.append(str(seed_author))
        title_words = [w for w in _normalize_text(str(seed_title)).split() if len(w) > 3]
        if title_words:
            queries.append(" ".join(title_words[:3]))

        for q in queries:
            try:
                entries = await asyncio.to_thread(_ytdlp_search_soundcloud_flat, q, 10)
            except Exception:
                continue
            fresh = [
                e
                for e in entries
                if e.webpage_url.lower() not in seen
                and e.display_title.lower() not in seen
                and (not e.duration_ms or e.duration_ms >= 45_000)
            ]
            random.shuffle(fresh)
            for candidate in fresh[:3]:
                try:
                    loaded = await self._load_soundcloud_url_into_lavalink(candidate.webpage_url)
                except Exception:
                    continue
                if loaded is not None:
                    return loaded

        # Respaldo: si Spotify está autenticado, usar una canción aleatoria de "Me Gusta".
        if self.spotify and self.spotify.user_authenticated:
            try:
                liked = await self.spotify.get_liked_tracks(limit=30)
                random.shuffle(liked)
                for sp_track in liked[:5]:
                    cand = await self.search_best_soundcloud(sp_track)
                    if cand and _track_key(cand) not in seen:
                        return cand
            except Exception as exc:
                log.debug("Respaldo autoplay desde Spotify Me Gusta falló: %s", exc)

        return None

    async def skip(self, guild: discord.Guild) -> bool:
        player = self.get_player(guild)
        if player and player.playing:
            await player.skip(force=True)
            return True
        return False

    async def stop_and_disconnect(self, guild: discord.Guild) -> None:
        task = self._bg_tasks.pop(guild.id, None)
        if task and not task.done():
            task.cancel()
        self._autoplay_enabled[guild.id] = False
        player = self.get_player(guild)
        if player:
            player.queue.clear()
            await player.disconnect()
        elif guild.voice_client:
            await guild.voice_client.disconnect(force=True)
        else:
            # Si el bot se reinició mientras Lavalink seguía transmitiendo, fuerza salida de voz en Discord.
            await guild.change_voice_state(channel=None)
        self._text_channels.pop(guild.id, None)
        await self.bot.change_presence(activity=None)

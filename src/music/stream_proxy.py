from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from aiohttp import web

log = logging.getLogger("acria-discord.proxy")

_ENTRY_TTL_SEC = 3600.0
RefreshFn = Callable[[], Awaitable[str | None]]


@dataclass(slots=True)
class _ProxyEntry:
    source_url: str
    created_at: float
    refresh_fn: RefreshFn | None = None


class LocalStreamProxy:
    """Proxy HTTP local (127.0.0.1) que entrega FLAC sin pérdida a 48 kHz para Lavalink."""

    def __init__(self) -> None:
        self._entries: dict[str, _ProxyEntry] = {}
        self._active_procs: set[asyncio.subprocess.Process] = set()
        self._runner: web.AppRunner | None = None
        self._port: int = 0

    @property
    def port(self) -> int:
        return self._port

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = web.Application()
        app.router.add_get("/stream/{token}", self._handle_stream, allow_head=False)
        app.router.add_head("/stream/{token}", self._handle_head)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, host="127.0.0.1", port=0)
        await site.start()

        sockets = site._server.sockets if site._server else ()  # type: ignore[attr-defined]
        if not sockets:
            await runner.cleanup()
            raise RuntimeError("No se pudo abrir el puerto local del proxy de audio.")
        self._port = int(sockets[0].getsockname()[1])
        self._runner = runner
        log.info("Proxy local FFmpeg→FLAC 48kHz escuchando en http://127.0.0.1:%d", self._port)

    async def stop(self) -> None:
        for proc in list(self._active_procs):
            await self._terminate_proc(proc)
        self._active_procs.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._port = 0

    def register(self, source_url: str, *, refresh_fn: RefreshFn | None = None) -> str:
        if self._port == 0:
            raise RuntimeError("LocalStreamProxy no está iniciado.")
        self._prune_expired()
        token = secrets.token_urlsafe(12)
        self._entries[token] = _ProxyEntry(
            source_url=source_url,
            created_at=time.monotonic(),
            refresh_fn=refresh_fn,
        )
        return f"http://127.0.0.1:{self._port}/stream/{token}.flac"

    def _prune_expired(self) -> None:
        now = time.monotonic()
        expired = [k for k, entry in self._entries.items() if now - entry.created_at > _ENTRY_TTL_SEC]
        for k in expired:
            self._entries.pop(k, None)

    def _resolve(self, token: str) -> tuple[str, _ProxyEntry] | None:
        clean = token.removesuffix(".flac").removesuffix(".mp3")
        entry = self._entries.get(clean)
        if not entry:
            return None
        if time.monotonic() - entry.created_at > _ENTRY_TTL_SEC:
            self._entries.pop(clean, None)
            return None
        return clean, entry

    async def _handle_head(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info["token"]
        if not self._resolve(token):
            return web.Response(status=404, text="Stream no encontrado")
        return web.Response(status=200, headers={"Content-Type": "audio/flac"})

    async def _spawn_ffmpeg(self, source_url: str) -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_on_network_error",
            "1",
            "-reconnect_on_http_error",
            "5xx",
            "-reconnect_delay_max",
            "2",
            "-i",
            source_url,
            "-vn",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "flac",
            "-compression_level",
            "0",
            "-f",
            "flac",
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_procs.add(proc)
        return proc

    async def _open_stream_with_retry(
        self,
        token: str,
        clean_key: str,
        entry: _ProxyEntry,
    ) -> tuple[asyncio.subprocess.Process | None, bytes, str]:
        source_url = entry.source_url
        for attempt in range(2):
            proc = await self._spawn_ffmpeg(source_url)
            try:
                assert proc.stdout is not None
                first_chunk = await asyncio.wait_for(proc.stdout.read(16384), timeout=10.0)
            except asyncio.TimeoutError:
                self._active_procs.discard(proc)
                await self._terminate_proc(proc)
                return None, b"", "timeout"
            except Exception:
                self._active_procs.discard(proc)
                await self._terminate_proc(proc)
                raise

            if first_chunk:
                return proc, first_chunk, ""

            err_text = ""
            if proc.stderr:
                err_bytes = await proc.stderr.read(512)
                err_text = err_bytes.decode("utf-8", errors="ignore").strip()
            self._active_procs.discard(proc)
            await self._terminate_proc(proc)

            is_expired = any(code in err_text for code in ("403", "Forbidden", "410", "401"))
            if attempt == 0 and is_expired and entry.refresh_fn is not None:
                log.info("URL caducada para stream %s; refrescando URL fresca...", token)
                try:
                    fresh_url = await entry.refresh_fn()
                except Exception as exc:
                    log.warning("Error refrescando stream %s: %s", token, exc)
                    fresh_url = None
                if fresh_url:
                    entry.source_url = fresh_url
                    entry.created_at = time.monotonic()
                    self._entries[clean_key] = entry
                    source_url = fresh_url
                    continue

            return None, b"", err_text
        return None, b"", "unknown"

    async def _handle_stream(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info["token"]
        resolved = self._resolve(token)
        if not resolved:
            return web.Response(status=404, text="Stream expirado o no encontrado")
        clean_key, entry = resolved

        proc: asyncio.subprocess.Process | None = None
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/flac",
                "Cache-Control": "no-store",
            },
        )
        prepared = False
        try:
            proc, first_chunk, err_text = await self._open_stream_with_retry(token, clean_key, entry)
            if proc is None:
                if err_text == "timeout":
                    log.warning("Timeout esperando primer bloque de FFmpeg para stream %s", token)
                    return web.Response(status=504, text="Timeout decodificando stream")
                log.warning("FFmpeg no produjo audio para stream %s: %s", token, err_text)
                return web.Response(status=502, text="No se pudo decodificar el stream")

            await response.prepare(request)
            prepared = True
            await response.write(first_chunk)

            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(16384)
                if not chunk:
                    break
                await response.write(chunk)
        except (ConnectionError, asyncio.CancelledError):
            # Normal cuando Lavalink termina el probe o el usuario hace /skip o /stop.
            pass
        finally:
            if proc is not None:
                self._active_procs.discard(proc)
                await self._terminate_proc(proc)
            if prepared:
                try:
                    await response.write_eof()
                except Exception:
                    pass
        return response

    @staticmethod
    async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        except Exception:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass

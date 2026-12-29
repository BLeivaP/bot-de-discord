from __future__ import annotations

import logging
import secrets
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from aiohttp import web

from src.ai.group_memory import BufferedMsg

if TYPE_CHECKING:
    from src.bot import AcriaBot

log = logging.getLogger("acria-discord.control")


def load_or_create_control_token(explicit_token: str, token_file: Path) -> str:
    if explicit_token.strip():
        return explicit_token.strip()
    if token_file.exists():
        existing = token_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    token_file.write_text(token + "\n", encoding="utf-8")
    token_file.chmod(0o600)
    return token


class LocalControlServer:
    """API HTTP privada en 127.0.0.1 para controlar Acria desde otra terminal (`acria-ctl`)."""

    def __init__(self, bot: AcriaBot, *, host: str, port: int, token: str) -> None:
        self.bot = bot
        self.host = host
        self.port = port
        self.token = token
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = web.Application(middlewares=[self._auth_middleware])
        app.router.add_get("/v1/status", self._handle_status)
        app.router.add_get("/v1/channels", self._handle_channels)
        app.router.add_get("/v1/channels/{channel_id}/messages", self._handle_channel_messages)
        app.router.add_get("/v1/directives", self._handle_get_directives)
        app.router.add_post("/v1/directives", self._handle_set_directive)
        app.router.add_delete("/v1/directives/{scope}", self._handle_delete_directive)
        app.router.add_post("/v1/say", self._handle_say)
        app.router.add_post("/v1/act", self._handle_act)
        app.router.add_post("/v1/imagine", self._handle_imagine)
        app.router.add_get("/v1/memory/{channel_id}", self._handle_get_memory)
        app.router.add_post("/v1/memory/{channel_id}/learn", self._handle_learn_memory)
        app.router.add_post("/v1/memory/{channel_id}/forget", self._handle_forget_memory)
        app.router.add_post("/v1/config", self._handle_config)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, host=self.host, port=self.port)
        await site.start()
        self._runner = runner
        log.info("Panel privado local escuchando en http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    @web.middleware
    async def _auth_middleware(
        self,
        request: web.Request,
        handler: web.Handler,
    ) -> web.StreamResponse:
        auth = request.headers.get("Authorization", "")
        expected = f"Bearer {self.token}"
        if not secrets.compare_digest(auth, expected):
            return web.json_response({"error": "unauthorized"}, status=401)
        return await handler(request)

    def _resolve_text_channel(
        self,
        channel_ref: str | int,
        guild_ref: str | int | None = None,
    ) -> tuple[discord.TextChannel | discord.Thread | discord.VoiceChannel | None, str | None, int]:
        """Resuelve un canal aceptando ID, `servidor/canal`, o nombre si no es ambiguo."""
        raw = str(channel_ref).strip()
        if not raw:
            return None, "Falta especificar el canal.", 400

        if raw.isdigit():
            ch = self.bot.get_channel(int(raw))
            if isinstance(ch, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                return ch, None, 200
            return None, f"Canal ID {raw} no encontrado.", 404

        guild_filter = str(guild_ref).strip() if guild_ref is not None else ""
        if "/" in raw and not guild_filter:
            g_part, c_part = raw.split("/", 1)
            guild_filter = g_part.strip()
            raw = c_part.strip()

        guilds = list(self.bot.guilds)
        if guild_filter:
            gf_low = guild_filter.lower()
            if guild_filter.isdigit():
                guilds = [g for g in guilds if g.id == int(guild_filter)]
            else:
                exact_g = [g for g in guilds if g.name.lower() == gf_low]
                guilds = exact_g or [g for g in guilds if gf_low in g.name.lower()]
            if not guilds:
                return None, f"Servidor no encontrado: '{guild_filter}'.", 404

        needle = raw.lstrip("#").lower()
        exact_matches: list[discord.TextChannel] = []
        partial_matches: list[discord.TextChannel] = []
        for guild in guilds:
            for ch in guild.text_channels:
                ch_low = ch.name.lower()
                if ch_low == needle:
                    exact_matches.append(ch)
                elif needle in ch_low:
                    partial_matches.append(ch)

        matches = exact_matches or partial_matches
        if not matches:
            return None, f"Canal no encontrado: '{raw}'.", 404
        if len(matches) > 1:
            options = ", ".join(f"'{c.guild.name}/#{c.name}' (id={c.id})" for c in matches[:8])
            return (
                None,
                f"Canal ambiguo ('{raw}' existe en varios servidores). Especifica 'servidor/canal' o ID: {options}",
                409,
            )
        return matches[0], None, 200

    async def _handle_status(self, _: web.Request) -> web.Response:
        return web.json_response(
            {
                "bot_user": str(self.bot.user) if self.bot.user else None,
                "latency_ms": round(self.bot.latency * 1000) if self.bot.latency == self.bot.latency else None,
                "guilds": len(self.bot.guilds),
                "guild_names": [g.name for g in self.bot.guilds],
                "agy_model": self.bot.acria_bridge.model_for_effort(),
                "agy_default_effort": self.bot.acria_bridge.default_effort,
                "gemini_images_configured": self.bot.acria_bridge.gemini_images.configured,
                "public_search_enabled": self.bot.public_search_enabled,
                "public_imagine_enabled": self.bot.public_imagine_enabled,
                "directives": self.bot.directives.get_all(),
            }
        )

    async def _handle_channels(self, _: web.Request) -> web.Response:
        channels: list[dict[str, object]] = []
        for guild in self.bot.guilds:
            me = guild.me
            for ch in guild.text_channels:
                if me and not ch.permissions_for(me).send_messages:
                    continue
                channels.append(
                    {
                        "id": ch.id,
                        "name": ch.name,
                        "guild": guild.name,
                        "guild_id": guild.id,
                        "has_directive": bool(self.bot.directives.get_channel(ch.id)),
                    }
                )
        return web.json_response({"channels": channels})

    async def _handle_channel_messages(self, request: web.Request) -> web.Response:
        ch, err, status = self._resolve_text_channel(
            request.match_info["channel_id"],
            request.query.get("guild"),
        )
        if ch is None:
            return web.json_response({"error": err}, status=status)
        try:
            limit = min(30, max(1, int(request.query.get("limit", "12"))))
        except ValueError:
            limit = 12
        items: list[dict[str, object]] = []
        try:
            async for msg in ch.history(limit=limit):
                content = msg.clean_content.strip()
                if not content and msg.attachments:
                    content = f"[{len(msg.attachments)} adjunto(s)]"
                items.append(
                    {
                        "id": msg.id,
                        "author": msg.author.display_name,
                        "is_bot": msg.author.bot,
                        "content": content[:500],
                    }
                )
            items.reverse()
        except discord.HTTPException as exc:
            return web.json_response({"error": f"No pude leer historial: {exc}"}, status=500)
        guild_name = ch.guild.name if getattr(ch, "guild", None) else ""
        return web.json_response(
            {"channel": {"id": ch.id, "name": ch.name, "guild": guild_name}, "messages": items}
        )

    async def _handle_get_directives(self, _: web.Request) -> web.Response:
        return web.json_response(self.bot.directives.get_all())

    async def _handle_set_directive(self, request: web.Request) -> web.Response:
        data = await request.json()
        scope_raw = str(data.get("scope", "global")).strip()
        guild_ref = data.get("guild")
        text = str(data.get("text", "")).strip()
        append = bool(data.get("append", False))
        if not text:
            return web.json_response({"error": "Falta 'text'."}, status=400)

        if scope_raw.lower() == "global":
            scope = "global"
            label = "global"
        else:
            ch, err, status = self._resolve_text_channel(scope_raw, guild_ref)
            if ch is None:
                return web.json_response({"error": err}, status=status)
            scope = str(ch.id)
            guild_name = ch.guild.name if getattr(ch, "guild", None) else ""
            label = f"{guild_name} / #{ch.name} ({ch.id})"

        self.bot.directives.set_directive(scope, text, append=append)
        return web.json_response(
            {"ok": True, "scope": scope, "label": label, "directives": self.bot.directives.get_all()}
        )

    async def _handle_delete_directive(self, request: web.Request) -> web.Response:
        scope_raw = request.match_info["scope"].strip()
        guild_ref = request.query.get("guild")
        if scope_raw.lower() in {"global", "all"}:
            scope = scope_raw.lower()
        else:
            ch, err, status = self._resolve_text_channel(scope_raw, guild_ref)
            if ch is None:
                if scope_raw.isdigit():
                    scope = scope_raw
                else:
                    return web.json_response({"error": err}, status=status)
            else:
                scope = str(ch.id)
        removed = self.bot.directives.clear_directive(scope)
        return web.json_response({"ok": True, "removed": removed, "directives": self.bot.directives.get_all()})

    async def _handle_say(self, request: web.Request) -> web.Response:
        data = await request.json()
        ch, err, status = self._resolve_text_channel(data.get("channel_id", ""), data.get("guild"))
        text = str(data.get("text", "")).strip()
        if ch is None:
            return web.json_response({"error": err}, status=status)
        if not text:
            return web.json_response({"error": "Mensaje vacío."}, status=400)
        try:
            sent = await ch.send(text[:1950])
        except discord.HTTPException as exc:
            return web.json_response({"error": str(exc)}, status=500)
        guild_name = ch.guild.name if getattr(ch, "guild", None) else ""
        return web.json_response({"ok": True, "guild": guild_name, "channel": ch.name, "message_id": sent.id})

    async def _handle_act(self, request: web.Request) -> web.Response:
        data = await request.json()
        ch, err, status = self._resolve_text_channel(data.get("channel_id", ""), data.get("guild"))
        instruction = str(data.get("instruction", "")).strip()
        engine = str(data.get("engine", "hydrogen")).strip().lower()
        effort = str(data.get("effort", self.bot.acria_bridge.default_effort)).strip().lower()
        send_to_discord = bool(data.get("send", True))

        if ch is None:
            return web.json_response({"error": err}, status=status)
        if not instruction:
            return web.json_response({"error": "Falta 'instruction'."}, status=400)

        recent_lines: list[str] = []
        try:
            async for msg in ch.history(limit=10):
                content = msg.clean_content.strip()
                if content:
                    recent_lines.append(f"{msg.author.display_name}: {content[:350]}")
            recent_lines.reverse()
        except discord.HTTPException:
            recent_ctx = self.bot.directives.format_recent_context(ch.id, limit=10)
            if recent_ctx:
                recent_lines = recent_ctx.splitlines()

        channel_context = "\n".join(recent_lines)
        secret_note = self.bot.directives.build_system_note(ch.id)
        guild_id = ch.guild.id if getattr(ch, "guild", None) else None
        group_mem = self.bot.group_memory.build_prompt_block(guild_id)

        act_prompt = (
            f"Instrucción privada del administrador para actuar en el canal #{ch.name} ({ch.guild.name if getattr(ch, 'guild', None) else ''}).\n"
            "Tienes acceso de lectura a los archivos locales del administrador (por ejemplo `~/Downloads/...`), "
            "búsqueda web (`search_web`) y generación/edición de imágenes.\n"
            "Si la instrucción pide generar o editar una imagen (con o sin imagen de referencia local), usa el mecanismo "
            "de generación de imágenes indicado en tus instrucciones y escribe solo un breve pie de foto natural para el canal (o déjalo muy corto).\n"
            "Si pide solo un mensaje de texto, redacta ÚNICAMENTE el mensaje natural que se enviará al canal "
            "(sin explicar que recibiste una orden secreta).\n\n"
            f"Instrucción privada:\n{instruction}"
        )

        image_path = None
        try:
            if engine == "local":
                async with self.bot._local_lock:
                    reply = await self.bot.local_llm.chat(
                        channel_id=ch.id,
                        author_name="Sistema",
                        prompt=act_prompt,
                        secret_directive=secret_note,
                        group_memory=group_mem,
                        recent_context=channel_context,
                        record_history=False,
                    )
                model_used = f"ollama/{self.bot.local_llm.model}"
            else:
                res = await self.bot.acria_bridge.owner_private_agent(
                    act_prompt,
                    effort=effort,
                    channel_context=channel_context,
                )
                reply = res.text
                image_path = res.image_path
                model_used = res.model
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)

        sent_id: int | None = None
        if send_to_discord and (reply.strip() or (image_path and image_path.is_file())):
            try:
                if image_path and image_path.is_file():
                    file = discord.File(str(image_path), filename=f"acria_{image_path.name}")
                    sent = await ch.send(content=reply.strip()[:1950] or None, file=file)
                else:
                    sent = await ch.send(reply.strip()[:1950])
                sent_id = sent.id
            except discord.HTTPException as exc:
                return web.json_response({"error": f"Generado pero falló el envío: {exc}", "reply": reply}, status=500)

        guild_name = ch.guild.name if getattr(ch, "guild", None) else ""
        return web.json_response(
            {
                "ok": True,
                "guild": guild_name,
                "channel": ch.name,
                "model": model_used,
                "sent": send_to_discord,
                "message_id": sent_id,
                "image_path": str(image_path) if image_path else None,
                "reply": reply,
            }
        )

    async def _handle_imagine(self, request: web.Request) -> web.Response:
        data = await request.json()
        ch, err, status = self._resolve_text_channel(data.get("channel_id", ""), data.get("guild"))
        prompt = str(data.get("prompt", "")).strip()
        estilo = str(data.get("estilo", "")).strip()
        caption = str(data.get("caption", "")).strip()
        if ch is None:
            return web.json_response({"error": err}, status=status)
        if not prompt:
            return web.json_response({"error": "Falta 'prompt'."}, status=400)
        try:
            res = await self.bot.acria_bridge.generate_image(prompt, estilo=estilo)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)
        if not res.image_path or not res.image_path.is_file():
            return web.json_response({"error": res.caption or "No se generó archivo de imagen."}, status=500)

        filename = f"acria_{res.image_path.name}"
        file = discord.File(str(res.image_path), filename=filename)
        try:
            sent = await ch.send(content=caption[:1900] if caption else None, file=file)
        except discord.HTTPException as exc:
            return web.json_response({"error": f"Imagen generada pero falló el envío: {exc}"}, status=500)
        guild_name = ch.guild.name if getattr(ch, "guild", None) else ""
        return web.json_response(
            {
                "ok": True,
                "guild": guild_name,
                "channel": ch.name,
                "message_id": sent.id,
                "image_path": str(res.image_path),
                "duration_sec": res.duration_sec,
            }
        )

    async def _handle_get_memory(self, request: web.Request) -> web.Response:
        ch, err, status = self._resolve_text_channel(
            request.match_info["channel_id"],
            request.query.get("guild"),
        )
        if ch is None or not getattr(ch, "guild", None):
            return web.json_response({"error": err or "Servidor no encontrado."}, status=status)
        guild = ch.guild
        return web.json_response(
            {
                "guild": guild.name,
                "guild_id": guild.id,
                "report": self.bot.group_memory.format_human_report(guild.id),
                "memory": self.bot.group_memory.get_memory(guild.id, guild.name).to_dict(),
            }
        )

    async def _handle_learn_memory(self, request: web.Request) -> web.Response:
        ch, err, status = self._resolve_text_channel(
            request.match_info["channel_id"],
            request.query.get("guild"),
        )
        if ch is None or not getattr(ch, "guild", None):
            return web.json_response({"error": err or "Canal no encontrado."}, status=status)
        guild = ch.guild
        collected: list[BufferedMsg] = []
        try:
            async for msg in ch.history(limit=50):
                if msg.author.bot or not msg.clean_content.strip():
                    continue
                collected.append(
                    BufferedMsg(
                        author_id=msg.author.id,
                        author_name=msg.author.display_name,
                        content=msg.clean_content,
                        channel_name=getattr(ch, "name", str(ch.id)),
                    )
                )
            collected.reverse()
        except discord.HTTPException as exc:
            return web.json_response({"error": f"No pude leer historial: {exc}"}, status=500)
        try:
            added = await self.bot.group_memory.learn_from_messages(
                guild_id=guild.id,
                guild_name=guild.name,
                messages=collected,
                llm_lock=self.bot._local_lock,
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)
        return web.json_response(
            {
                "ok": True,
                "guild": guild.name,
                "channel": ch.name,
                "scanned": len(collected),
                "added": added,
                "report": self.bot.group_memory.format_human_report(guild.id),
            }
        )

    async def _handle_forget_memory(self, request: web.Request) -> web.Response:
        ch, err, status = self._resolve_text_channel(
            request.match_info["channel_id"],
            request.query.get("guild"),
        )
        if ch is None or not getattr(ch, "guild", None):
            return web.json_response({"error": err or "Canal no encontrado."}, status=status)
        data = await request.json() if request.can_read_body else {}
        query = str(data.get("query") or "todo").strip()
        msg = self.bot.group_memory.forget(ch.guild.id, query)
        return web.json_response({"ok": True, "guild": ch.guild.name, "message": msg})

    async def _handle_config(self, request: web.Request) -> web.Response:
        data = await request.json()
        if "effort" in data and data["effort"]:
            try:
                self.bot.acria_bridge.set_default_effort(str(data["effort"]))
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
        if "public_search_enabled" in data:
            self.bot.public_search_enabled = bool(data["public_search_enabled"])
        if "public_imagine_enabled" in data:
            self.bot.public_imagine_enabled = bool(data["public_imagine_enabled"])
        return web.json_response(
            {
                "ok": True,
                "agy_default_effort": self.bot.acria_bridge.default_effort,
                "agy_model": self.bot.acria_bridge.model_for_effort(),
                "public_search_enabled": self.bot.public_search_enabled,
                "public_imagine_enabled": self.bot.public_imagine_enabled,
            }
        )

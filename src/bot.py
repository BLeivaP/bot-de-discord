from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from datetime import timedelta
from pathlib import Path
from typing import Literal

import discord
import wavelink
from discord import app_commands
from discord.ext import commands

from src.ai.bridge_client import (
    IMAGE_EXTS,
    INCOMING_MEDIA_DIR,
    AcriaBridgeClient,
    _expand_message_sequence,
)
from src.config import Settings
from src.control.server import LocalControlServer, load_or_create_control_token
from src.ai.directives import DirectiveStore
from src.ai.group_memory import BufferedMsg, GroupMemoryManager
from src.ai.ollama_client import LocalLLMClient
from src.music.manager import MusicManager, _format_duration_ms
from src.music.spotify_client import SpotifyClient, SpotifyTrack

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("acria-discord")

DISCORD_MAX_LEN = 1950
ALONE_DISCONNECT_SEC = 60.0
ACRIA_COLOR_PLAYING = 0x8B5CF6  # Violeta Acria
ACRIA_COLOR_WARN = 0xF59E0B     # Ámbar (pausa / versión alternativa)
ACRIA_COLOR_STOPPED = 0xE11D48  # Carmesí Acria

_PERU_ARK_RE = re.compile(r"\bperu\s*ark\b", re.IGNORECASE)
_HIGH_EFFORT_RE = re.compile(
    r"\b(?:modo\s+high|hydrogen\s+high|a\s+fondo|en\s+profundidad)\b",
    re.IGNORECASE,
)


def _chunk_text(text: str, limit: int = DISCORD_MAX_LEN) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at == -1:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at == -1:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return chunks


def _extra_str(track: wavelink.Playable, key: str, default: str = "") -> str:
    if not track.extras:
        return default
    val = getattr(track.extras, key, None)
    return str(val) if val else default


def _extra_int(track: wavelink.Playable, key: str, default: int = 0) -> int:
    if not track.extras:
        return default
    val = getattr(track.extras, key, None)
    try:
        return int(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def build_now_playing_embed(
    bot: AcriaBot,
    guild_id: int,
    track: wavelink.Playable,
    *,
    paused: bool = False,
) -> discord.Embed:
    display_title = _extra_str(track, "display_title") or track.title
    requested_by = _extra_str(track, "requested_by")
    source_title = _extra_str(track, "source_title")
    source_author = _extra_str(track, "source_author")
    external_url = _extra_str(track, "external_url") or _extra_str(track, "webpage_url")
    artwork_url = _extra_str(track, "artwork_url")
    duration_ms = _extra_int(track, "duration_ms") or int(getattr(track, "length", 0) or 0)
    fmt_desc = _extra_str(track, "format_desc")
    match_warning = _extra_str(track, "match_warning")
    alt_index = _extra_int(track, "alt_index")
    alt_total = _extra_int(track, "alt_total")

    queue_len = bot.music.get_queue_length(guild_id)
    autoplay_on = bot.music.is_autoplay_enabled(guild_id)

    if paused:
        status_label = "⏸ En pausa"
        color = ACRIA_COLOR_WARN
    elif match_warning:
        status_label = "▶ Reproduciendo (versión distinta)"
        color = ACRIA_COLOR_WARN
    elif requested_by:
        status_label = "▶ Reproduciendo ahora"
        color = ACRIA_COLOR_PLAYING
    else:
        status_label = "📻 Autoplay"
        color = ACRIA_COLOR_PLAYING

    embed = discord.Embed(
        title=display_title[:256],
        url=external_url if external_url.startswith("http") else None,
        color=color,
    )
    embed.set_author(
        name=status_label,
        icon_url=bot.user.display_avatar.url if bot.user else None,
    )
    if artwork_url.startswith("http"):
        embed.set_thumbnail(url=artwork_url)

    dur_str = _format_duration_ms(duration_ms) or "—"
    embed.add_field(name="Duración", value=f"`{dur_str}`", inline=True)
    embed.add_field(name="En cola", value=f"`{queue_len}`", inline=True)
    embed.add_field(name="Autoplay", value="`ON`" if autoplay_on else "`OFF`", inline=True)

    source_parts = [p for p in (source_title, source_author) if p]
    if source_parts:
        source_text = " — ".join(source_parts)
        if alt_total > 1 and alt_index > 0:
            source_text = f"{source_text} *(opción {alt_index}/{alt_total})*"
        embed.add_field(name="Fuente SoundCloud", value=source_text[:1024], inline=False)

    if match_warning:
        embed.add_field(
            name="⚠️ Posible versión distinta",
            value=(
                f"SoundCloud devolvió una pista diferente a lo buscado ({match_warning}). "
                "Pulsa **Otra versión** para probar otro resultado."
            ),
            inline=False,
        )

    footer_parts = [f"Pedido por {requested_by}" if requested_by else "Autoplay"]
    if fmt_desc:
        footer_parts.append(fmt_desc)
    embed.set_footer(text=" · ".join(footer_parts))
    return embed


class PlayerControlView(discord.ui.View):
    def __init__(self, bot: AcriaBot, guild_id: int) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        guild = self.bot.get_guild(self.guild_id)
        player = self.bot.music.get_player(guild) if guild else None
        is_paused = bool(player and player.paused)
        autoplay_on = self.bot.music.is_autoplay_enabled(self.guild_id)
        has_alt = self.bot.music.has_alternatives(self.guild_id)

        self.pause_btn.label = "Reanudar" if is_paused else "Pausa"
        self.pause_btn.emoji = "▶" if is_paused else "⏸"
        self.pause_btn.style = discord.ButtonStyle.success if is_paused else discord.ButtonStyle.primary

        self.alt_btn.disabled = not has_alt

        self.autoplay_btn.label = "Autoplay: ON" if autoplay_on else "Autoplay: OFF"
        self.autoplay_btn.style = discord.ButtonStyle.success if autoplay_on else discord.ButtonStyle.secondary

    async def _check_voice(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Solo disponible en servidores.", ephemeral=True)
            return False
        player = self.bot.music.get_player(interaction.guild)
        if not player or not player.connected:
            await interaction.response.send_message("No hay ninguna sesión de música activa.", ephemeral=True)
            return False
        if not interaction.user.voice or interaction.user.voice.channel != player.channel:
            await interaction.response.send_message(
                "Entra al mismo canal de voz que yo para usar los controles.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Pausa", emoji="⏸", style=discord.ButtonStyle.primary, row=0)
    async def pause_btn(self, interaction: discord.Interaction, _: discord.ui.Button[PlayerControlView]) -> None:
        if not await self._check_voice(interaction) or not interaction.guild:
            return
        paused = await self.bot.music.toggle_pause(interaction.guild)
        if paused is None:
            await interaction.response.send_message("No hay ninguna canción activa.", ephemeral=True)
            return
        self._sync_buttons()
        player = self.bot.music.get_player(interaction.guild)
        if player and player.current:
            embed = build_now_playing_embed(self.bot, self.guild_id, player.current, paused=paused)
            await interaction.response.edit_message(embed=embed, view=self)
        else:
            await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Skip", emoji="⏭", style=discord.ButtonStyle.secondary, row=0)
    async def skip_btn(self, interaction: discord.Interaction, _: discord.ui.Button[PlayerControlView]) -> None:
        if not await self._check_voice(interaction) or not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True)
        skipped = await self.bot.music.skip(interaction.guild)
        if skipped:
            await interaction.followup.send("⏭ Saltando a la siguiente canción...", ephemeral=True)
        else:
            await interaction.followup.send("No hay nada reproduciéndose ahora.", ephemeral=True)

    @discord.ui.button(label="Stop", emoji="⏹", style=discord.ButtonStyle.danger, row=0)
    async def stop_btn(self, interaction: discord.Interaction, _: discord.ui.Button[PlayerControlView]) -> None:
        if not await self._check_voice(interaction) or not interaction.guild:
            return
        await self.bot.music.stop_and_disconnect(interaction.guild)
        stopped_embed = discord.Embed(
            title="⏹ Reproducción detenida",
            description=f"Cola limpiada por {interaction.user.mention}.",
            color=ACRIA_COLOR_STOPPED,
        )
        await interaction.response.edit_message(embed=stopped_embed, view=None)
        self.bot.clear_panel_ref(self.guild_id)

    @discord.ui.button(label="Otra versión", emoji="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def alt_btn(self, interaction: discord.Interaction, _: discord.ui.Button[PlayerControlView]) -> None:
        if not await self._check_voice(interaction) or not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg = await self.bot.music.try_alternative_version(interaction.guild)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="Cola", emoji="📜", style=discord.ButtonStyle.secondary, row=1)
    async def queue_btn(self, interaction: discord.Interaction, _: discord.ui.Button[PlayerControlView]) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Solo disponible en servidores.", ephemeral=True)
            return
        player = self.bot.music.get_player(interaction.guild)
        upcoming = self.bot.music.get_queue_titles(interaction.guild.id, limit=10)
        total_pending = self.bot.music.get_queue_length(interaction.guild.id)
        if not player or (not player.current and not upcoming):
            await interaction.response.send_message("No hay música en cola.", ephemeral=True)
            return
        lines: list[str] = []
        if player.current:
            cur_title = _extra_str(player.current, "display_title") or player.current.title
            lines.append(f"**Ahora:** {cur_title}")
        if upcoming:
            lines.append(f"**Siguiente ({total_pending} en cola):**")
            for idx, item_title in enumerate(upcoming, start=1):
                lines.append(f"{idx}. {item_title}")
        else:
            lines.append("*No hay más canciones en cola.*")
        mode = "activado" if self.bot.music.is_autoplay_enabled(interaction.guild.id) else "desactivado"
        lines.append(f"**Autoplay:** {mode}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @discord.ui.button(label="Autoplay: ON", emoji="📻", style=discord.ButtonStyle.success, row=1)
    async def autoplay_btn(self, interaction: discord.Interaction, _: discord.ui.Button[PlayerControlView]) -> None:
        if not await self._check_voice(interaction) or not interaction.guild:
            return
        new_state = not self.bot.music.is_autoplay_enabled(self.guild_id)
        self.bot.music.set_autoplay(self.guild_id, new_state)
        self._sync_buttons()
        player = self.bot.music.get_player(interaction.guild)
        if player and player.current:
            embed = build_now_playing_embed(self.bot, self.guild_id, player.current, paused=player.paused)
            await interaction.response.edit_message(embed=embed, view=self)
        else:
            await interaction.response.edit_message(view=self)


class AcriaBot(commands.Bot):
    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

        self.settings = settings
        self.local_llm = LocalLLMClient(
            base_url=settings.ollama_url,
            model=settings.ollama_model,
            timeout=settings.ollama_timeout,
            keep_alive=settings.ollama_keep_alive,
            num_ctx=settings.ollama_num_ctx,
            max_history_messages=settings.max_history_messages,
        )
        self.acria_bridge = AcriaBridgeClient(
            bridge_url=settings.acria_bridge_url,
            bridge_token=settings.acria_bridge_token,
            agy_enabled=settings.agy_enabled,
            agy_bin=settings.agy_bin,
            default_effort=settings.agy_default_effort,
            timeout=settings.agy_timeout,
            workdir=Path("generated"),
            gemini_api_key=settings.gemini_api_key,
            gemini_image_model=settings.gemini_image_model,
        )
        self.directives = DirectiveStore(Path(".directives.json"))
        self.group_memory = GroupMemoryManager(
            Path("memory"),
            ollama_url=settings.ollama_url,
            ollama_model=settings.ollama_model,
            ollama_keep_alive=settings.ollama_keep_alive,
        )
        self.public_search_enabled: bool = settings.public_search_enabled
        self.public_imagine_enabled: bool = settings.public_imagine_enabled
        self._public_cooldowns: dict[tuple[int, str], float] = {}
        control_token = load_or_create_control_token(settings.control_token, Path(".control_token"))
        self.control_server = LocalControlServer(
            self,
            host=settings.control_host,
            port=settings.control_port,
            token=control_token,
        )
        self.spotify = SpotifyClient(
            client_id=settings.spotify_client_id,
            client_secret=settings.spotify_client_secret,
            token_path=settings.spotify_token_path,
        )
        self.music = MusicManager(
            self,
            uri=settings.lavalink_uri,
            password=settings.lavalink_password,
            spotify=self.spotify,
        )
        self._local_lock = asyncio.Semaphore(1)
        self._panel_messages: dict[int, discord.Message] = {}
        self._alone_tasks: dict[int, asyncio.Task[None]] = {}
        self._known_members: dict[int, dict[int, tuple[str, str]]] = {}

    def clear_panel_ref(self, guild_id: int) -> None:
        self._panel_messages.pop(guild_id, None)

    def _cancel_alone_timer(self, guild_id: int) -> None:
        task = self._alone_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()

    def _get_music_channel(
        self,
        guild: discord.Guild,
        player: wavelink.Player | None = None,
    ) -> discord.abc.Messageable | None:
        """Devuelve el chat del canal de voz activo para no hacer spam en #general."""
        active_player = player or self.music.get_player(guild)
        if active_player and isinstance(active_player.channel, discord.VoiceChannel):
            me = guild.me
            if me is None or active_player.channel.permissions_for(me).send_messages:
                return active_player.channel
        fallback_id = self.music.get_text_channel_id(guild.id)
        if fallback_id:
            ch = self.get_channel(fallback_id)
            if isinstance(ch, (discord.VoiceChannel, discord.TextChannel, discord.Thread)):
                return ch
        return None

    def _is_in_voice_chat(self, interaction: discord.Interaction) -> bool:
        """True si el comando se ejecutó dentro del chat propio de un canal de voz."""
        return isinstance(interaction.channel, discord.VoiceChannel)

    def _schedule_alone_disconnect(self, guild: discord.Guild) -> None:
        guild_id = guild.id
        existing = self._alone_tasks.get(guild_id)
        if existing and not existing.done():
            return

        async def _wait_and_leave() -> None:
            try:
                await asyncio.sleep(ALONE_DISCONNECT_SEC)
            except asyncio.CancelledError:
                return
            self._alone_tasks.pop(guild_id, None)
            player = self.music.get_player(guild)
            if not player or not player.connected or not player.channel:
                return
            humans = [m for m in player.channel.members if not m.bot]
            if humans:
                return
            music_ch = self._get_music_channel(guild, player)
            await self.music.stop_and_disconnect(guild)
            await self._retire_previous_panel(guild_id)
            if music_ch is not None:
                try:
                    await music_ch.send(
                        "👋 Me desconecté del canal de voz porque quedé sola (ahorrando recursos)."
                    )
                except discord.HTTPException:
                    pass

        self._alone_tasks[guild_id] = asyncio.create_task(_wait_and_leave())

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        guild_id = guild.id

        # Si el bot fue desconectado manualmente desde Discord, limpiamos estado y panel.
        if self.user and member.id == self.user.id:
            if before.channel is not None and after.channel is None:
                self._cancel_alone_timer(guild_id)
                await self.music.cleanup_guild_state(guild_id)
                await self._retire_previous_panel(guild_id)
                await self.change_presence(activity=None)
            return

        player = self.music.get_player(guild)
        if not player or not player.connected or not player.channel:
            self._cancel_alone_timer(guild_id)
            return

        humans = [m for m in player.channel.members if not m.bot]
        if not humans:
            self._schedule_alone_disconnect(guild)
        else:
            self._cancel_alone_timer(guild_id)

    async def _retire_previous_panel(self, guild_id: int, *, delete: bool = False) -> None:
        old_msg = self._panel_messages.pop(guild_id, None)
        if old_msg is None:
            return
        if delete:
            try:
                await old_msg.delete()
                return
            except discord.HTTPException:
                pass
        try:
            await old_msg.edit(view=None)
        except discord.HTTPException:
            pass

    def is_owner(self, user_id: int) -> bool:
        return bool(self.settings.owner_id and user_id == self.settings.owner_id)

    def check_public_cooldown(self, user_id: int, bucket: str) -> float:
        """Retorna segundos restantes de cooldown (0.0 si puede ejecutar)."""
        if self.is_owner(user_id) or self.settings.public_cooldown_sec <= 0:
            return 0.0
        now = time.monotonic()
        key = (user_id, bucket)
        last = self._public_cooldowns.get(key, 0.0)
        remaining = self.settings.public_cooldown_sec - (now - last)
        if remaining > 0:
            return remaining
        self._public_cooldowns[key] = now
        return 0.0

    async def setup_hook(self) -> None:
        await self.music.connect_node()
        try:
            await self.control_server.start()
        except Exception as exc:
            log.warning("No se pudo iniciar el panel privado local: %s", exc)
        if self.spotify.configured:
            asyncio.create_task(self._warmup_spotify())
        if self.settings.dev_guild_id:
            guild = discord.Object(id=self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Slash commands sincronizados en guild %s", self.settings.dev_guild_id)
        else:
            await self.tree.sync()
            log.info("Slash commands sincronizados globalmente")

    async def _warmup_spotify(self) -> None:
        try:
            await self.spotify._get_app_token()
            log.info("Token de Spotify listo para autocompletado.")
        except Exception as exc:
            log.warning("No se pudo pre-calentar token de Spotify: %s", exc)

    async def close(self) -> None:
        for task in self._alone_tasks.values():
            if not task.done():
                task.cancel()
        self._alone_tasks.clear()
        await self.control_server.stop()
        await self.group_memory.close()
        await self.music.close()
        await self.local_llm.close()
        await self.acria_bridge.close()
        await self.spotify.close()
        await super().close()

    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        track = payload.track
        player = payload.player
        display_title = _extra_str(track, "display_title") or track.title

        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.listening,
                name=display_title[:100],
            )
        )
        if player and player.guild:
            guild_id = player.guild.id
            self.music.on_track_started(guild_id, track)
            music_ch = self._get_music_channel(player.guild, player)
            if music_ch is not None:
                await self._retire_previous_panel(guild_id, delete=True)
                embed = build_now_playing_embed(self, guild_id, track, paused=player.paused)
                view = PlayerControlView(self, guild_id)
                try:
                    msg = await music_ch.send(embed=embed, view=view)
                    self._panel_messages[guild_id] = msg
                except discord.HTTPException:
                    pass

    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        player = payload.player
        if player is None:
            return
        await self.music.handle_track_end(player, payload.track, payload.reason)

    async def on_ready(self) -> None:
        log.info("Conectado como %s (ID: %s)", self.user, self.user.id if self.user else "?")

    def _build_recent_and_memory(
        self,
        guild_id: int | None,
        channel_id: int,
        author_name: str,
        *,
        skip_last: bool = False,
    ) -> tuple[str, str]:
        recent_items = self.directives.get_recent(channel_id, limit=8)
        if skip_last and recent_items:
            recent_items = recent_items[:-1]
        recent_items = recent_items[-6:]
        recent_ctx = "\n".join(
            f"{m.author}{' (Acria)' if m.is_bot else ''}: {m.content[:240]}"
            for m in recent_items
        )
        focus_users = {author_name} | {m.author for m in recent_items if not m.is_bot}
        group_mem = self.group_memory.build_prompt_block(guild_id, focus_users=focus_users)
        return recent_ctx, group_mem

    def _record_known_user(self, guild_id: int, user: discord.abc.User) -> None:
        if user.bot:
            return
        bucket = self._known_members.setdefault(guild_id, {})
        bucket[user.id] = (user.display_name, user.name)

    def _format_guild_members(
        self,
        guild: discord.Guild | None,
        *,
        extra_users: list[discord.abc.User] | None = None,
    ) -> str:
        entries: dict[int, tuple[str, str]] = {}
        if guild is not None:
            for uid, pair in self._known_members.get(guild.id, {}).items():
                entries[uid] = pair
            for member in guild.members:
                if not member.bot:
                    entries[member.id] = (member.display_name, member.name)
        if extra_users:
            for u in extra_users:
                if not u.bot and (self.user is None or u.id != self.user.id):
                    entries[u.id] = (u.display_name, u.name)
        lines: list[str] = []
        for uid, (disp, uname) in list(entries.items())[:50]:
            label = f"{disp} (@{uname})" if disp.lower() != uname.lower() else disp
            lines.append(f"- {label} -> <@{uid}>")
        return "\n".join(lines)

    def _format_all_known_members(self) -> str:
        lines: list[str] = []
        for guild in self.guilds:
            entries: dict[int, tuple[str, str]] = {}
            for uid, pair in self._known_members.get(guild.id, {}).items():
                entries[uid] = pair
            for member in guild.members:
                if not member.bot:
                    entries[member.id] = (member.display_name, member.name)
            for uid, (disp, uname) in list(entries.items())[:30]:
                label = f"{disp} (@{uname})" if disp.lower() != uname.lower() else disp
                lines.append(f"- {guild.name}: {label} -> <@{uid}>")
        return "\n".join(lines[:60])

    def _format_guild_server_context(self, guild: discord.Guild | None) -> str:
        if guild is None:
            return ""
        lines: list[str] = [f"Servidor: {guild.name} (guild_id: {guild.id})"]
        voice_parts = [f"🔊 {vc.name} -> {vc.id}" for vc in guild.voice_channels[:15]]
        if voice_parts:
            lines.append("Canales de voz: " + ", ".join(voice_parts))
        role_parts = [
            f"{r.name} ({r.id})"
            for r in reversed(guild.roles)
            if not r.is_default() and not r.managed
        ][:20]
        if role_parts:
            lines.append("Roles: " + ", ".join(role_parts))
        return "\n".join(lines)

    def _format_available_channels(self) -> str:
        lines: list[str] = []
        for guild in self.guilds:
            me = guild.me
            lines.append(f"=== Servidor: {guild.name} (guild_id: {guild.id}) ===")
            for ch in guild.text_channels:
                if me and not ch.permissions_for(me).send_messages:
                    continue
                lines.append(f"- #{ch.name} (texto) -> channel_id: {ch.id}")
            for vc in guild.voice_channels[:12]:
                lines.append(f"- 🔊 {vc.name} (voz) -> channel_id: {vc.id}")
            roles = [
                f"{r.name} ({r.id})"
                for r in reversed(guild.roles)
                if not r.is_default() and not r.managed
            ][:12]
            if roles:
                lines.append(f"- Roles: {', '.join(roles)}")
        return "\n".join(lines[:75])

    @staticmethod
    def _parse_discord_id(value: object) -> int | None:
        if value is None:
            return None
        if isinstance(value, int) and value > 0:
            return value
        text = str(value).strip()
        if not text:
            return None
        match = re.search(r"\d{15,22}", text)
        if not match:
            return None
        try:
            return int(match.group(0))
        except ValueError:
            return None

    def _resolve_guild_for_action(
        self,
        act: dict[str, object],
        *,
        default_guild: discord.Guild | None,
        target_user_id: int | None = None,
    ) -> discord.Guild | None:
        gid = self._parse_discord_id(act.get("guild_id"))
        if gid is not None:
            g = self.get_guild(gid)
            if g is not None:
                return g
        if default_guild is not None:
            return default_guild
        cid = self._parse_discord_id(act.get("channel_id"))
        if cid is not None:
            ch = self.get_channel(cid)
            if ch is not None and getattr(ch, "guild", None) is not None:
                return ch.guild
        if target_user_id is not None:
            matched_guilds = [
                g
                for g in self.guilds
                if target_user_id in self._known_members.get(g.id, {})
                or g.get_member(target_user_id) is not None
            ]
            if len(matched_guilds) == 1:
                return matched_guilds[0]
            if matched_guilds:
                return matched_guilds[-1]
        if len(self.guilds) == 1:
            return self.guilds[0]
        return None

    async def _resolve_member(
        self,
        guild: discord.Guild,
        user_id: int,
    ) -> discord.Member | None:
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    @staticmethod
    def _explain_forbidden(
        guild: discord.Guild,
        member: discord.Member | None,
        action_label: str,
        exc: discord.Forbidden,
    ) -> str:
        if member is not None:
            if guild.owner_id == member.id:
                return f"⚠️ No puedo {action_label} a **{member.display_name}**: Discord prohíbe a los bots modificar al propietario del servidor."
            me = guild.me
            if me is not None and member.top_role >= me.top_role:
                return (
                    f"⚠️ No puedo {action_label} a **{member.display_name}**: su rol más alto (`{member.top_role.name}`) "
                    f"está igual o por encima del rol de Acria (`{me.top_role.name}`). Sube el rol de Acria en *Ajustes → Roles*."
                )
        return f"⚠️ Sin permisos en **{guild.name}** para {action_label}: `{exc.text or exc}`"

    async def _send_burst(
        self,
        channel: discord.abc.Messageable,
        messages: list[str],
        *,
        delay: float = 1.0,
    ) -> int:
        safe_delay = max(0.6, min(5.0, float(delay or 1.0)))
        allowed = discord.AllowedMentions(users=True, everyone=False, roles=False)
        sent_count = 0
        for idx, raw_msg in enumerate(messages):
            body = raw_msg.strip()[:1950]
            if not body:
                continue
            await channel.send(body, allowed_mentions=allowed)
            sent_count += 1
            if idx < len(messages) - 1:
                await asyncio.sleep(safe_delay)
        return sent_count

    async def _download_message_images(self, message: discord.Message) -> list[Path]:
        """Descarga imágenes adjuntas del mensaje (y del mensaje al que responde, si aplica) a memoria compartida."""
        attachments: list[discord.Attachment] = list(message.attachments)
        if message.reference and message.reference.message_id:
            ref_msg = message.reference.resolved
            if ref_msg is None and isinstance(message.channel, (discord.TextChannel, discord.Thread, discord.DMChannel, discord.VoiceChannel)):
                try:
                    ref_msg = await message.channel.fetch_message(message.reference.message_id)
                except Exception:
                    ref_msg = None
            if isinstance(ref_msg, discord.Message) and ref_msg.attachments:
                attachments.extend(ref_msg.attachments)

        image_atts: list[discord.Attachment] = []
        for att in attachments:
            ct = (att.content_type or "").lower()
            ext = Path(att.filename or "").suffix.lower()
            if (ct.startswith("image/") or ext in IMAGE_EXTS) and att.size <= 15 * 1024 * 1024:
                image_atts.append(att)
            if len(image_atts) >= 3:
                break

        if not image_atts:
            return []

        try:
            INCOMING_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
            INCOMING_MEDIA_DIR.chmod(0o700)
        except OSError:
            pass

        saved: list[Path] = []
        for idx, att in enumerate(image_atts):
            ext = Path(att.filename or "").suffix.lower()
            if ext not in IMAGE_EXTS:
                ct = (att.content_type or "").lower()
                if "png" in ct:
                    ext = ".png"
                elif "webp" in ct:
                    ext = ".webp"
                elif "gif" in ct:
                    ext = ".gif"
                else:
                    ext = ".jpg"
            dest = INCOMING_MEDIA_DIR / f"msg_{message.id}_{idx}{ext}"
            try:
                await att.save(dest)
                if dest.is_file() and dest.stat().st_size > 0:
                    saved.append(dest)
            except Exception as exc:
                log.warning("No pude descargar adjunto '%s': %s", att.filename, exc)

        # Mantener solo los últimos 40 archivos en /dev/shm/acria-discord-media
        try:
            existing = sorted(
                (p for p in INCOMING_MEDIA_DIR.iterdir() if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in existing[40:]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

        return saved

    def _resolve_owner_send_image(self, raw_path: object) -> Path | None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        try:
            p = Path(raw_path.strip()).expanduser().resolve()
        except OSError:
            return None
        if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
            return None
        if p.name in {".env", ".spotify_token.json", ".control_token"}:
            return None
        try:
            if p.stat().st_size > 24 * 1024 * 1024:
                return None
        except OSError:
            return None
        allowed_roots = [
            Path.home().resolve(),
            INCOMING_MEDIA_DIR.resolve(),
            self.acria_bridge.workdir.resolve(),
        ]
        if any(root == p.parent or root in p.parents for root in allowed_roots):
            return p
        return None

    async def _execute_owner_actions(
        self,
        actions: list[dict[str, object]] | None,
        image_path: Path | None,
        *,
        default_guild: discord.Guild | None = None,
        default_channel: discord.abc.Messageable | None = None,
        incoming_images: list[Path] | None = None,
    ) -> list[str]:
        if not actions:
            return []
        notes: list[str] = []
        for act in actions[:10]:
            kind = str(act.get("action") or "").strip().lower()
            raw_cid = act.get("channel_id")
            scope_raw = str(act.get("scope") or "").strip().lower()
            text = str(act.get("text") or "").strip()
            reason = str(act.get("reason") or "Orden del administrador vía Acria").strip()[:500]
            uid = self._parse_discord_id(act.get("user_id") or act.get("member_id") or act.get("target_id"))

            if kind in {"send", "send_image"}:
                target_ch: discord.abc.Messageable | None = None
                label = str(raw_cid or "chat actual")
                raw_cid_str = str(raw_cid or "").strip().lower()
                if not raw_cid_str or raw_cid_str in {"current", "here", "dm", "this"}:
                    target_ch = default_channel
                    if isinstance(target_ch, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                        g_name = target_ch.guild.name if getattr(target_ch, "guild", None) else ""
                        label = f"{g_name} / #{target_ch.name}" if g_name else f"#{target_ch.name}"
                    elif isinstance(target_ch, discord.DMChannel):
                        label = "este chat privado"
                elif raw_cid_str.isdigit():
                    ch_obj = self.get_channel(int(raw_cid_str))
                    if isinstance(ch_obj, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                        target_ch = ch_obj
                        g_name = ch_obj.guild.name if getattr(ch_obj, "guild", None) else ""
                        label = f"{g_name} / #{ch_obj.name}" if g_name else f"#{ch_obj.name}"
                if target_ch is None:
                    notes.append(f"⚠️ No encontré el canal `{raw_cid}` para enviar.")
                    continue
                explicit_img = self._resolve_owner_send_image(
                    act.get("image_path") or act.get("file_path")
                )
                chosen_img: Path | None = explicit_img
                if chosen_img is None and (bool(act.get("attach_image", False)) or kind == "send_image"):
                    if image_path is not None and image_path.is_file():
                        chosen_img = image_path
                    elif incoming_images:
                        chosen_img = next((p for p in incoming_images if p.is_file()), None)
                attach = chosen_img is not None and chosen_img.is_file()
                raw_msgs = act.get("messages") if "messages" in act else text
                seq = _expand_message_sequence(raw_msgs, act.get("repeat", 1), max_messages=None)
                try:
                    delay = float(act.get("delay", 1.0) or 1.0)
                except (TypeError, ValueError):
                    delay = 1.0
                if not seq and not attach:
                    notes.append(f"⚠️ Acción `send` sin texto ni imagen válida para **{label}**.")
                    continue
                try:
                    allowed = discord.AllowedMentions(users=True, everyone=False, roles=False)
                    if attach and chosen_img is not None:
                        first_txt = seq[0][:1950] if seq else None
                        file = discord.File(str(chosen_img), filename=f"acria_{chosen_img.name}")
                        await target_ch.send(content=first_txt, file=file, allowed_mentions=allowed)
                        rest = seq[1:] if seq else []
                        if rest:
                            await asyncio.sleep(max(0.6, min(5.0, delay)))
                            await self._send_burst(target_ch, rest, delay=delay)
                        notes.append(f"✅ Imagen{' y mensajes' if seq else ''} enviada a **{label}**.")
                    elif len(seq) > 1:
                        sent_n = await self._send_burst(target_ch, seq, delay=delay)
                        notes.append(f"✅ Enviados `{sent_n}` mensajes seguidos a **{label}**.")
                    else:
                        await target_ch.send(seq[0][:1950], allowed_mentions=allowed)
                        notes.append(f"✅ Mensaje enviado a **{label}**.")
                except discord.Forbidden as exc:
                    notes.append(
                        f"⚠️ Sin permiso en **{label}** (revisa `Enviar mensajes` y `Adjuntar archivos`): `{exc.text or exc}`"
                    )
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error enviando a **{label}**: `{exc}`")

            elif kind == "directive":
                if not text:
                    continue
                if scope_raw == "global" or not raw_cid:
                    self.directives.set_directive("global", text)
                    notes.append("✅ Directiva secreta **global** guardada.")
                elif str(raw_cid).isdigit():
                    self.directives.set_directive(str(raw_cid), text)
                    ch_obj = self.get_channel(int(str(raw_cid)))
                    label = f"{ch_obj.guild.name} / #{ch_obj.name}" if isinstance(ch_obj, discord.TextChannel) else str(raw_cid)
                    notes.append(f"✅ Directiva secreta guardada para **{label}**.")

            elif kind == "clear_directive":
                if scope_raw in {"global", "all"} or not raw_cid:
                    self.directives.clear_directive(scope_raw or "global")
                    notes.append(f"✅ Directiva secreta borrada (`{scope_raw or 'global'}`).")
                elif str(raw_cid).isdigit():
                    self.directives.clear_directive(str(raw_cid))
                    notes.append(f"✅ Directiva secreta borrada en canal `{raw_cid}`.")

            elif kind == "sync_liked_playlist":
                pl_name = str(act.get("name") or "Me Gusta (Acria)").strip()
                shuffle_flag = bool(act.get("shuffle", False))
                try:
                    res_sync = await self.spotify.sync_liked_to_playlist(
                        name=pl_name,
                        public=True,
                        shuffle=shuffle_flag,
                    )
                    estado = "creada" if res_sync.created_new else "actualizada"
                    extra_skip = f" · omitidas: `{res_sync.skipped_count}`" if res_sync.skipped_count else ""
                    summary_line = (
                        f"🎵 Playlist **{res_sync.name}** {estado} "
                        f"(`{res_sync.synced_count}` canciones{extra_skip}):\n{res_sync.url}"
                    )
                    notes.append(f"✅ {summary_line}")
                    if raw_cid and str(raw_cid).isdigit():
                        target_ch = self._resolve_channel_by_id(str(raw_cid))
                        if target_ch is not None:
                            await target_ch.send(summary_line)
                            notes.append(f"✅ Link publicado también en **#{getattr(target_ch, 'name', raw_cid)}**.")
                except Exception as exc:
                    notes.append(f"⚠️ No pude sincronizar tus Me Gusta a playlist: `{exc}`")

            elif kind in {"nickname", "set_nickname", "nick"}:
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para cambiar apodo.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para cambiar el apodo.")
                    continue
                member = await self._resolve_member(guild, uid)
                if member is None:
                    notes.append(f"⚠️ No encontré al usuario `<@{uid}>` en **{guild.name}**.")
                    continue
                raw_nick = act.get("nickname") if "nickname" in act else act.get("nick")
                new_nick = str(raw_nick).strip()[:32] if raw_nick is not None else ""
                try:
                    await member.edit(nick=new_nick or None, reason=reason)
                    if new_nick:
                        notes.append(f"✅ Apodo de <@{uid}> cambiado a **{new_nick}**.")
                    else:
                        notes.append(f"✅ Apodo de <@{uid}> restablecido.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "cambiar el apodo", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error cambiando apodo de <@{uid}>: `{exc}`")

            elif kind in {"timeout", "isolate", "untimeout"}:
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para aislar.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para aplicar timeout.")
                    continue
                member = await self._resolve_member(guild, uid)
                if member is None:
                    notes.append(f"⚠️ No encontré al usuario `<@{uid}>` en **{guild.name}**.")
                    continue
                if kind == "untimeout":
                    dur_sec = 0
                else:
                    if "duration_sec" in act:
                        raw_dur = act.get("duration_sec")
                    elif "seconds" in act:
                        raw_dur = act.get("seconds")
                    elif "minutes" in act:
                        try:
                            raw_dur = float(act.get("minutes") or 0) * 60.0
                        except (TypeError, ValueError):
                            raw_dur = 60
                    else:
                        raw_dur = 60
                    try:
                        dur_sec = int(float(raw_dur or 0))
                    except (TypeError, ValueError):
                        dur_sec = 60
                dur_sec = max(0, min(dur_sec, 28 * 86400 - 60))
                try:
                    if dur_sec <= 0:
                        await member.timeout(None, reason=reason)
                        notes.append(f"✅ Aislamiento retirado a <@{uid}>.")
                    else:
                        until = discord.utils.utcnow() + timedelta(seconds=dur_sec)
                        await member.timeout(until, reason=reason)
                        notes.append(f"✅ <@{uid}> aislado durante `{dur_sec}s`.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "aislar", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error aplicando aislamiento a <@{uid}>: `{exc}`")

            elif kind in {"voice_disconnect", "disconnect"}:
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para desconectar de voz.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para desconectar de voz.")
                    continue
                member = await self._resolve_member(guild, uid)
                if member is None:
                    notes.append(f"⚠️ No encontré al usuario `<@{uid}>` en **{guild.name}**.")
                    continue
                if member.voice is None or member.voice.channel is None:
                    notes.append(f"⚠️ **{member.display_name}** no está conectado en ningún canal de voz.")
                    continue
                try:
                    await member.move_to(None, reason=reason)
                    notes.append(f"✅ <@{uid}> desconectado del canal de voz.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "desconectar de voz", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error desconectando de voz a <@{uid}>: `{exc}`")

            elif kind in {"voice_move", "move_voice"}:
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para mover de canal de voz.")
                    continue
                vc_id = self._parse_discord_id(act.get("channel_id") or act.get("voice_channel_id"))
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para mover de voz.")
                    continue
                member = await self._resolve_member(guild, uid)
                if member is None:
                    notes.append(f"⚠️ No encontré al usuario `<@{uid}>` en **{guild.name}**.")
                    continue
                target_vc = guild.get_channel(vc_id) if vc_id is not None else None
                if not isinstance(target_vc, (discord.VoiceChannel, discord.StageChannel)):
                    notes.append(f"⚠️ No encontré el canal de voz `{raw_cid}` en **{guild.name}**.")
                    continue
                try:
                    await member.move_to(target_vc, reason=reason)
                    notes.append(f"✅ <@{uid}> movido a **🔊 {target_vc.name}**.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "mover de voz", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error moviendo de voz a <@{uid}>: `{exc}`")

            elif kind in {"voice_mute", "server_mute"}:
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para silenciar en voz.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para silenciar en voz.")
                    continue
                member = await self._resolve_member(guild, uid)
                if member is None:
                    notes.append(f"⚠️ No encontré al usuario `<@{uid}>` en **{guild.name}**.")
                    continue
                mute_val = bool(act.get("mute", True))
                try:
                    await member.edit(mute=mute_val, reason=reason)
                    notes.append(f"✅ <@{uid}> {'silenciado' if mute_val else 'desilenciado'} en voz.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "silenciar en voz", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error cambiando silencio de voz a <@{uid}>: `{exc}`")

            elif kind in {"voice_deafen", "server_deafen"}:
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para ensordecer en voz.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para ensordecer en voz.")
                    continue
                member = await self._resolve_member(guild, uid)
                if member is None:
                    notes.append(f"⚠️ No encontré al usuario `<@{uid}>` en **{guild.name}**.")
                    continue
                deaf_val = bool(act.get("deafen", True))
                try:
                    await member.edit(deafen=deaf_val, reason=reason)
                    notes.append(f"✅ <@{uid}> {'ensordecido' if deaf_val else 'desensordecido'} en voz.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "ensordecer en voz", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error cambiando ensordecimiento de voz a <@{uid}>: `{exc}`")

            elif kind == "kick":
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para expulsar.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para expulsar.")
                    continue
                member = await self._resolve_member(guild, uid)
                if member is None:
                    notes.append(f"⚠️ No encontré al usuario `<@{uid}>` en **{guild.name}**.")
                    continue
                try:
                    await member.kick(reason=reason)
                    notes.append(f"✅ <@{uid}> expulsado de **{guild.name}**.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "expulsar", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error expulsando a <@{uid}>: `{exc}`")

            elif kind == "ban":
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para banear.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para banear.")
                    continue
                member = await self._resolve_member(guild, uid)
                try:
                    del_days = int(act.get("delete_message_days", 0) or 0)
                except (TypeError, ValueError):
                    del_days = 0
                del_days = max(0, min(del_days, 7))
                try:
                    await guild.ban(
                        discord.Object(id=uid),
                        reason=reason,
                        delete_message_seconds=del_days * 86400,
                    )
                    notes.append(f"✅ <@{uid}> baneado de **{guild.name}**.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "banear", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error baneando a <@{uid}>: `{exc}`")

            elif kind == "unban":
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para desbanear.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para desbanear.")
                    continue
                try:
                    await guild.unban(discord.Object(id=uid), reason=reason)
                    notes.append(f"✅ <@{uid}> desbaneado en **{guild.name}**.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, None, "desbanear", exc))
                except discord.NotFound:
                    notes.append(f"⚠️ El usuario `<@{uid}>` no estaba baneado en **{guild.name}**.")
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error desbaneando a <@{uid}>: `{exc}`")

            elif kind in {"add_role", "remove_role"}:
                if uid is None:
                    notes.append("⚠️ Faltó `user_id` válido para gestionar roles.")
                    continue
                guild = self._resolve_guild_for_action(act, default_guild=default_guild, target_user_id=uid)
                if guild is None:
                    notes.append("⚠️ No pude identificar el servidor para gestionar roles.")
                    continue
                member = await self._resolve_member(guild, uid)
                if member is None:
                    notes.append(f"⚠️ No encontré al usuario `<@{uid}>` en **{guild.name}**.")
                    continue
                raw_role = act.get("role") or act.get("role_id") or act.get("role_name")
                role_obj: discord.Role | None = None
                rid = self._parse_discord_id(raw_role)
                if rid is not None:
                    role_obj = guild.get_role(rid)
                if role_obj is None and raw_role:
                    r_query = str(raw_role).strip().lower()
                    role_obj = next((r for r in guild.roles if r.name.lower() == r_query), None)
                    if role_obj is None:
                        role_obj = next((r for r in guild.roles if r_query in r.name.lower()), None)
                if role_obj is None:
                    notes.append(f"⚠️ No encontré el rol `{raw_role}` en **{guild.name}**.")
                    continue
                try:
                    if kind == "add_role":
                        await member.add_roles(role_obj, reason=reason)
                        notes.append(f"✅ Rol **{role_obj.name}** asignado a <@{uid}>.")
                    else:
                        await member.remove_roles(role_obj, reason=reason)
                        notes.append(f"✅ Rol **{role_obj.name}** retirado a <@{uid}>.")
                except discord.Forbidden as exc:
                    notes.append(self._explain_forbidden(guild, member, "gestionar roles", exc))
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error gestionando rol **{role_obj.name}**: `{exc}`")

            elif kind in {"delete_messages", "purge"}:
                target_ch_del: discord.abc.Messageable | None = None
                cid_del = self._parse_discord_id(raw_cid)
                if cid_del is not None:
                    ch_obj = self.get_channel(cid_del)
                    if isinstance(ch_obj, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                        target_ch_del = ch_obj
                elif isinstance(default_channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                    target_ch_del = default_channel
                if target_ch_del is None or not hasattr(target_ch_del, "purge"):
                    notes.append("⚠️ No encontré un canal válido para borrar mensajes.")
                    continue
                try:
                    limit_n = int(act.get("limit", 5) or 5)
                except (TypeError, ValueError):
                    limit_n = 5
                limit_n = max(1, min(limit_n, 50))
                try:
                    if uid is not None:
                        matched = 0

                        def _match_user(m: discord.Message) -> bool:
                            nonlocal matched
                            if m.author.id == uid and matched < limit_n:
                                matched += 1
                                return True
                            return False

                        deleted = await target_ch_del.purge(limit=min(100, limit_n * 4), check=_match_user)
                    else:
                        deleted = await target_ch_del.purge(limit=limit_n)
                    notes.append(f"✅ Borrados `{len(deleted)}` mensajes en **#{getattr(target_ch_del, 'name', 'canal')}**.")
                except discord.Forbidden as exc:
                    notes.append(f"⚠️ Sin permiso para borrar mensajes: `{exc.text or exc}`")
                except discord.HTTPException as exc:
                    notes.append(f"⚠️ Error borrando mensajes: `{exc}`")
        return notes

    async def on_message(self, message: discord.Message) -> None:
        if self.user is None:
            return
        if message.guild is not None:
            self._record_known_user(message.guild.id, message.author)
            for mentioned in message.mentions:
                self._record_known_user(message.guild.id, mentioned)
        if message.content.strip():
            self.directives.record_message(
                message.channel.id,
                message.author.display_name,
                message.clean_content,
                is_bot=message.author.bot,
            )
            # Aprendizaje pasivo por servidor (solo mensajes humanos en canales que Acria puede leer, 0 tokens API)
            if not message.author.bot and message.guild is not None:
                ch_name = getattr(message.channel, "name", str(message.channel.id))
                self.group_memory.observe_message(
                    guild_id=message.guild.id,
                    guild_name=message.guild.name,
                    channel_name=ch_name,
                    author_id=message.author.id,
                    author_name=message.author.display_name,
                    content=message.clean_content,
                    llm_lock=self._local_lock,
                )
        if message.author.bot:
            return

        # Mensajes Directos (MD): canal privado exclusivo para OWNER_ID (paridad Hydrogen CLI + acciones Discord)
        if isinstance(message.channel, discord.DMChannel):
            if not self.is_owner(message.author.id):
                await message.reply(
                    "Los mensajes privados están reservados al administrador del bot.",
                    mention_author=False,
                )
                return
            prompt = message.content.strip()
            incoming_images = await self._download_message_images(message)
            if not prompt and not incoming_images:
                return
            if not prompt and incoming_images:
                prompt = "(El administrador adjuntó esta imagen sin texto adicional. Analízala brevemente o pregúntale qué necesita hacer con ella.)"
            if prompt.lower() in {"/reset", "/nueva", "nueva conversacion", "nueva conversación"}:
                self.acria_bridge.reset_owner_dm_session()
                await message.reply("🔄 Sesión privada reiniciada. Empezamos conversación limpia con Gemini Hydrogen.", mention_author=False)
                return
            if not self.acria_bridge.agy_available:
                await message.reply("El motor Gemini Hydrogen (`agy`) no está disponible ahora.", mention_author=False)
                return
            effort = "high" if _HIGH_EFFORT_RE.search(prompt) else None
            extra_live = ""
            if _PERU_ARK_RE.search(prompt):
                extra_live = await self.acria_bridge.fetch_peru_ark_context_snippet()
            async with message.channel.typing():
                try:
                    res = await self.acria_bridge.owner_private_agent(
                        prompt,
                        effort=effort,
                        extra_live_context=extra_live,
                        available_channels=self._format_available_channels(),
                        available_members=self._format_all_known_members(),
                        use_persistent_dm=True,
                        attached_images=incoming_images,
                    )
                except Exception as exc:
                    log.warning("Error en MD privado de OWNER_ID: %s", exc)
                    await message.reply(f"Error consultando el PC/Gemini: `{exc}`", mention_author=False)
                    return

            action_notes = await self._execute_owner_actions(
                res.actions,
                res.image_path,
                default_channel=message.channel,
                incoming_images=incoming_images,
            )
            final_text = res.text
            if action_notes:
                notes_block = "\n".join(action_notes)
                final_text = f"{final_text}\n\n{notes_block}".strip() if final_text else notes_block

            if res.image_path and res.image_path.is_file():
                filename = f"acria_{res.image_path.name}"
                file = discord.File(str(res.image_path), filename=filename)
                embed = discord.Embed(
                    description=(final_text or prompt)[:1800],
                    color=ACRIA_COLOR_PLAYING,
                )
                embed.set_image(url=f"attachment://{filename}")
                embed.set_footer(text=f"Privado · {res.model} · {res.duration_sec:.1f}s")
                try:
                    await message.reply(embed=embed, file=file, mention_author=False)
                except discord.HTTPException as exc:
                    log.warning("Error adjuntando imagen en MD: %s", exc)
                    await message.reply(
                        f"{final_text}\n\n⚠️ No pude subir la imagen a Discord: `{exc}`".strip()[:1950],
                        mention_author=False,
                    )
                return

            for chunk in _chunk_text(final_text or "Listo."):
                await message.reply(chunk, mention_author=False)
            return

        if self.user in message.mentions:
            cleaned = re.sub(rf"<@!?{self.user.id}>", "", message.content).strip()
            incoming_images = await self._download_message_images(message)
            if not cleaned and not incoming_images:
                await message.reply("¿Dime? Pregúntame o pídeme lo que necesites.", mention_author=False)
                return
            if not cleaned and incoming_images:
                cleaned = "(El usuario compartió esta imagen mencionándote sin texto adicional. Analízala o coméntala naturalmente.)"

            secret_note = self.directives.build_system_note(message.channel.id)
            guild_id = message.guild.id if message.guild else None
            recent_ctx, group_mem = self._build_recent_and_memory(
                guild_id,
                message.channel.id,
                message.author.display_name,
                skip_last=True,
            )

            # Todo @Acria va directo a Gemini Hydrogen (mensaje intacto: charla + web + Nano Banana)
            if self.acria_bridge.agy_available:
                if not self.is_owner(message.author.id):
                    if not self.public_search_enabled:
                        await message.reply(
                            "Las consultas con Gemini están temporalmente reservadas al administrador. Puedes usar `/chat`.",
                            mention_author=False,
                        )
                        return
                    rem = self.check_public_cooldown(message.author.id, "mention")
                    if rem > 0:
                        await message.reply(
                            f"Espera `{int(rem) + 1}s` antes de volver a mencionarme.",
                            mention_author=False,
                        )
                        return

                is_owner_caller = self.is_owner(message.author.id)
                max_burst = None if is_owner_caller else 10
                mention_hints = self._format_guild_members(
                    message.guild,
                    extra_users=list(message.mentions),
                )
                effort = "high" if _HIGH_EFFORT_RE.search(cleaned) else None
                extra_live = ""
                if _PERU_ARK_RE.search(cleaned):
                    extra_live = await self.acria_bridge.fetch_peru_ark_context_snippet()

                async with message.channel.typing():
                    try:
                        res = await self.acria_bridge.chat_agent(
                            cleaned,
                            author_name=message.author.display_name,
                            effort=effort,
                            secret_directive=secret_note,
                            group_memory=group_mem,
                            channel_context=recent_ctx,
                            extra_live_context=extra_live,
                            mention_hints=mention_hints,
                            max_burst_messages=max_burst,
                            allow_mod_actions=is_owner_caller,
                            server_context=(
                                self._format_guild_server_context(message.guild)
                                if is_owner_caller
                                else ""
                            ),
                            attached_images=incoming_images,
                        )
                    except Exception as exc:
                        log.warning("Error consultando Gemini Hydrogen en @mención: %s", exc)
                        await message.reply(
                            f"Tuve un error con Gemini Hydrogen: `{exc}`",
                            mention_author=False,
                        )
                        return

                action_notes: list[str] = []
                if is_owner_caller and res.actions:
                    action_notes = await self._execute_owner_actions(
                        res.actions,
                        res.image_path,
                        default_guild=message.guild,
                        default_channel=message.channel,
                        incoming_images=incoming_images,
                    )

                final_text = res.text
                if action_notes:
                    error_notes = [n for n in action_notes if n.startswith("⚠️")]
                    if error_notes:
                        err_block = "\n".join(error_notes)
                        final_text = f"{final_text}\n\n{err_block}".strip() if final_text else err_block
                    elif not final_text:
                        final_text = "\n".join(action_notes)

                if res.image_path and res.image_path.is_file():
                    filename = f"acria_{res.image_path.name}"
                    file = discord.File(str(res.image_path), filename=filename)
                    embed = discord.Embed(
                        description=(final_text or cleaned)[:1500],
                        color=ACRIA_COLOR_PLAYING,
                    )
                    embed.set_image(url=f"attachment://{filename}")
                    embed.set_footer(text=f"{res.model} · {res.duration_sec:.1f}s")
                    try:
                        await message.reply(embed=embed, file=file, mention_author=False)
                    except discord.Forbidden:
                        await message.reply(
                            f"{final_text}\n\n⚠️ No tengo permiso de **Adjuntar archivos** (`Attach Files`) en este canal para subir la imagen.".strip()[:1950],
                            mention_author=False,
                        )
                    except discord.HTTPException as exc:
                        log.warning("Error subiendo imagen en @mención: %s", exc)
                        await message.reply(
                            f"{final_text}\n\n⚠️ No pude subir la imagen a Discord: `{exc}`".strip()[:1950],
                            mention_author=False,
                        )
                    if res.burst_messages:
                        burst = res.burst_messages if is_owner_caller else res.burst_messages[:10]
                        await self._send_burst(message.channel, burst, delay=res.burst_delay)
                    return

                if final_text:
                    allowed = discord.AllowedMentions(users=True, everyone=False, roles=False)
                    for chunk in _chunk_text(final_text):
                        await message.reply(chunk, mention_author=False, allowed_mentions=allowed)
                if res.burst_messages:
                    burst = res.burst_messages if is_owner_caller else res.burst_messages[:10]
                    await self._send_burst(message.channel, burst, delay=res.burst_delay)
                return

            # Respaldo automático a Ollama local solo si agy no está disponible
            async with message.channel.typing():
                try:
                    async with self._local_lock:
                        reply = await self.local_llm.chat(
                            channel_id=message.channel.id,
                            author_name=message.author.display_name,
                            prompt=cleaned,
                            secret_directive=secret_note,
                            group_memory=group_mem,
                            recent_context=recent_ctx,
                        )
                except Exception as exc:
                    log.warning("Error consultando Ollama: %s", exc)
                    await message.reply(
                        "No pude responder ahora. Revisa `/estado`.",
                        mention_author=False,
                    )
                    return

            for chunk in _chunk_text(reply):
                await message.reply(chunk, mention_author=False)
            return

        await self.process_commands(message)


def build_bot(settings: Settings) -> AcriaBot:
    bot = AcriaBot(settings)

    @bot.tree.command(name="ping", description="Comprueba la latencia del bot.")
    async def ping_cmd(interaction: discord.Interaction) -> None:
        latency_ms = round(bot.latency * 1000)
        await interaction.response.send_message(f"Pong — `{latency_ms} ms`", ephemeral=True)

    @bot.tree.command(name="estado", description="Muestra el estado del modelo local y del puente Acria.")
    async def status_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        ok, detail = await bot.local_llm.health()
        local_status = "🟢" if ok else "🔴"
        bridge_status = f"🟢 {bot.acria_bridge.status_summary()}" if bot.acria_bridge.configured else "⚪ sin configurar"
        if bot.spotify.user_authenticated:
            spotify_status = "🟢 cuenta vinculada (playlists + Me Gusta)"
        elif bot.spotify.configured:
            spotify_status = "🟡 solo links públicos (falta vincular cuenta)"
        else:
            spotify_status = "⚪ sin configurar"
        img_status = (
            f"🟢 {bot.acria_bridge.gemini_images.status_summary()}"
            if bot.acria_bridge.gemini_images.configured
            else f"🟡 {bot.acria_bridge.gemini_images.status_summary()}"
        )
        msg = (
            f"**Acria Discord**\n"
            f"- Modo local (Ollama): {local_status} {detail}\n"
            f"- Antigravity (`/buscar`, `/ark`, `/acria`, `@Acria`): {bridge_status}\n"
            f"- Imágenes (`/imaginar` y chat): {img_status}\n"
            f"- Música: SoundCloud (Lavalink) · Spotify: {spotify_status}\n"
            f"- Latencia Discord: `{round(bot.latency * 1000)} ms`"
        )
        await interaction.followup.send(msg, ephemeral=True)

    @bot.tree.command(name="chat", description="Consulta al modelo local (0 tokens de API).")
    @app_commands.describe(mensaje="Tu pregunta o mensaje")
    async def chat_cmd(interaction: discord.Interaction, mensaje: str) -> None:
        await interaction.response.defer()
        channel_id = interaction.channel_id or 0
        guild_id = interaction.guild.id if interaction.guild else None
        try:
            secret_note = bot.directives.build_system_note(channel_id)
            recent_ctx, group_mem = bot._build_recent_and_memory(
                guild_id,
                channel_id,
                interaction.user.display_name,
                skip_last=False,
            )
            async with bot._local_lock:
                reply = await bot.local_llm.chat(
                    channel_id=channel_id,
                    author_name=interaction.user.display_name,
                    prompt=mensaje,
                    secret_directive=secret_note,
                    group_memory=group_mem,
                    recent_context=recent_ctx,
                )
        except Exception as exc:
            log.warning("Error en /chat: %s", exc)
            await interaction.followup.send(
                "No pude contactar al modelo local. Usa `/estado` para comprobar Ollama.",
            )
            return

        chunks = _chunk_text(reply)
        await interaction.followup.send(chunks[0])
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk)

    @bot.tree.command(name="limpiar", description="Reinicia la memoria corta del canal en el modelo local.")
    async def clear_cmd(interaction: discord.Interaction) -> None:
        bot.local_llm.clear_history(interaction.channel_id or 0)
        await interaction.response.send_message("Memoria local de este canal reiniciada.", ephemeral=True)

    @bot.tree.command(name="acria", description="Consulta privada a Acria/PC y memoria (solo propietario).")
    @app_commands.describe(
        mensaje="Instrucción o pregunta (en privado puede leer acria-memory y el PC)",
        nivel="Nivel de razonamiento (por defecto medium)",
        publico="Si es True se muestra a todos y bloquea acceso al PC para no filtrar datos privados",
    )
    async def acria_cmd(
        interaction: discord.Interaction,
        mensaje: str,
        nivel: Literal["medium", "high", "low"] | None = None,
        publico: bool = False,
    ) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message(
                "Este comando está restringido al administrador del bot. Puedes mencionarme con `@Acria`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=not publico)
        channel_id = interaction.channel_id or 0
        try:
            guild_id = interaction.guild.id if interaction.guild else None
            recent_ctx, group_mem = bot._build_recent_and_memory(
                guild_id,
                channel_id,
                interaction.user.display_name,
                skip_last=False,
            )
            extra_live = ""
            if _PERU_ARK_RE.search(mensaje):
                extra_live = await bot.acria_bridge.fetch_peru_ark_context_snippet()
            if not publico and bot.acria_bridge.agy_available:
                # Modo privado (efímero): política owner_read + acciones en canales Discord
                res = await bot.acria_bridge.owner_private_agent(
                    mensaje,
                    effort=nivel,
                    channel_context=recent_ctx,
                    extra_live_context=extra_live,
                    available_channels=bot._format_available_channels(),
                    available_members=bot._format_all_known_members(),
                    use_persistent_dm=False,
                )
            else:
                # Modo público: política bloqueada para evitar filtrar datos del PC en el servidor
                res = await bot.acria_bridge.chat_agent(
                    mensaje,
                    author_name=interaction.user.display_name,
                    effort=nivel,
                    secret_directive=bot.directives.build_system_note(channel_id),
                    group_memory=group_mem,
                    channel_context=recent_ctx,
                    extra_live_context=extra_live,
                    mention_hints=bot._format_guild_members(interaction.guild),
                    max_burst_messages=None,
                )
        except Exception as exc:
            log.warning("Error en /acria: %s", exc)
            await interaction.followup.send(f"Error consultando Antigravity: `{exc}`", ephemeral=not publico)
            return

        action_notes = await bot._execute_owner_actions(res.actions, res.image_path) if not publico else []
        final_text = res.text
        if action_notes:
            notes_block = "\n".join(action_notes)
            final_text = f"{final_text}\n\n{notes_block}".strip() if final_text else notes_block

        if res.image_path and res.image_path.is_file():
            filename = f"acria_{res.image_path.name}"
            file = discord.File(str(res.image_path), filename=filename)
            embed = discord.Embed(
                description=(final_text or mensaje)[:1800],
                color=ACRIA_COLOR_PLAYING,
            )
            embed.set_image(url=f"attachment://{filename}")
            embed.set_footer(text=f"{res.model} · {res.duration_sec:.1f}s")
            await interaction.followup.send(embed=embed, file=file, ephemeral=not publico)
            return

        chunks = _chunk_text(final_text or "Listo.")
        await interaction.followup.send(chunks[0], ephemeral=not publico)
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk, ephemeral=not publico)

    @bot.tree.command(name="memoria", description="Gestiona lo que Acria aprende del chat de este servidor (solo propietario).")
    @app_commands.describe(
        accion="ver, aprender (escanea últimos 50 mensajes), activar, pausar u olvidar",
        filtro="Para 'olvidar': palabra/nombre concreto o 'todo' para borrar toda la memoria del servidor",
    )
    async def memory_cmd(
        interaction: discord.Interaction,
        accion: Literal["ver", "aprender", "activar", "pausar", "olvidar"] = "ver",
        filtro: str | None = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message(
                "Solo el administrador puede gestionar la memoria del servidor.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        if accion == "ver":
            report = bot.group_memory.format_human_report(guild.id)
            chunks = _chunk_text(report)
            await interaction.response.send_message(chunks[0], ephemeral=True)
            for chunk in chunks[1:]:
                await interaction.followup.send(chunk, ephemeral=True)
            return

        if accion in {"activar", "pausar"}:
            enabled = accion == "activar"
            bot.group_memory.set_enabled(guild.id, enabled, guild.name)
            state_txt = "activado" if enabled else "pausado"
            await interaction.response.send_message(
                f"🧠 Aprendizaje pasivo **{state_txt}** en **{guild.name}**.",
                ephemeral=True,
            )
            return

        if accion == "olvidar":
            msg = bot.group_memory.forget(guild.id, filtro or "todo")
            await interaction.response.send_message(f"🧠 {msg}", ephemeral=True)
            return

        # accion == "aprender"
        await interaction.response.defer(ephemeral=True)
        ch = interaction.channel
        if not isinstance(ch, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            await interaction.followup.send("No puedo leer historial en este tipo de canal.", ephemeral=True)
            return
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
            await interaction.followup.send(f"No pude leer el historial del canal: `{exc}`", ephemeral=True)
            return
        if not collected:
            await interaction.followup.send("No encontré mensajes de usuarios recientes para aprender.", ephemeral=True)
            return
        try:
            added = await bot.group_memory.learn_from_messages(
                guild_id=guild.id,
                guild_name=guild.name,
                messages=collected,
                llm_lock=bot._local_lock,
            )
        except Exception as exc:
            log.warning("Error en /memoria aprender: %s", exc)
            await interaction.followup.send(f"Falló el aprendizaje local (Ollama): `{exc}`", ephemeral=True)
            return
        summary = bot.group_memory.format_human_report(guild.id)
        chunks = _chunk_text(f"🧠 Escaneados `{len(collected)}` mensajes (+`{added}` datos nuevos).\n\n{summary}")
        await interaction.followup.send(chunks[0], ephemeral=True)
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk, ephemeral=True)

    @bot.tree.command(name="buscar", description="Busca información en internet usando Gemini Hydrogen.")
    @app_commands.describe(
        consulta="Qué quieres buscar (ej. IPs, guías, noticias, parches)",
        nivel="Nivel de análisis: medium (rápido) o high (más profundo)",
    )
    async def search_cmd(
        interaction: discord.Interaction,
        consulta: str,
        nivel: Literal["medium", "high"] | None = None,
    ) -> None:
        if not bot.acria_bridge.configured:
            await interaction.response.send_message("El motor de búsqueda Antigravity no está disponible ahora.", ephemeral=True)
            return
        if not bot.is_owner(interaction.user.id):
            if not bot.public_search_enabled:
                await interaction.response.send_message(
                    "Las búsquedas web están temporalmente restringidas al administrador.",
                    ephemeral=True,
                )
                return
            rem = bot.check_public_cooldown(interaction.user.id, "search")
            if rem > 0:
                await interaction.response.send_message(
                    f"Espera `{int(rem) + 1}s` antes de hacer otra búsqueda web.",
                    ephemeral=True,
                )
                return
        await interaction.response.defer()
        channel_id = interaction.channel_id or 0
        try:
            res = await bot.acria_bridge.search_web_answer(
                consulta,
                author_name=interaction.user.display_name,
                effort=nivel or "medium",
                secret_directive=bot.directives.build_system_note(channel_id),
            )
        except Exception as exc:
            log.warning("Error en /buscar: %s", exc)
            await interaction.followup.send(f"No pude completar la búsqueda: `{exc}`")
            return

        header = f"🔎 **{consulta[:120]}**\n\n"
        footer = f"\n\n*— {res.model} ({res.duration_sec:.1f}s)*" if res.duration_sec else f"\n\n*— {res.model}*"
        chunks = _chunk_text(header + res.text + footer)
        await interaction.followup.send(chunks[0])
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk)

    @bot.tree.command(name="ark", description="Busca las IPs públicas más recientes del clúster Peru Ark.")
    @app_commands.describe(mapa="Opcional: mapa específico (ej. The Island, Fjordur, Valguero, Extinction)")
    async def ark_cmd(interaction: discord.Interaction, mapa: str | None = None) -> None:
        if not bot.acria_bridge.configured:
            await interaction.response.send_message("El motor de búsqueda Antigravity no está disponible ahora.", ephemeral=True)
            return
        if not bot.is_owner(interaction.user.id):
            if not bot.public_search_enabled:
                await interaction.response.send_message(
                    "Este comando está restringido temporalmente al administrador.",
                    ephemeral=True,
                )
                return
            rem = bot.check_public_cooldown(interaction.user.id, "search")
            if rem > 0:
                await interaction.response.send_message(
                    f"Espera `{int(rem) + 1}s` antes de hacer otra consulta.",
                    ephemeral=True,
                )
                return
        await interaction.response.defer()
        channel_id = interaction.channel_id or 0
        try:
            res = await bot.acria_bridge.search_peru_ark(
                mapa=mapa,
                effort="medium",
                secret_directive=bot.directives.build_system_note(channel_id),
            )
        except Exception as exc:
            log.warning("Error en /ark: %s", exc)
            await interaction.followup.send(f"No pude consultar las IPs de Peru Ark: `{exc}`")
            return

        title = f"🦖 Peru Ark — {mapa}" if mapa else "🦖 Peru Ark — IPs públicas"
        if len(res.text) <= 3900:
            embed = discord.Embed(title=title[:256], description=res.text, color=ACRIA_COLOR_PLAYING)
            embed.set_footer(text=f"{res.model} · {res.duration_sec:.1f}s")
            await interaction.followup.send(embed=embed)
        else:
            chunks = _chunk_text(f"**{title}**\n\n{res.text}")
            await interaction.followup.send(chunks[0])
            for chunk in chunks[1:]:
                await interaction.followup.send(chunk)

    @bot.tree.command(name="imaginar", description="Genera una imagen con Nano Banana (Gemini) directo en Discord.")
    @app_commands.describe(
        descripcion="Qué imagen quieres generar",
        estilo="Opcional: estilo visual (ej. anime, realista, pixel art, cyberpunk)",
    )
    async def imagine_cmd(
        interaction: discord.Interaction,
        descripcion: str,
        estilo: str = "",
    ) -> None:
        if not (bot.acria_bridge.gemini_images.configured or bot.acria_bridge.agy_available):
            await interaction.response.send_message("La generación de imágenes no está disponible ahora.", ephemeral=True)
            return
        if not bot.is_owner(interaction.user.id):
            if not bot.public_imagine_enabled:
                await interaction.response.send_message(
                    "La generación de imágenes está reservada al administrador para cuidar la cuota.",
                    ephemeral=True,
                )
                return
            rem = bot.check_public_cooldown(interaction.user.id, "imagine")
            if rem > 0:
                await interaction.response.send_message(
                    f"Espera `{int(rem) + 1}s` antes de generar otra imagen.",
                    ephemeral=True,
                )
                return
        await interaction.response.defer()
        try:
            res = await bot.acria_bridge.generate_image(descripcion, estilo=estilo)
        except Exception as exc:
            log.warning("Error en /imaginar: %s", exc)
            await interaction.followup.send(f"No pude generar la imagen: `{exc}`")
            return

        if not res.image_path or not res.image_path.is_file():
            fallback = res.caption or "No se recibió archivo de imagen desde Nano Banana."
            await interaction.followup.send(f"⚠️ {fallback[:1800]}")
            return

        filename = f"acria_{res.image_path.name}"
        file = discord.File(str(res.image_path), filename=filename)
        embed = discord.Embed(
            title="🎨 Imagen generada (Nano Banana)",
            description=descripcion[:500],
            color=ACRIA_COLOR_PLAYING,
        )
        embed.set_image(url=f"attachment://{filename}")
        footer = f"Pedido por {interaction.user.display_name} · {res.model} · {res.duration_sec:.1f}s"
        if estilo.strip():
            footer = f"Estilo: {estilo.strip()} · " + footer
        embed.set_footer(text=footer[:2048])
        await interaction.followup.send(embed=embed, file=file)

    @bot.tree.command(name="play", description="Reproduce música desde SoundCloud o links de Spotify.")
    @app_commands.describe(cancion="Nombre de canción/artista, URL de SoundCloud o link de Spotify")
    async def play_cmd(interaction: discord.Interaction, cancion: str) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        ephemeral = not bot._is_in_voice_chat(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        player = await bot.music.ensure_player(interaction)
        if player is None:
            await interaction.followup.send("Primero entra a un canal de voz para poder unirme.", ephemeral=ephemeral)
            return
        voice_hint = f" · Panel en {player.channel.mention}" if ephemeral and player.channel else ""

        if bot.spotify.parse_url(cancion):
            if not bot.spotify.configured:
                await interaction.followup.send(
                    "Para usar links de Spotify, agrega `SPOTIFY_CLIENT_ID` y `SPOTIFY_CLIENT_SECRET` en `.env`.",
                    ephemeral=ephemeral,
                )
                return
            try:
                collection_name, sp_tracks = await bot.spotify.resolve_url(cancion, limit=30)
            except Exception as exc:
                log.warning("Error resolviendo link de Spotify '%s': %s", cancion, exc)
                await interaction.followup.send("No pude leer ese enlace desde la API de Spotify.", ephemeral=ephemeral)
                return
            if not sp_tracks:
                await interaction.followup.send("No encontré canciones válidas en ese enlace de Spotify.", ephemeral=ephemeral)
                return

            first_title, started, pending_count = await bot.music.enqueue_spotify_tracks(
                player,
                sp_tracks,
                interaction.user.display_name,
            )
            if first_title is None:
                await interaction.followup.send(
                    "No encontré coincidencias en SoundCloud para ese enlace de Spotify.",
                    ephemeral=ephemeral,
                )
                return
            if collection_name:
                extra_msg = f" *(+{pending_count} en cola)*" if pending_count else ""
                await interaction.followup.send(
                    f"🎧 Spotify **{collection_name}** → **{first_title}**{extra_msg}{voice_hint}",
                    ephemeral=ephemeral,
                )
            elif started:
                await interaction.followup.send(f"▶ Cargando **{first_title}**...{voice_hint}", ephemeral=ephemeral)
            else:
                pos = bot.music.get_queue_length(interaction.guild.id)
                await interaction.followup.send(
                    f"➕ Añadida a la cola (#{pos}): **{first_title}**{voice_hint}",
                    ephemeral=ephemeral,
                )
            return

        try:
            tracks = await bot.music.search(
                cancion,
                requested_by=interaction.user.display_name,
            )
        except Exception as exc:
            log.warning("Error buscando pista '%s': %s", cancion, exc)
            await interaction.followup.send("No pude buscar esa canción en SoundCloud (Lavalink).", ephemeral=ephemeral)
            return
        if not tracks:
            await interaction.followup.send("No encontré resultados en SoundCloud para esa búsqueda.", ephemeral=ephemeral)
            return
        track = tracks[0]
        started = await bot.music.enqueue_and_play(player, track, interaction.user.display_name)
        title = _extra_str(track, "display_title") or track.title
        if started:
            await interaction.followup.send(f"▶ Cargando **{title}**...{voice_hint}", ephemeral=ephemeral)
        else:
            pos = bot.music.get_queue_length(interaction.guild.id)
            await interaction.followup.send(f"➕ Añadida a la cola (#{pos}): **{title}**{voice_hint}", ephemeral=ephemeral)

    @play_cmd.autocomplete("cancion")
    async def play_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        query = current.strip()
        if len(query) < 2 or query.startswith(("http", "spotify:", "scpick:")):
            return []

        async def _fetch_spotify() -> list[SpotifyTrack]:
            if not bot.spotify.configured:
                return []
            try:
                return await asyncio.wait_for(
                    bot.spotify.search_tracks(query, limit=10),
                    timeout=2.2,
                )
            except Exception as exc:
                log.warning("Autocomplete Spotify falló para '%s': %s", query, exc)
                return []

        async def _fetch_soundcloud() -> list[tuple[str, str]]:
            sc_limit = 15 if bot.spotify.configured else 25
            try:
                return await asyncio.wait_for(
                    bot.music.search_suggestions(query, limit=sc_limit),
                    timeout=2.2,
                )
            except Exception as exc:
                log.warning("Autocomplete SoundCloud falló para '%s': %s", query, exc)
                return []

        sp_tracks, sc_suggestions = await asyncio.gather(
            _fetch_spotify(),
            _fetch_soundcloud(),
        )

        choices: list[app_commands.Choice[str]] = []
        seen_values: set[str] = set()

        for tr in sp_tracks:
            total_sec = tr.duration_ms // 1000
            mins, secs = divmod(total_sec, 60)
            dur = f"{mins}:{secs:02d}" if total_sec else ""
            base = f"🟢 {tr.display_name} ({dur})" if dur else f"🟢 {tr.display_name}"
            label = base[:97] + "..." if len(base) > 100 else base
            value = tr.url if tr.url and len(tr.url) <= 100 else tr.search_query[:100]
            if value and value not in seen_values:
                seen_values.add(value)
                choices.append(app_commands.Choice(name=label, value=value))
                if len(choices) >= 25:
                    return choices

        for sc_label, sc_val in sc_suggestions:
            base = f"🟠 {sc_label}"
            label = base[:97] + "..." if len(base) > 100 else base
            value = sc_val[:100]
            if value and value not in seen_values:
                seen_values.add(value)
                choices.append(app_commands.Choice(name=label, value=value))
                if len(choices) >= 25:
                    break

        return choices

    @bot.tree.command(name="megusta", description="Reproduce todas tus canciones de Me Gusta de Spotify.")
    @app_commands.describe(
        aleatorio="Mezclar el orden de tus Me Gusta (por defecto True)",
        cantidad="Opcional: limitar cuántas canciones cargar (vacío = todas)",
    )
    async def liked_cmd(
        interaction: discord.Interaction,
        aleatorio: bool = True,
        cantidad: app_commands.Range[int, 1, 1000] | None = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        if not bot.spotify.user_authenticated:
            await interaction.response.send_message(
                "Tu cuenta de Spotify aún no está vinculada. Configura `SPOTIFY_CLIENT_ID`/`SPOTIFY_CLIENT_SECRET` en `.env` y ejecuta `.venv/bin/python -m src.music.spotify_auth`.",
                ephemeral=True,
            )
            return
        ephemeral = not bot._is_in_voice_chat(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        player = await bot.music.ensure_player(interaction)
        if player is None:
            await interaction.followup.send("Primero entra a un canal de voz para poder unirme.", ephemeral=ephemeral)
            return
        voice_hint = f" · Panel en {player.channel.mention}" if ephemeral and player.channel else ""
        try:
            tracks = await bot.spotify.get_liked_tracks(limit=cantidad)
        except Exception as exc:
            log.warning("Error leyendo Me Gusta de Spotify: %s", exc)
            await interaction.followup.send("No pude leer tus Me Gusta desde Spotify.", ephemeral=ephemeral)
            return
        if not tracks:
            await interaction.followup.send("No encontré canciones en tus Me Gusta de Spotify.", ephemeral=ephemeral)
            return
        if aleatorio:
            random.shuffle(tracks)
        first_title, _, pending_count = await bot.music.enqueue_spotify_tracks(
            player,
            tracks,
            interaction.user.display_name,
        )
        if first_title is None:
            await interaction.followup.send(
                "No encontré coincidencias en SoundCloud para tus Me Gusta.",
                ephemeral=ephemeral,
            )
            return
        extra_msg = f" *(+{pending_count} en cola · {len(tracks)} cargadas)*" if pending_count else ""
        await interaction.followup.send(
            f"💜 Tus Me Gusta → **{first_title}**{extra_msg}{voice_hint}",
            ephemeral=ephemeral,
        )

    @bot.tree.command(
        name="megusta_playlist",
        description="Sincroniza tus Me Gusta de Spotify a una playlist pública (lista para FlaviBot).",
    )
    @app_commands.describe(
        aleatorio="Mezclar el orden de la playlist al sincronizar (por defecto False)",
        nombre="Nombre de la playlist espejo (por defecto: Me Gusta (Acria))",
    )
    async def liked_mirror_cmd(
        interaction: discord.Interaction,
        aleatorio: bool = False,
        nombre: str = "Me Gusta (Acria)",
    ) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message(
                "Solo el administrador puede sincronizar su biblioteca de Spotify.",
                ephemeral=True,
            )
            return
        if not bot.spotify.user_authenticated:
            await interaction.response.send_message(
                "Tu cuenta de Spotify aún no está vinculada. Ejecuta `.venv/bin/python -m src.music.spotify_auth`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            res = await bot.spotify.sync_liked_to_playlist(
                name=nombre.strip() or "Me Gusta (Acria)",
                public=True,
                shuffle=aleatorio,
            )
        except Exception as exc:
            log.warning("Error sincronizando playlist espejo de Me Gusta: %s", exc)
            await interaction.followup.send(f"No pude sincronizar tus Me Gusta: `{exc}`", ephemeral=True)
            return
        estado = "creada" if res.created_new else "actualizada"
        orden = "aleatorio" if res.shuffled else "recientes primero"
        skip_note = f" (omitidas `{res.skipped_count}` sin URI válido)" if res.skipped_count else ""
        await interaction.followup.send(
            f"💜 Playlist **{res.name}** {estado} con `{res.synced_count}` canciones ({orden}){skip_note}.\n"
            f"Enlace listo para FlaviBot (`/play` o `/playlist`):\n{res.url}",
            ephemeral=True,
        )

    @bot.tree.command(name="playlists", description="Lista o reproduce una de tus playlists de Spotify vía SoundCloud.")
    @app_commands.describe(
        nombre="Elige una playlist (escribe para filtrar) o déjalo vacío para ver la lista",
        aleatorio="Mezclar el orden de las canciones",
    )
    async def playlists_cmd(
        interaction: discord.Interaction,
        nombre: str | None = None,
        aleatorio: bool = False,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        if not bot.spotify.user_authenticated:
            await interaction.response.send_message(
                "Tu cuenta de Spotify aún no está vinculada. Configura `SPOTIFY_CLIENT_ID`/`SPOTIFY_CLIENT_SECRET` en `.env` y ejecuta `.venv/bin/python -m src.music.spotify_auth`.",
                ephemeral=True,
            )
            return
        ephemeral = not bot._is_in_voice_chat(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        try:
            playlists = await bot.spotify.get_user_playlists(limit=25)
        except Exception as exc:
            log.warning("Error listando playlists de Spotify: %s", exc)
            await interaction.followup.send("No pude listar tus playlists de Spotify.", ephemeral=ephemeral)
            return
        if not playlists:
            await interaction.followup.send("No encontré playlists en tu cuenta de Spotify.", ephemeral=ephemeral)
            return

        if not nombre:
            lines = ["**Tus playlists de Spotify:**"]
            for pl in playlists[:15]:
                lines.append(f"- **{pl.name}** ({pl.total} canciones)")
            lines.append("\nUsa `/playlists nombre:<playlist>` para reproducir una.")
            await interaction.followup.send("\n".join(lines), ephemeral=ephemeral)
            return

        selected = next(
            (pl for pl in playlists if pl.playlist_id == nombre or pl.name.lower() == nombre.lower()),
            None,
        )
        if selected is None:
            selected = next((pl for pl in playlists if nombre.lower() in pl.name.lower()), None)
        if selected is None:
            await interaction.followup.send(f"No encontré ninguna playlist que coincida con `{nombre}`.", ephemeral=ephemeral)
            return

        player = await bot.music.ensure_player(interaction)
        if player is None:
            await interaction.followup.send("Primero entra a un canal de voz para poder unirme.", ephemeral=ephemeral)
            return
        voice_hint = f" · Panel en {player.channel.mention}" if ephemeral and player.channel else ""
        try:
            pl_name, tracks = await bot.spotify.get_playlist_tracks(selected.playlist_id, limit=500)
        except Exception as exc:
            log.warning("Error leyendo playlist '%s': %s", selected.name, exc)
            await interaction.followup.send("No pude leer las canciones de esa playlist.", ephemeral=ephemeral)
            return
        if not tracks:
            await interaction.followup.send(f"La playlist **{pl_name}** no tiene canciones reproducibles.", ephemeral=ephemeral)
            return
        if aleatorio:
            random.shuffle(tracks)
        first_title, _, pending_count = await bot.music.enqueue_spotify_tracks(
            player,
            tracks,
            interaction.user.display_name,
        )
        if first_title is None:
            await interaction.followup.send(
                f"No encontré coincidencias en SoundCloud para **{pl_name}**.",
                ephemeral=ephemeral,
            )
            return
        extra_msg = f" *(+{pending_count} en cola)*" if pending_count else ""
        await interaction.followup.send(
            f"🎧 Playlist **{pl_name}** → **{first_title}**{extra_msg}{voice_hint}",
            ephemeral=ephemeral,
        )

    @playlists_cmd.autocomplete("nombre")
    async def playlists_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if not bot.spotify.user_authenticated:
            return []
        try:
            playlists = await asyncio.wait_for(bot.spotify.get_user_playlists(limit=25), timeout=2.5)
        except Exception:
            return []
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for pl in playlists:
            if needle and needle not in pl.name.lower():
                continue
            label = f"{pl.name} ({pl.total})"
            if len(label) > 100:
                label = label[:97] + "..."
            choices.append(app_commands.Choice(name=label, value=pl.playlist_id))
            if len(choices) >= 25:
                break
        return choices

    @bot.tree.command(name="skip", description="Salta la canción actual (pasa a la cola o autoplay).")
    async def skip_cmd(interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        ephemeral = not bot._is_in_voice_chat(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        skipped = await bot.music.skip(interaction.guild)
        if skipped:
            await interaction.followup.send("⏭ Saltando canción...", ephemeral=ephemeral)
        else:
            await interaction.followup.send("No hay nada reproduciéndose ahora.", ephemeral=True)

    @bot.tree.command(name="stop", description="Detiene la música, limpia la cola y sale del canal de voz.")
    async def stop_cmd(interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        ephemeral = not bot._is_in_voice_chat(interaction)
        await bot.music.stop_and_disconnect(interaction.guild)
        await bot._retire_previous_panel(interaction.guild.id)
        await interaction.response.send_message("⏹ Música detenida y cola limpia.", ephemeral=ephemeral)

    @bot.tree.command(name="cola", description="Muestra la canción actual y la cola.")
    async def queue_cmd(interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        player = bot.music.get_player(interaction.guild)
        upcoming = bot.music.get_queue_titles(interaction.guild.id, limit=10)
        total_pending = bot.music.get_queue_length(interaction.guild.id)
        if not player or (not player.current and not upcoming):
            await interaction.response.send_message("No hay música en cola.", ephemeral=True)
            return
        lines: list[str] = []
        if player.current:
            cur_title = _extra_str(player.current, "display_title") or player.current.title
            lines.append(f"**Ahora:** {cur_title}")
        if upcoming:
            lines.append(f"**Siguiente ({total_pending} en cola):**")
            for idx, item_title in enumerate(upcoming, start=1):
                lines.append(f"{idx}. {item_title}")
        mode = "activado" if bot.music.is_autoplay_enabled(interaction.guild.id) else "desactivado"
        lines.append(f"**Autoplay:** {mode}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @bot.tree.command(name="autoplay", description="Activa o desactiva la música recomendada automática.")
    @app_commands.describe(activo="True para activar autoplay, False para desactivarlo")
    async def autoplay_cmd(interaction: discord.Interaction, activo: bool) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        player = bot.music.get_player(interaction.guild)
        if not player:
            await interaction.response.send_message("No estoy conectada a ningún canal de voz.", ephemeral=True)
            return
        ephemeral = not bot._is_in_voice_chat(interaction)
        bot.music.set_autoplay(interaction.guild.id, activo)
        texto = "activado (seguiré poniendo música relacionada en SoundCloud)" if activo else "desactivado"
        await interaction.response.send_message(f"📻 Autoplay **{texto}**.", ephemeral=ephemeral)

    return bot


def main() -> None:
    settings = Settings.from_env()
    bot = build_bot(settings)
    bot.run(settings.discord_token)


if __name__ == "__main__":
    main()

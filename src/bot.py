from __future__ import annotations

import asyncio
import logging
import random
import re

import discord
import wavelink
from discord import app_commands
from discord.ext import commands

from src.ai.bridge_client import AcriaBridgeClient
from src.ai.ollama_client import LocalLLMClient
from src.config import Settings
from src.music.manager import MusicManager
from src.music.spotify_client import SpotifyClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("bot-de-discord")

DISCORD_MAX_LEN = 1950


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


class DiscordMusicBot(commands.Bot):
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
        # Evita saturar la CPU si varios usuarios consultan el modelo local a la vez.
        self._local_lock = asyncio.Semaphore(1)

    async def setup_hook(self) -> None:
        await self.music.connect_node()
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
        await self.music.close()
        await self.local_llm.close()
        await self.acria_bridge.close()
        await self.spotify.close()
        await super().close()

    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        track = payload.track
        player = payload.player
        display_title = track.title
        requested_by = None
        if track.extras:
            display_title = getattr(track.extras, "display_title", None) or track.title
            requested_by = getattr(track.extras, "requested_by", None)

        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.listening,
                name=display_title[:100],
            )
        )
        if player and player.guild:
            self.music.remember_track(player.guild.id, track)
            channel_id = self.music.get_text_channel_id(player.guild.id)
            if channel_id:
                channel = self.get_channel(channel_id)
                if isinstance(channel, (discord.TextChannel, discord.Thread)):
                    prefix = "▶ Reproduciendo:" if requested_by else "📻 Autoplay:"
                    suffix = f" *(pedido por {requested_by})*" if requested_by else ""
                    try:
                        await channel.send(f"{prefix} **{display_title}**{suffix}")
                    except discord.HTTPException:
                        pass

    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        player = payload.player
        if player is None:
            return
        await self.music.handle_track_end(player, payload.track, payload.reason)

    async def on_ready(self) -> None:
        log.info("Conectado como %s (ID: %s)", self.user, self.user.id if self.user else "?")

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.user is None:
            return
        if self.user in message.mentions:
            cleaned = re.sub(rf"<@!?{self.user.id}>", "", message.content).strip()
            if not cleaned:
                await message.reply("¿Dime? Pregunta algo o usa `/estado`.", mention_author=False)
                return
            async with message.channel.typing():
                try:
                    async with self._local_lock:
                        reply = await self.local_llm.chat(
                            channel_id=message.channel.id,
                            author_name=message.author.display_name,
                            prompt=cleaned,
                        )
                except Exception as exc:
                    log.warning("Error consultando Ollama: %s", exc)
                    await message.reply(
                        "El modelo local no respondió. Revisa que Ollama esté encendido (`/estado`).",
                        mention_author=False,
                    )
                    return

            for chunk in _chunk_text(reply):
                await message.reply(chunk, mention_author=False)
            return

        await self.process_commands(message)


def build_bot(settings: Settings) -> DiscordMusicBot:
    bot = DiscordMusicBot(settings)

    @bot.tree.command(name="ping", description="Comprueba la latencia del bot.")
    async def ping_cmd(interaction: discord.Interaction) -> None:
        latency_ms = round(bot.latency * 1000)
        await interaction.response.send_message(f"Pong — `{latency_ms} ms`", ephemeral=True)

    @bot.tree.command(name="estado", description="Muestra el estado de música, Spotify, Ollama y puente.")
    async def status_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        ok, detail = await bot.local_llm.health()
        local_status = "🟢" if ok else "🔴"
        bridge_status = "🟢 configurado" if bot.acria_bridge.configured else "⚪ sin configurar"
        if bot.spotify.user_authenticated:
            spotify_status = "🟢 cuenta vinculada (playlists + Me Gusta)"
        elif bot.spotify.configured:
            spotify_status = "🟡 solo links públicos y autocompletado (falta vincular cuenta)"
        else:
            spotify_status = "⚪ sin configurar"
        msg = (
            f"**Bot de Discord**\n"
            f"- Música: SoundCloud (Lavalink) · Spotify: {spotify_status}\n"
            f"- Modo local (Ollama): {local_status} {detail}\n"
            f"- Puente externo (`/acria`): {bridge_status}\n"
            f"- Latencia Discord: `{round(bot.latency * 1000)} ms`"
        )
        await interaction.followup.send(msg, ephemeral=True)

    @bot.tree.command(name="chat", description="Consulta al modelo local Ollama (0 tokens de API).")
    @app_commands.describe(mensaje="Tu pregunta o mensaje")
    async def chat_cmd(interaction: discord.Interaction, mensaje: str) -> None:
        await interaction.response.defer()
        channel_id = interaction.channel_id or 0
        try:
            async with bot._local_lock:
                reply = await bot.local_llm.chat(
                    channel_id=channel_id,
                    author_name=interaction.user.display_name,
                    prompt=mensaje,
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

    @bot.tree.command(name="acria", description="Puente HTTP hacia agente avanzado (solo propietario).")
    @app_commands.describe(mensaje="Instrucción para el agente externo")
    async def acria_cmd(interaction: discord.Interaction, mensaje: str) -> None:
        if bot.settings.owner_id == 0 or interaction.user.id != bot.settings.owner_id:
            await interaction.response.send_message(
                "Este comando está restringido al administrador del bot por seguridad.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            reply = await bot.acria_bridge.ask(
                prompt=mensaje,
                author_id=interaction.user.id,
                channel_id=interaction.channel_id or 0,
            )
        except Exception as exc:
            log.warning("Error en /acria: %s", exc)
            await interaction.followup.send(f"Error consultando el puente: `{exc}`", ephemeral=True)
            return

        chunks = _chunk_text(reply)
        await interaction.followup.send(chunks[0], ephemeral=True)
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk, ephemeral=True)

    @bot.tree.command(name="play", description="Reproduce música desde SoundCloud o links de Spotify.")
    @app_commands.describe(cancion="Nombre de canción/artista, URL de SoundCloud o link de Spotify")
    async def play_cmd(interaction: discord.Interaction, cancion: str) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        await interaction.response.defer()
        player = await bot.music.ensure_player(interaction)
        if player is None:
            await interaction.followup.send("Primero entra a un canal de voz para poder unirme.")
            return

        if bot.spotify.parse_url(cancion):
            if not bot.spotify.configured:
                await interaction.followup.send(
                    "Para usar links de Spotify, agrega `SPOTIFY_CLIENT_ID` y `SPOTIFY_CLIENT_SECRET` en `.env`."
                )
                return
            try:
                collection_name, sp_tracks = await bot.spotify.resolve_url(cancion, limit=30)
            except Exception as exc:
                log.warning("Error resolviendo link de Spotify '%s': %s", cancion, exc)
                await interaction.followup.send("No pude leer ese enlace desde la API de Spotify.")
                return
            if not sp_tracks:
                await interaction.followup.send("No encontré canciones válidas en ese enlace de Spotify.")
                return

            first_track, started, pending_count = await bot.music.enqueue_spotify_tracks(
                player,
                sp_tracks,
                interaction.user.display_name,
            )
            if first_track is None:
                await interaction.followup.send("No encontré coincidencias en SoundCloud para ese enlace de Spotify.")
                return
            title = getattr(first_track.extras, "display_title", None) or first_track.title
            if collection_name:
                extra_msg = f" *(cargando {pending_count} más en segundo plano)*" if pending_count else ""
                await interaction.followup.send(
                    f"🎧 Spotify **{collection_name}** → **{title}**{extra_msg}"
                )
            elif started:
                await interaction.followup.send(f"▶ Reproduciendo (Spotify → SoundCloud): **{title}**")
            else:
                pos = len(player.queue)
                await interaction.followup.send(f"➕ Añadida a la cola (#{pos}): **{title}**")
            return

        try:
            tracks = await bot.music.search(cancion)
        except Exception as exc:
            log.warning("Error buscando pista '%s': %s", cancion, exc)
            await interaction.followup.send("No pude buscar esa canción en SoundCloud (Lavalink).")
            return
        if not tracks:
            await interaction.followup.send("No encontré resultados en SoundCloud para esa búsqueda.")
            return
        track = tracks[0]
        started = await bot.music.enqueue_and_play(player, track, interaction.user.display_name)
        title = (getattr(track.extras, "display_title", None) if track.extras else None) or track.title
        if started:
            await interaction.followup.send(f"▶ Reproduciendo: **{title}**")
        else:
            pos = len(player.queue)
            await interaction.followup.send(f"➕ Añadida a la cola (#{pos}): **{title}**")

    @play_cmd.autocomplete("cancion")
    async def play_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        query = current.strip()
        if len(query) < 2 or query.startswith(("http", "spotify:")):
            return []

        if bot.spotify.configured:
            try:
                sp_tracks = await asyncio.wait_for(
                    bot.spotify.search_tracks(query, limit=5),
                    timeout=2.5,
                )
            except Exception as exc:
                log.warning("Autocomplete Spotify falló para '%s': %s", query, exc)
                sp_tracks = []
            if sp_tracks:
                choices: list[app_commands.Choice[str]] = []
                for tr in sp_tracks:
                    total_sec = tr.duration_ms // 1000
                    mins, secs = divmod(total_sec, 60)
                    dur = f"{mins}:{secs:02d}" if total_sec else ""
                    label = f"{tr.display_name} ({dur})" if dur else tr.display_name
                    if len(label) > 100:
                        label = label[:97] + "..."
                    value = tr.url if tr.url and len(tr.url) <= 100 else tr.search_query[:100]
                    choices.append(app_commands.Choice(name=label, value=value))
                return choices

        try:
            suggestions = await asyncio.wait_for(bot.music.search_suggestions(query, limit=5), timeout=2.5)
        except Exception as exc:
            log.warning("Autocomplete SoundCloud falló para '%s': %s", query, exc)
            return []
        return [app_commands.Choice(name=label, value=url) for label, url in suggestions]

    @bot.tree.command(name="megusta", description="Reproduce tus canciones de Me Gusta de Spotify vía SoundCloud.")
    @app_commands.describe(
        aleatorio="Mezclar el orden de tus Me Gusta (por defecto True)",
        cantidad="Cuántas canciones cargar (1 a 50, por defecto 25)",
    )
    async def liked_cmd(
        interaction: discord.Interaction,
        aleatorio: bool = True,
        cantidad: app_commands.Range[int, 1, 50] = 25,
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
        await interaction.response.defer()
        player = await bot.music.ensure_player(interaction)
        if player is None:
            await interaction.followup.send("Primero entra a un canal de voz para poder unirme.")
            return
        try:
            tracks = await bot.spotify.get_liked_tracks(limit=cantidad)
        except Exception as exc:
            log.warning("Error leyendo Me Gusta de Spotify: %s", exc)
            await interaction.followup.send("No pude leer tus Me Gusta desde Spotify.")
            return
        if not tracks:
            await interaction.followup.send("No encontré canciones en tus Me Gusta de Spotify.")
            return
        if aleatorio:
            random.shuffle(tracks)
        first_track, _, pending_count = await bot.music.enqueue_spotify_tracks(
            player,
            tracks,
            interaction.user.display_name,
        )
        if first_track is None:
            await interaction.followup.send("No encontré coincidencias en SoundCloud para tus Me Gusta.")
            return
        title = getattr(first_track.extras, "display_title", None) or first_track.title
        extra_msg = f" *(cargando {pending_count} más en segundo plano)*" if pending_count else ""
        await interaction.followup.send(f"💜 Tus Me Gusta → **{title}**{extra_msg}")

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
        await interaction.response.defer()
        try:
            playlists = await bot.spotify.get_user_playlists(limit=25)
        except Exception as exc:
            log.warning("Error listando playlists de Spotify: %s", exc)
            await interaction.followup.send("No pude listar tus playlists de Spotify.")
            return
        if not playlists:
            await interaction.followup.send("No encontré playlists en tu cuenta de Spotify.")
            return

        if not nombre:
            lines = ["**Tus playlists de Spotify:**"]
            for pl in playlists[:15]:
                lines.append(f"- **{pl.name}** ({pl.total} canciones)")
            lines.append("\nUsa `/playlists nombre:<playlist>` para reproducir una.")
            await interaction.followup.send("\n".join(lines))
            return

        selected = next(
            (pl for pl in playlists if pl.playlist_id == nombre or pl.name.lower() == nombre.lower()),
            None,
        )
        if selected is None:
            selected = next((pl for pl in playlists if nombre.lower() in pl.name.lower()), None)
        if selected is None:
            await interaction.followup.send(f"No encontré ninguna playlist que coincida con `{nombre}`.")
            return

        player = await bot.music.ensure_player(interaction)
        if player is None:
            await interaction.followup.send("Primero entra a un canal de voz para poder unirme.")
            return
        try:
            pl_name, tracks = await bot.spotify.get_playlist_tracks(selected.playlist_id, limit=40)
        except Exception as exc:
            log.warning("Error leyendo playlist '%s': %s", selected.name, exc)
            await interaction.followup.send("No pude leer las canciones de esa playlist.")
            return
        if not tracks:
            await interaction.followup.send(f"La playlist **{pl_name}** no tiene canciones reproducibles.")
            return
        if aleatorio:
            random.shuffle(tracks)
        first_track, _, pending_count = await bot.music.enqueue_spotify_tracks(
            player,
            tracks,
            interaction.user.display_name,
        )
        if first_track is None:
            await interaction.followup.send(f"No encontré coincidencias en SoundCloud para **{pl_name}**.")
            return
        title = getattr(first_track.extras, "display_title", None) or first_track.title
        extra_msg = f" *(cargando {pending_count} más en segundo plano)*" if pending_count else ""
        await interaction.followup.send(f"🎧 Playlist **{pl_name}** → **{title}**{extra_msg}")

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
        skipped = await bot.music.skip(interaction.guild)
        if skipped:
            await interaction.response.send_message("⏭ Saltando canción...")
        else:
            await interaction.response.send_message("No hay nada reproduciéndose ahora.", ephemeral=True)

    @bot.tree.command(name="stop", description="Detiene la música, limpia la cola y sale del canal de voz.")
    async def stop_cmd(interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        await bot.music.stop_and_disconnect(interaction.guild)
        await interaction.response.send_message("⏹ Música detenida y cola limpia.")

    @bot.tree.command(name="cola", description="Muestra la canción actual y la cola.")
    async def queue_cmd(interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Este comando solo funciona en servidores.", ephemeral=True)
            return
        player = bot.music.get_player(interaction.guild)
        if not player or (not player.current and player.queue.is_empty):
            await interaction.response.send_message("No hay música en cola.", ephemeral=True)
            return
        lines: list[str] = []
        if player.current:
            cur_title = (
                getattr(player.current.extras, "display_title", None)
                if player.current.extras
                else None
            ) or player.current.title
            lines.append(f"**Ahora:** {cur_title}")
        if not player.queue.is_empty:
            lines.append("**Siguiente:**")
            for idx, item in enumerate(list(player.queue)[:10], start=1):
                item_title = (
                    getattr(item.extras, "display_title", None)
                    if item.extras
                    else None
                ) or item.title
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
        bot.music.set_autoplay(interaction.guild.id, activo)
        texto = "activado (seguiré poniendo música relacionada en SoundCloud)" if activo else "desactivado"
        await interaction.response.send_message(f"📻 Autoplay **{texto}**.")

    return bot


def main() -> None:
    settings = Settings.from_env()
    bot = build_bot(settings)
    bot.run(settings.discord_token)


if __name__ == "__main__":
    main()

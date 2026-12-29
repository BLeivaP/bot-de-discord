# README_AI — Contexto técnico para agentes y clientes de IA

> **Propósito de este documento:** entregar a cualquier agente o asistente de código un mapa técnico exacto del repositorio, la cadena de audio, el sistema de IA/acciones, las políticas de seguridad y las decisiones ya tomadas.

---

## 1. Resumen ejecutivo (TL;DR)

- **Qué es:** Bot modular de Discord en Python 3.11+ que combina:
  1. **Música robusta:** `discord.py` + `wavelink` + `Lavalink 4.3.0` + `yt-dlp` (SoundCloud) + `LocalStreamProxy` (`FFmpeg → FLAC 48 kHz`) + `Spotify Web API` (metadatos, autocompletado combinado, biblioteca completa y sincronización de *Me Gusta* a playlist pública).
  2. **IA multimodal y gestión:** puente hacia Antigravity CLI (`agy`, Gemini) con respaldo local en **Ollama**, visión/envío/generación de imágenes, memoria social pasiva por servidor (0 tokens API), ráfagas multi-mensaje y acciones de moderación restringidas en código a `OWNER_ID`.
- **Punto de entrada:** `python -m src.bot` (`src/bot.py` → `main()` → `build_bot(Settings.from_env())`).
- **Servicios locales esperados:**
  1. **Lavalink 4.3.0** en `127.0.0.1:2333` (obligatorio para música).
  2. **LocalStreamProxy** (`aiohttp`, puerto efímero en `127.0.0.1`, gestionado por el bot).
  3. **LocalControlServer** (`aiohttp` en `127.0.0.1:8766`, autenticado con `.control_token`).
  4. **Ollama** en `127.0.0.1:11434` (opcional: `/chat`, memoria pasiva por servidor y fallback local).
  5. **Antigravity CLI (`agy`)** (opcional: `@bot`, MD privado, web, visión y Nano Banana).

---

## 2. Mapa rápido del repositorio

| Ruta | Símbolos principales | Responsabilidad |
| --- | --- | --- |
| `src/bot.py` | `AcriaBot`, `build_bot()`, `main()`, `_execute_owner_actions()`, `_download_message_images()` | Orquesta música, menciones `@bot`, MD privado persistente, adjuntos de imagen, acciones owner-only y todos los slash commands. |
| `src/config.py` | `Settings.from_env()` | Carga `.env` (`python-dotenv`), valida `DISCORD_TOKEN` y expone configuración inmutable. |
| `src/music/manager.py` | `MusicManager`, `MusicControlView`, `_score_entry()`, `_pick_stream_url()`, `search_suggestions()` | Cola lazy sin cortes, prefetch de 1 pista, panel interactivo FlaviBot en canal de voz, `Otra versión`, bloqueo de previews de 30 s, caché `scpick:`, autoplay infinito (4 niveles) y autodesconexión tras 60 s solo. |
| `src/music/stream_proxy.py` | `LocalStreamProxy` | Proxy HTTP local `FFmpeg → FLAC 48 kHz` con callback de refresco automático cuando una URL firmada de SoundCloud caduca (`403`). |
| `src/music/spotify_client.py` | `SpotifyClient`, `SpotifyTrack`, `SpotifyMirrorResult`, `sync_liked_to_playlist()` | Cliente `httpx` para Spotify Web API (App + OAuth2), búsqueda/autocompletado (`limit=10`), lectura completa de `/me/tracks` y sincronización a playlist pública (`/me/playlists`, `/playlists/{id}/items` con fallback a `/tracks`). |
| `src/music/spotify_auth.py` | `main()` | Flujo OAuth2 local (`127.0.0.1:8888/callback`) con scopes de lectura y escritura de playlists (`chmod 600` en `.spotify_token.json`). |
| `src/music/spotify_sync.py` | `main()` | Utilidad CLI (`python -m src.music.spotify_sync`) para sincronizar *Me Gusta* a una playlist pública espejo (`.spotify_mirror.json`). |
| `src/ai/bridge_client.py` | `AcriaBridgeClient`, `chat_agent()`, `owner_private_agent()`, `_find_safe_generated_image()` | Ejecuta `agy` en sandbox con políticas de dos capas, extrae bloques `acria_action` / `acria_messages` / `acria_image`, reintenta errores `503` de `image-generator` (3 intentos) y localiza imágenes generadas recursivamente en `brain/`. |
| `src/ai/gemini_images.py` | `GeminiImageClient` | Cliente REST async opcional para `generativelanguage.googleapis.com` (`GEMINI_API_KEY`); permanece inactivo si no hay clave configurada. |
| `src/ai/ollama_client.py` | `LocalLLMClient` | Cliente Ollama (`/api/chat`, `/api/tags`) protegido por `asyncio.Semaphore(1)`. |
| `src/ai/group_memory.py` | `GroupMemoryManager` | Aprendizaje social pasivo por `guild_id` usando Ollama local (0 tokens API), persistido en `memory/guild_<id>.json`. |
| `src/ai/directives.py` | `DirectiveStore` | Historial corto por canal y directivas privadas persistentes en `.directives.json`. |
| `src/control/server.py` | `LocalControlServer`, `load_or_create_control_token()` | API HTTP local en `127.0.0.1:8766` para consultar estado y enviar órdenes privadas desde terminal. |
| `src/control/cli.py` | `main()` | Interfaz de terminal (`python -m src.control.cli`) conectada al panel privado local. |
| `policies/public_locked.json` | Política `agy` pública | Bloquea lectura del filesystem local (`/home`, `/etc`, `/tmp`, `.`, etc.), escritura y comandos de shell. |
| `policies/owner_read.json` | Política `agy` propietario | Solo lectura local (bloqueando `.env`, tokens y `~/.ssh`), sin comandos destructivos. |

---

## 3. Cadena de audio y mejoras aplicadas

1. **Autocompletado combinado (`/play`):** consulta en paralelo `SpotifyClient.search_tracks(limit=10)` y `MusicManager.search_suggestions(limit=15)` (timeout 2.2 s, hasta 25 opciones: `🟢` Spotify + `🟠` SoundCloud). URLs de SoundCloud > 100 caracteres se resuelven mediante tokens `scpick:<hash>`.
2. **Cola *lazy* + prefetch + anti-caducidad:** `enqueue_spotify_tracks()` almacena metadatos en `deque` sin saturar SoundCloud, resuelve 1 pista por adelantado (`_prefetch_next`) y registra un `refresh_cb` en `LocalStreamProxy` para renovar URLs HLS firmadas si devuelven `403`.
3. **Panel sin spam:** `MusicControlView` se publica exclusivamente en el chat de texto del canal de voz (`discord.VoiceChannel`) y borra el panel anterior al avanzar de canción.
4. **Calidad actual y Fase 2 pendiente:**
   - **Fase 1 (completada):** prioridad HLS AAC 160 kbps → `FLAC 48 kHz` vía proxy local, `opusEncodingQuality: 10`, `resamplingQuality: HIGH`, filtro de previews de 30 s y cola estable.
   - **Fase 2 (opcional / futura):** integrar fuentes de mayor bitrate vía plugins de Lavalink v4 (ej. LavaSrc / Deezer) como alternativa a SoundCloud 128–160 kbps.

---

## 4. Seguridad y límites estrictos

- **Separación de políticas:** todas las menciones públicas `@bot` corren bajo `policies/public_locked.json`. Cuando un mensaje incluye imágenes adjuntas, estas se guardan en `/dev/shm/acria-discord-media` (máx. 3 por mensaje, <= 15 MB, máx. 40 archivos rotados) y se monta únicamente ese directorio con `--add-dir`, manteniendo el resto del equipo bloqueado.
- **Acciones de moderación y control:** aunque el modelo emita un bloque `acria_action`, `src/bot.py` solo parsea y ejecuta acciones (`send`, `nickname`, `timeout`, `voice_*`, `kick`, `ban`, `unban`, `add_role`, `remove_role`, `delete_messages`, `directive`, `sync_liked_playlist`) cuando `self.is_owner(author_id)` es verdadero.
- **Ráfagas multi-mensaje:** `acria_messages` se limita a 10 mensajes por turno para no administradores (sin límite práctico para `OWNER_ID`) con `AllowedMentions(users=True, everyone=False, roles=False)`.
- **Secretos:** nunca commitear `.env`, `.spotify_token.json`, `.spotify_mirror.json`, `.control_token`, `.directives.json`, `.owner_dm_session.json`, `memory/` ni `generated/`.

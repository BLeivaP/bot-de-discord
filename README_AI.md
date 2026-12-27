# README_AI — Contexto técnico para agentes y clientes de IA

> **Propósito de este documento:** ofrecer a cualquier agente o cliente de IA (Gemini, Claude, ChatGPT, asistentes de código, etc.) un resumen estructurado, preciso y directo de cómo funciona este repositorio, qué decisiones técnicas ya se tomaron y qué problemas siguen abiertos, sin tener que inspeccionar todo el código a ciegas.

---

## 1. Resumen ejecutivo (TL;DR)

- **Qué es:** Bot de Discord en Python 3.11+ enfocado en **reproducción de música** (`discord.py` + `wavelink` + `Lavalink 4.3.0` + `yt-dlp` + `FFmpeg` + `Spotify Web API`), con un **módulo opcional de IA** (`Ollama` local + adaptador HTTP `/acria`).
- **Punto de entrada:** `python -m src.bot` (`src/bot.py` → `main()` → `build_bot(Settings.from_env())`).
- **Servicios locales esperados en ejecución:**
  1. **Lavalink 4.3.0** escuchando en `127.0.0.1:2333` (obligatorio para música).
  2. **LocalStreamProxy** (`aiohttp`, puerto efímero en `127.0.0.1`, arrancado automáticamente por el bot).
  3. **Ollama** en `127.0.0.1:11434` (opcional, solo para `/chat` y menciones `@bot`).
- **Estado actual:** Funcional extremo a extremo (búsqueda, autocompletado, Spotify → SoundCloud, playlists, Me Gusta, cola, autoplay y chat local). **Problema abierto principal:** investigación de **calidad de audio / distorsión percibida** (ver Sección 6).

---

## 2. Mapa rápido del repositorio

| Ruta | Símbolos principales | Responsabilidad |
| --- | --- | --- |
| `src/bot.py` | `DiscordMusicBot`, `build_bot()`, `main()` | Inicializa clientes, conecta nodo Lavalink, registra eventos Wavelink (`on_wavelink_track_start`, `on_wavelink_track_end`), menciones `@bot` y todos los slash commands. |
| `src/config.py` | `Settings.from_env()` | Carga `.env` (`python-dotenv`), valida `DISCORD_TOKEN` y expone configuración inmutable (`dataclass(frozen=True, slots=True)`). |
| `src/music/manager.py` | `MusicManager`, `_score_entry()`, `_pick_stream_url()`, `_ytdlp_search_soundcloud_flat()`, `_ytdlp_extract_soundcloud_stream()` | Núcleo de música: búsqueda y ranking en SoundCloud vía `yt-dlp`, selección de formato de stream, envío a Lavalink (directo o vía proxy), encolado en segundo plano desde Spotify y lógica de autoplay. |
| `src/music/stream_proxy.py` | `LocalStreamProxy` | Servidor HTTP local (`aiohttp`) en `127.0.0.1:<puerto_efímero>`. Recibe peticiones `GET/HEAD /stream/{token}.flac` desde Lavalink y hace streaming por pipe de `ffmpeg` decodificando la fuente HLS/AAC a FLAC 48 kHz estéreo sin pérdida. |
| `src/music/spotify_client.py` | `SpotifyClient`, `SpotifyTrack`, `SpotifyPlaylist` | Cliente `httpx` para Spotify Web API. Usa `client_credentials` para búsqueda/autocompletado y links públicos, y `refresh_token` OAuth2 (`.spotify_token.json`) para `/me/playlists` y `/me/tracks`. |
| `src/music/spotify_auth.py` | `main()` | Utilidad CLI (`python -m src.music.spotify_auth`) que levanta un servidor HTTP temporal en `127.0.0.1:8888/callback` para el flujo OAuth2 Authorization Code y guarda `.spotify_token.json` con `chmod 600`. |
| `src/ai/ollama_client.py` | `LocalLLMClient` | Cliente HTTP hacia Ollama (`/api/chat`, `/api/tags`) con `deque` de historial corto por `channel_id`. En `bot.py` se protege con `asyncio.Semaphore(1)`. |
| `src/ai/bridge_client.py` | `AcriaBridgeClient` | Adaptador HTTP `POST /v1/ask` con Bearer token opcional para el comando `/acria` (restringido a `OWNER_ID`). |
| `config/lavalink/application.yml` | Config Spring/Lavalink | Puerto `2333`, `youtube: false`, `soundcloud: true`, `http: true`, `opusEncodingQuality: 10`, `resamplingQuality: HIGH`, `bufferDurationMs: 400`, `frameBufferDurationMs: 5000`. |
| `scripts/*.sh` | `setup-lavalink.sh`, `run-lavalink.sh`, `run.sh` | Descarga de `Lavalink.jar` v4.3.0 y arranque rápido del servidor y del bot. |

---

## 3. Flujo completo de la cadena de audio (Audio Pipeline)

Esta es la ruta exacta que sigue una canción desde que el usuario ejecuta `/play`, `/playlists` o `/megusta`:

1. **Autocompletado (`/play`):**
   - Si `SpotifyClient.configured` es verdadero, consulta `GET /v1/search?type=track` (caché en memoria de 60 s, timeout 2.5 s) y devuelve `SpotifyTrack.url` como valor de la opción.
   - Si Spotify no está configurado o falla, hace fallback a `MusicManager.search_suggestions()` sobre SoundCloud (`yt-dlp` flat search, caché 30 s).
2. **Resolución de entrada:**
   - **Link de Spotify (`track`/`album`/`playlist`):** `SpotifyClient.resolve_url()` obtiene metadatos (`title`, `artists`, `duration_ms`). `MusicManager.enqueue_spotify_tracks()` resuelve la primera pista inmediatamente y encola el resto en una tarea asyncio en segundo plano (`_bg_tasks[guild_id]`, con `sleep(0.2)` entre pistas).
   - **Búsqueda de texto o URL de SoundCloud:** `MusicManager.search()` ejecuta `yt-dlp` (`scsearch8:<query>`) en un hilo (`asyncio.to_thread`).
3. **Scoring anti-ruido (`_score_entry` en `src/music/manager.py`):**
   - Penaliza `-60` si la duración es `< 45 s` (previews de 30 s de SoundCloud Go+), salvo que `expected_duration_ms <= 55 s`.
   - Penaliza `-18` por cada término no solicitado en `_NOISE_KEYWORDS` (`remix`, `cover`, `slowed`, `sped up`, `nightcore`, `8d`, `karaoke`, `instrumental`, `acapella`, `mashup`, `reverb`, `live`, `acoustic`).
   - Premia coincidencia léxica (`+30` máx.) y cercanía de duración respecto a Spotify (`+25` si `<= 10 s`, `+12` si `<= 25 s`, `-15` si `> 90 s`).
4. **Selección de formato (`_pick_stream_url` en `src/music/manager.py`):**
   - Prioridad 70: HTTP directo `ogg`/`opus` (`needs_transcode=False`).
   - Prioridad 65: HTTP directo `mp3` con `abr >= 160` (`needs_transcode=False`).
   - Prioridad 60: HLS `aac` con `abr >= 128` o `160` (`needs_transcode=True` → proxy FLAC).
   - Prioridad 50/40: HTTP directo `mp3` 128k u otros HTTP (`needs_transcode=False`).
   - Prioridad 30/25/20: otros HLS (`needs_transcode=True` → proxy FLAC).
5. **Transcodificación opcional (`src/music/stream_proxy.py`):**
   - Si `needs_transcode=True`, `LocalStreamProxy.register(stream_url)` devuelve `http://127.0.0.1:<puerto>/stream/<token>.flac` (TTL 3600 s).
   - Al solicitarlo Lavalink, `LocalStreamProxy` ejecuta:
     ```text
     ffmpeg -hide_banner -loglevel error -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 2 \
       -i <source_url> -vn -ar 48000 -ac 2 -c:a flac -compression_level 0 -f flac pipe:1
     ```
6. **Codificación y envío a Discord (`Lavalink 4.3.0` + `Wavelink`):**
   - Lavalink recibe el stream HTTP/FLAC, lo re-muestrea/codifica a Opus (`opusEncodingQuality: 10`, `resamplingQuality: HIGH`) y lo transmite por UDP al canal de voz de Discord.
7. **Autoplay (`MusicManager.handle_track_end`):**
   - `player.autoplay` se fija en `wavelink.AutoPlayMode.partial` (avanza cola interna sin consultar recomendaciones de YouTube).
   - Al terminar la cola, `_pick_autoplay_track()` busca pistas relacionadas por artista/título en SoundCloud evitando duplicados de `_history[guild_id]` (últimas 30 pistas), con respaldo a una canción aleatoria de Spotify *Me Gusta* si la cuenta está vinculada. Se corta automáticamente tras 3 `load_failed` consecutivos.

---

## 4. Decisiones técnicas ya tomadas (contexto histórico)

Antes de sugerir cambios, ten en cuenta por qué el diseño actual es así:

1. **YouTube desactivado por defecto:** `youtube-plugin` sufrió bloqueos por login/IP (`This video requires login`). El autor optó por evitar depender de una cuenta principal de YouTube. El bloque del plugin quedó comentado en `config/lavalink/application.yml` por si un usuario desea reactivarlo con cuenta secundaria/proxies.
2. **Spotify solo para metadatos:** La API oficial de Spotify no entrega streams de audio (DRM). Por eso Spotify se usa para catálogo, autocompletado, playlists y *Me Gusta*, y SoundCloud actúa como proveedor de audio.
3. **Búsqueda de SoundCloud vía `yt-dlp` en lugar de Lavalink nativo:** En pruebas previas con Lavaplayer/Lavalink se produjeron saltos en cadena (`load_failed`) al resolver formatos HLS/AAC de SoundCloud. Extraer con `yt-dlp` y entregar HTTP directo o FLAC vía `LocalStreamProxy` resolvió la estabilidad de reproducción.
4. **Concurrencia del LLM local:** `bot._local_lock = asyncio.Semaphore(1)` evita que múltiples consultas simultáneas a Ollama saturen la CPU en equipos modestos.

---

## 5. Variables de entorno y seguridad

- Nunca incluir ni exponer `.env` ni `.spotify_token.json` en commits, logs ni respuestas.
- El bot lee toda su configuración en `src/config.py` (`Settings.from_env()`).
- El único requisito estricto para arrancar el proceso Python es `DISCORD_TOKEN`. Lavalink debe estar activo en `LAVALINK_URI` con `LAVALINK_PASSWORD` coincidente con `lavalink/application.yml`.
- Spotify, Ollama y el puente `/acria` degradan limpiamente si sus variables están vacías.

---

## 6. Problema abierto prioritario: Calidad de audio / distorsión

Este es el principal problema que el autor desea investigar y mejorar (con ayuda de humanos o agentes de IA):

### Síntoma reportado
- El audio reproducido en el canal de voz de Discord presenta **distorsión/ruido perceptible** y menor fidelidad de la esperada, en prácticamente todas las canciones probadas.

### Qué ya se hizo en código y configuración
- Se priorizó HLS AAC 160 kbps sobre MP3 128 kbps en `_pick_stream_url()`.
- Se cambió el proxy local de salida con pérdida a **FLAC sin pérdida 48 kHz estéreo** (`compression_level 0`) en `src/music/stream_proxy.py` para evitar doble compresión antes de Opus.
- En `config/lavalink/application.yml` se configuró `opusEncodingQuality: 10` y `resamplingQuality: HIGH`.

### Evidencia recopilada en pruebas manuales
- El autor probó **3 salidas de audio distintas** en PC y también el **altavoz del celular**.
- Subió el bitrate del canal de voz de Discord (mejora mínima).
- Probó **FlaviBot** en otro canal de Discord y reportó una degradación parecida en ese mismo entorno.

### Líneas concretas de diagnóstico y mejora sugeridas para agentes IA
Si un usuario te pide diagnosticar o mejorar la calidad de audio de este repo, considera estas rutas de trabajo concretas:

1. **Prueba A/B de aislamiento del pipeline (`LocalStreamProxy`):**
   - Añadir un flag de depuración opcional que guarde a disco los primeros 15 s del stream FLAC que produce `ffmpeg` (o registrar qué `format_id`, `abr`, `acodec` y `protocol` eligió `_pick_stream_url()`).
   - Esto separa inmediatamente si la distorsión viene de **SoundCloud / FFmpeg** o de **Lavalink / Discord / red UDP**.
2. **Ganancia, clipping y headroom en Lavalink/FFmpeg:**
   - Investigar si el volumen por defecto (`100` en Lavalink) o pistas muy comprimidas (*loudness war*) producen clipping al pasar por el codificador Opus de Discord; evaluar pruebas con `player.set_volume(70..85)` o filtro de headroom/normalización (`-af "volume=-2dB"` o `alimiter`) en `stream_proxy.py`.
3. **Buffering y formato hacia Lavalink:**
   - Evaluar `bufferDurationMs` / `frameBufferDurationMs` en `application.yml`, verificar si el contenedor FLAC por `pipe:1` sin duración conocida genera jitter/re-buffering en Lavaplayer, y comparar contra `ogg/opus` (`-c:a libopus -b:a 160k -vbr on -application audio -f ogg`) o WAV/PCM.
4. **Fuentes de audio alternativas (mayor bitrate / mejor catálogo):**
   - Explorar fuentes o plugins de Lavalink v4 (ej. LavaSrc con mirrors configurables, Bandcamp, etc.) como capa adicional en `MusicManager` manteniendo la abstracción limpia.

---

## 7. Puntos de extensión recomendados

- **Añadir un nuevo comando slash:** `build_bot()` en `src/bot.py` (o refactorizar a `discord.ext.commands.Cog` si el número de comandos crece).
- **Añadir un nuevo proveedor de audio:** encapsular el extractor en `src/music/` y enchufarlo en `MusicManager.search()` (`src/music/manager.py`).
- **Añadir tests unitarios:** funciones puras listas para testear sin red ni Discord: `_score_entry()`, `_pick_stream_url()`, `_normalize_text()`, `_format_duration_ms()`, `_chunk_text()` y `SpotifyClient.parse_url()`.
- **Observabilidad:** añadir logging estructurado del formato elegido en `_pick_stream_url()` (`format_id`, `ext`, `abr`, `needs_transcode`) facilitaría mucho depurar calidad y fallos de carga.

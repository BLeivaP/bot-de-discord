# Bot de Música de Discord

Bot modular de Discord en Python centrado en **reproducción de música con Lavalink + SoundCloud + Spotify Web API**, con soporte opcional de **chat IA local con Ollama** (sin costo de tokens) y un adaptador HTTP opcional para conectar un agente externo.

> 🤖 **¿Usas un agente o cliente de IA (como Gemini) para analizar este repositorio?**
> Lee primero [**`README_AI.md`**](./README_AI.md): contiene un mapa técnico compacto de archivos, la cadena completa de audio, las decisiones ya tomadas y el estado exacto de los problemas abiertos para proponer mejoras rápidamente.

---

## Características principales

- **Reproducción de música estable sin depender de YouTube:** usa **Lavalink 4.3.0** (`wavelink`) junto a extracción de **SoundCloud vía `yt-dlp`** con filtrado inteligente (penaliza remixes, covers, versiones *slowed/nightcore* y previews de 30 s).
- **Proxy local de audio (`FFmpeg → FLAC 48 kHz`):** cuando SoundCloud entrega streams HLS/AAC que Lavalink no reproduce directamente, un servidor `aiohttp` en `127.0.0.1` los transcodifica al vuelo sin pérdida hacia Lavalink.
- **Integración con Spotify Web API (opcional):**
  - Autocompletado instantáneo al escribir `/play`.
  - Soporte para links de canciones, álbumes y playlists de Spotify (Spotify aporta los metadatos y el bot resuelve el audio en SoundCloud).
  - Vinculación OAuth2 local para reproducir tus `/playlists` privadas y tus `/megusta`.
- **Autoplay automático:** continúa reproduciendo pistas relacionadas al terminar la cola (con respaldo a tus *Me Gusta* de Spotify si está vinculado).
- **Módulo de IA opcional:**
  - `/chat` y menciones `@bot` conectados a un modelo local en **Ollama** (0 tokens de API, con semáforo para no saturar CPU).
  - `/acria` como adaptador HTTP restringido al propietario (`OWNER_ID`) para puentes externos.

---

## Cómo funciona (arquitectura)

```mermaid
flowchart LR
    U["Usuario en Discord"] --> B["src/bot.py (discord.py)"]
    B --> M["src/music/manager.py (MusicManager)"]
    B --> O["src/ai/ollama_client.py (Opcional)"]

    M --> SP["src/music/spotify_client.py (Metadatos / Autocompletado)"]
    M --> YT["yt-dlp (Búsqueda y streams SoundCloud)"]
    YT -->|"Stream HTTP directo"| LL["Lavalink 4.3.0 (:2333)"]
    YT -->|"Stream HLS/AAC"| PX["src/music/stream_proxy.py (FFmpeg -> FLAC 48 kHz)"]
    PX --> LL
    LL -->|"Opus / UDP"| VC["Canal de voz de Discord"]
```

---

## Estructura del repositorio

```text
bot-de-discord/
├── README.md                              # Guía general para personas (este archivo)
├── README_AI.md                           # Resumen técnico para agentes/clientes de IA
├── LICENSE                                # Licencia MIT
├── .env.example                           # Plantilla de variables de entorno (sin secretos)
├── .gitignore                             # Excluye .env, tokens, .venv y binarios .jar
├── requirements.txt                       # Dependencias de Python
├── config/
│   ├── lavalink/
│   │   └── application.yml                # Configuración base de Lavalink 4.3.0
│   └── systemd/
│       ├── lavalink.service.example       # Plantilla opcional systemd para Lavalink
│       └── bot-de-discord.service.example # Plantilla opcional systemd para el bot
├── scripts/
│   ├── setup-lavalink.sh                  # Descarga Lavalink 4.3.0 y copia application.yml
│   ├── run-lavalink.sh                    # Inicia el servidor Lavalink
│   └── run.sh                             # Inicia el bot de Discord
└── src/
    ├── bot.py                             # Punto de entrada y definición de slash commands
    ├── config.py                          # Carga y validación de .env
    ├── music/
    │   ├── manager.py                     # Cola, ranking SoundCloud, Spotify->SC y autoplay
    │   ├── stream_proxy.py                # Proxy HTTP local FFmpeg -> FLAC 48 kHz
    │   ├── spotify_client.py              # Cliente Spotify Web API (App + OAuth2)
    │   └── spotify_auth.py                # Asistente CLI para vincular cuenta de Spotify
    └── ai/
        ├── ollama_client.py               # Cliente Ollama con memoria corta por canal
        └── bridge_client.py               # Adaptador HTTP opcional para /acria
```

---

## Requisitos previos

- **Python 3.11+**
- **Java 17+** (requerido por Lavalink 4.3.0; ej. `openjdk-17` o `jre-openjdk`)
- **FFmpeg** instalado y disponible en el `PATH` (requerido por `LocalStreamProxy`)
- *(Opcional)* **Ollama** si deseas usar `/chat` y menciones `@bot`

---

## Instalación rápida

### 1. Clonar y crear entorno virtual

```bash
git clone https://github.com/BLeivaP/bot-de-discord.git
cd bot-de-discord
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Configurar variables de entorno

```bash
cp .env.example .env
```

Edita `.env` y completa al menos:
- `DISCORD_TOKEN`: token de tu bot desde el [Discord Developer Portal](https://discord.com/developers/applications).
- `OWNER_ID`: tu User ID de Discord (opcional; solo necesario para `/acria`).
- `DEV_GUILD_ID`: ID de tu servidor de pruebas para sincronizar los comandos `/` al instante.

> **Importante en el Discord Developer Portal:**
> - En **Bot → Privileged Gateway Intents**, activa **Message Content Intent** (necesario para menciones `@bot`).
> - Al invitar el bot al servidor (OAuth2 → URL Generator), marca los scopes `bot` y `applications.commands`, y los permisos: `View Channels`, `Send Messages`, `Connect` y `Speak`.

### 3. Descargar y configurar Lavalink

```bash
./scripts/setup-lavalink.sh
```

Este script descarga `Lavalink.jar` (`4.3.0`) en `lavalink/` y copia `config/lavalink/application.yml` a `lavalink/application.yml`. Asegúrate de que `LAVALINK_PASSWORD` en `.env` coincida con `lavalink.server.password` en `lavalink/application.yml`.

### 4. Ejecutar el bot

Abre **dos terminales**:

- **Terminal 1 (Lavalink):**
  ```bash
  ./scripts/run-lavalink.sh
  ```
  Espera hasta ver `Lavalink is ready to accept connections` en el puerto `2333`.

- **Terminal 2 (Bot):**
  ```bash
  ./scripts/run.sh
  ```

*(En Linux también puedes usar las plantillas en `config/systemd/` para ejecutarlos como servicios de usuario en segundo plano.)*

---

## Conectar Spotify (opcional)

1. Crea una aplicación en el [Spotify Developer Dashboard](https://developer.spotify.com/dashboard).
2. En **Redirect URIs**, agrega `http://127.0.0.1:8888/callback`.
3. Copia `Client ID` y `Client Secret` en tu `.env` (`SPOTIFY_CLIENT_ID` y `SPOTIFY_CLIENT_SECRET`).
   - Solo con eso ya funcionan el **autocompletado de `/play`** y los **links públicos de Spotify**.
4. Para habilitar tus `/playlists` y `/megusta`, vincula tu cuenta una sola vez:
   ```bash
   .venv/bin/python -m src.music.spotify_auth
   ```
   Se abrirá el navegador para autorizar lectura de biblioteca/playlists y guardará el token localmente en `.spotify_token.json` (con permisos `600`, ignorado por Git).

---

## Comandos disponibles

### Música
| Comando | Descripción |
| --- | --- |
| `/play <cancion>` | Busca con autocompletado y reproduce desde SoundCloud o un link de Spotify. |
| `/playlists [nombre] [aleatorio]` | Lista o reproduce una de tus playlists de Spotify. |
| `/megusta [aleatorio] [cantidad]` | Reproduce canciones de tus *Me Gusta* de Spotify (1–50). |
| `/cola` | Muestra la pista actual, las siguientes 10 y el estado del autoplay. |
| `/skip` | Salta a la siguiente pista (o dispara el autoplay). |
| `/stop` | Detiene la música, limpia la cola y desconecta del canal de voz. |
| `/autoplay <True\|False>` | Activa o desactiva la reproducción automática relacionada. |

### Utilidades e IA (opcional)
| Comando | Descripción |
| --- | --- |
| `/estado` | Muestra salud de música/Spotify, Ollama, puente externo y latencia. |
| `/ping` | Latencia del bot con Discord. |
| `/chat <mensaje>` o `@bot` | Consulta al modelo local en Ollama. |
| `/limpiar` | Reinicia la memoria corta del canal en Ollama. |
| `/acria <mensaje>` | Envía una consulta al puente HTTP externo (solo `OWNER_ID`). |

---

## Problemas conocidos y mejoras abiertas (¡aportes bienvenidos!)

Este repositorio también sirve como base abierta para experimentar y recibir ideas de mejora:

1. **Calidad de audio / distorsión percibida (en investigación):**
   - Actualmente los streams HLS/AAC de SoundCloud pasan por `FFmpeg → FLAC 48 kHz` (`src/music/stream_proxy.py`) y luego por Lavalink (`opusEncodingQuality: 10`, `resamplingQuality: HIGH`).
   - Aun así, en pruebas reales se ha notado distorsión/ruido ocasional (incluso comparando con otros bots como FlaviBot en el mismo entorno de red/Discord).
   - Se agradecen PRs o ideas para instrumentar capturas de diagnóstico, ajustar normalización/headroom de volumen, optimizar el pipeline FFmpeg/Lavalink o añadir fuentes alternativas de mayor calidad.
2. **Cobertura de catálogo:**
   - YouTube está desactivado por defecto en `config/lavalink/application.yml` para evitar bloqueos por IP/login. Se pueden explorar plugins adicionales de Lavalink v4 o estrategias de fallback.

---

## Seguridad

Los archivos con credenciales locales (`.env`, `.spotify_token.json`) y los binarios/logs de Lavalink están excluidos mediante `.gitignore` y **nunca** deben subirse a GitHub.

## Licencia

Distribuido bajo licencia [MIT](./LICENSE).

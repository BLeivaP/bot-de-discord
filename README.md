# Bot de Discord Modular (Música + IA Multimodal + Control Privado)

Bot modular de Discord en Python con **reproducción de música estable** (Lavalink + SoundCloud + Spotify Web API), **IA multimodal unificada** (Gemini vía Antigravity CLI + respaldo y memoria local con Ollama), **visión y envío de imágenes**, **moderación en lenguaje natural para el administrador** y **panel privado local**.

> 🤖 **¿Usas un agente o cliente de IA para analizar este repositorio?**
> Lee primero [**`README_AI.md`**](./README_AI.md): contiene el mapa técnico compacto de módulos, el pipeline de audio, las políticas de seguridad en dos capas y los puntos de extensión.

---

## Características principales

### Música y experiencia en canal de voz
- **Motor estable sin depender de YouTube:** usa **Lavalink 4.3.0** (`wavelink`) junto a extracción de **SoundCloud vía `yt-dlp`**, cola *lazy* con prefetch de 1 pista, auto-renovación de URLs expiradas (`403`) y bloqueo de previews de 30 s de SoundCloud Go+.
- **Proxy local `FFmpeg → FLAC 48 kHz`:** transcodifica al vuelo streams HLS/AAC sin doble compresión con pérdida hacia Lavalink (`src/music/stream_proxy.py`).
- **Panel interactivo estilo FlaviBot (cero spam en `#general`):** tarjeta con botones **Pausa/Reanudar, Skip, Stop, Otra versión, Cola y Autoplay**, publicada solo en el chat de texto del canal de voz activo (borrando la tarjeta anterior al cambiar de canción). Los comandos `/` ejecutados fuera del chat de voz responden de forma efímera.
- **Autocompletado `/play` de hasta 25 sugerencias:** consulta en paralelo **Spotify (hasta 10, `🟢`)** y **SoundCloud directo (hasta 15, `🟠`)**, con caché `scpick:` para URLs largas de SoundCloud.
- **Spotify Web API completo:** links de canciones/álbumes/playlists, `/playlists` y `/megusta` sin límite artificial de 24 pistas, autoplay infinito en 4 niveles, desconexión automática tras 60 s solo en voz, y **espejo de *Tus Me Gusta* a una playlist pública compartible** (`/megusta_playlist` y CLI `python -m src.music.spotify_sync`).

### IA, imágenes, memoria social y administración
- **Menciones `@bot` unificadas con Gemini (Antigravity CLI) + respaldo Ollama:** conversación natural, búsqueda web y generación/edición de imágenes (con reintento automático ante errores temporales `503` y soporte opcional para `GEMINI_API_KEY` directa).
- **Ver y enviar imágenes en chat:** descarga imágenes adjuntas de Discord (incluyendo mensajes respondidos) a un directorio aislado en RAM (`/dev/shm/acria-discord-media`) para analizarlas, editarlas o reenviarlas a cualquier canal.
- **Memoria pasiva por servidor (0 tokens de API):** `src/ai/group_memory.py` aprende gradualmente apodos, bromas internas y tono de cada servidor usando Ollama local en `memory/guild_<id>.json` (aislado por servidor).
- **Ráfagas multi-mensaje en lenguaje natural:** permite enviar varios mensajes seguidos (ej. etiquetar varias veces a alguien o chistes por partes) con tope de 10 mensajes para usuarios y sin tope para `OWNER_ID`, bloqueando `@everyone`/`@here`.
- **Acciones de servidor y moderación (`OWNER_ID` exclusivo):** cambiar apodos, desconectar/mover/silenciar/ensordecer en voz, `timeout`, `kick`, `ban`/`unban`, roles y borrado de mensajes desde `@bot` o desde MD privado.
- **Seguridad en dos capas (`policies/`):**
  - `policies/public_locked.json`: bloquea lectura del sistema/archivos locales y comandos de terminal para chats públicos en servidores.
  - `policies/owner_read.json`: habilita lectura controlada y acciones de Discord exclusivamente para `OWNER_ID` en MD privado o mediante la CLI local (`src/control/cli.py`).

---

## Arquitectura

```mermaid
flowchart LR
    U["Discord (Servidores + MD)"] --> B["src/bot.py (discord.py)"]
    B --> M["src/music/manager.py"]
    B --> AI["src/ai/bridge_client.py (Gemini / agy)"]
    B --> OL["src/ai/ollama_client.py + group_memory.py"]
    B --> CTL["src/control/server.py (:8766)"]

    M --> SP["src/music/spotify_client.py"]
    M --> YT["yt-dlp (SoundCloud)"]
    YT -->|"HTTP directo"| LL["Lavalink 4.3.0 (:2333)"]
    YT -->|"HLS / AAC"| PX["src/music/stream_proxy.py (FLAC 48 kHz)"]
    PX --> LL
    LL -->|"Opus / UDP"| VC["Canal de voz"]
```

---

## Estructura del repositorio

```text
bot-de-discord/
├── README.md                              # Guía general para personas
├── README_AI.md                           # Contexto técnico compacto para agentes IA
├── LICENSE                                # Licencia MIT
├── .env.example                           # Plantilla de variables de entorno (sin secretos)
├── .gitignore                             # Excluye .env, tokens, estado local, .venv y .jar
├── requirements.txt                       # Dependencias de Python
├── policies/
│   ├── public_locked.json                 # Política estricta para servidores públicos
│   └── owner_read.json                    # Política de solo lectura local para OWNER_ID
├── config/
│   ├── lavalink/application.yml           # Configuración base de Lavalink 4.3.0
│   └── systemd/                           # Plantillas opcionales de servicios systemd
├── scripts/
│   ├── setup-lavalink.sh                  # Descarga Lavalink 4.3.0 y copia application.yml
│   ├── run-lavalink.sh                    # Inicia Lavalink
│   └── run.sh                             # Inicia el bot de Discord
└── src/
    ├── bot.py                             # Punto de entrada, eventos, MD privado y slash commands
    ├── config.py                          # Carga y validación de .env
    ├── music/
    │   ├── manager.py                     # Cola lazy, prefetch, panel interactivo y autoplay
    │   ├── stream_proxy.py                # Proxy HTTP local FFmpeg -> FLAC 48 kHz + refresh 403
    │   ├── spotify_client.py              # Cliente Spotify Web API (App + OAuth2 + espejo Me Gusta)
    │   ├── spotify_auth.py                # Asistente OAuth2 local para vincular Spotify
    │   └── spotify_sync.py                # CLI para sincronizar Me Gusta a playlist pública
    ├── ai/
    │   ├── bridge_client.py               # Puente Antigravity/Gemini (chat, visión, imágenes, acciones)
    │   ├── gemini_images.py               # Cliente opcional directo para Gemini Image API
    │   ├── ollama_client.py               # Cliente local Ollama
    │   ├── group_memory.py                # Aprendizaje pasivo por servidor (Ollama local)
    │   └── directives.py                  # Historial corto por canal y directivas privadas
    └── control/
        ├── server.py                      # API HTTP local autenticada (127.0.0.1:8766)
        └── cli.py                         # Cliente interactivo de terminal para control privado
```

---

## Requisitos previos

- **Python 3.11+**
- **Java 17+** (para Lavalink 4.3.0)
- **FFmpeg** disponible en el `PATH`
- *(Opcional)* **Ollama** para `/chat` y memoria pasiva por servidor
- *(Opcional)* **Antigravity CLI (`agy`)** para menciones `@bot` con Gemini, búsqueda web e imágenes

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

Completa al menos `DISCORD_TOKEN` (y `OWNER_ID` para habilitar funciones de administrador).

> **Permisos recomendados en el Discord Developer Portal:**
> - **Privileged Gateway Intents:** activa **Message Content Intent**.
> - **OAuth2 Scopes:** `bot` y `applications.commands`.
> - **Permisos de servidor:** `View Channels`, `Send Messages`, `Embed Links`, `Attach Files`, `Read Message History`, `Connect`, `Speak` (y permisos de moderación/voz si quieres usar las acciones de administrador).

### 3. Configurar Lavalink y arrancar

```bash
./scripts/setup-lavalink.sh
./scripts/run-lavalink.sh
# En otra terminal:
./scripts/run.sh
```

### 4. Vincular Spotify (opcional)

```bash
.venv/bin/python -m src.music.spotify_auth
# Para crear/actualizar tu playlist pública espejo de Me Gusta desde terminal:
.venv/bin/python -m src.music.spotify_sync
```

### 5. Control privado desde terminal (opcional)

```bash
.venv/bin/python -m src.control.cli
```

---

## Comandos principales

| Comando | Descripción |
| --- | --- |
| `/play <canción o link>` | Busca con hasta 25 sugerencias (`🟢` Spotify + `🟠` SoundCloud) o reproduce links de Spotify/SoundCloud. |
| `/megusta` | Reproduce toda tu biblioteca de *Me Gusta* de Spotify (orden aleatorio por defecto). |
| `/playlists [nombre]` | Lista o reproduce tus playlists de Spotify. |
| `/megusta_playlist` | *(Solo `OWNER_ID`)* Sincroniza tus *Me Gusta* a una playlist pública compartible de Spotify. |
| `/cola`, `/skip`, `/stop`, `/autoplay` | Control de cola y reproducción (también disponibles con botones en la tarjeta del canal de voz). |
| `@Bot <mensaje/imagen>` | Charla natural con IA, búsqueda web, visión/edición/generación de imágenes y multi-mensaje. |
| `/chat`, `/buscar`, `/imaginar`, `/estado` | Comandos directos para Ollama, búsqueda web, generación de imágenes y diagnóstico del bot. |
| `/memoria ver\|aprender\|borrar` | Consulta o gestiona la memoria aprendida de cada servidor. |
| `/acria` / MD privado | Canal privado exclusivo de `OWNER_ID` con acceso de solo lectura y acciones sobre canales/usuarios. |

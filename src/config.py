from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _parse_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"La variable de entorno {name} debe ser un entero válido.") from exc


def _parse_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "si", "sí", "on"}


@dataclass(frozen=True, slots=True)
class Settings:
    discord_token: str
    owner_id: int
    dev_guild_id: int | None
    ollama_url: str
    ollama_model: str
    ollama_timeout: float
    ollama_keep_alive: str
    ollama_num_ctx: int
    max_history_messages: int
    acria_bridge_url: str
    acria_bridge_token: str
    agy_enabled: bool
    agy_bin: str
    agy_default_effort: str
    agy_timeout: float
    gemini_api_key: str
    gemini_image_model: str
    public_search_enabled: bool
    public_imagine_enabled: bool
    public_cooldown_sec: float
    control_host: str
    control_port: int
    control_token: str
    lavalink_uri: str
    lavalink_password: str
    spotify_client_id: str
    spotify_client_secret: str
    spotify_redirect_uri: str
    spotify_token_path: str

    @classmethod
    def from_env(cls) -> Settings:
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if not token or token == "pon_tu_token_aqui":
            raise ValueError("Falta DISCORD_TOKEN en .env.")

        dev_guild_raw = os.getenv("DEV_GUILD_ID", "").strip()
        dev_guild_id = int(dev_guild_raw) if dev_guild_raw.isdigit() else None

        effort = os.getenv("AGY_DEFAULT_EFFORT", "medium").strip().lower()
        if effort not in {"low", "medium", "high"}:
            effort = "medium"

        return cls(
            discord_token=token,
            owner_id=_parse_int("OWNER_ID", 0),
            dev_guild_id=dev_guild_id,
            ollama_url=os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/"),
            ollama_model=os.getenv("OLLAMA_MODEL", "qwen2.5:3b").strip(),
            ollama_timeout=float(os.getenv("OLLAMA_TIMEOUT", "90")),
            ollama_keep_alive=os.getenv("OLLAMA_KEEP_ALIVE", "15m").strip(),
            ollama_num_ctx=_parse_int("OLLAMA_NUM_CTX", 2048),
            max_history_messages=max(0, _parse_int("MAX_HISTORY_MESSAGES", 8)),
            acria_bridge_url=os.getenv("ACRIA_BRIDGE_URL", "").rstrip("/"),
            acria_bridge_token=os.getenv("ACRIA_BRIDGE_TOKEN", "").strip(),
            agy_enabled=_parse_bool("AGY_ENABLED", True),
            agy_bin=os.getenv("AGY_BIN", "/usr/bin/agy").strip() or "/usr/bin/agy",
            agy_default_effort=effort,
            agy_timeout=float(os.getenv("AGY_TIMEOUT", "110")),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_image_model=os.getenv("GEMINI_IMAGE_MODEL", "auto").strip() or "auto",
            public_search_enabled=_parse_bool("PUBLIC_SEARCH_ENABLED", True),
            public_imagine_enabled=_parse_bool("PUBLIC_IMAGINE_ENABLED", True),
            public_cooldown_sec=max(0.0, float(os.getenv("PUBLIC_COOLDOWN_SEC", "5"))),
            control_host=os.getenv("CONTROL_HOST", "127.0.0.1").strip() or "127.0.0.1",
            control_port=_parse_int("CONTROL_PORT", 8766),
            control_token=os.getenv("CONTROL_TOKEN", "").strip(),
            lavalink_uri=os.getenv("LAVALINK_URI", "http://127.0.0.1:2333").rstrip("/"),
            lavalink_password=os.getenv("LAVALINK_PASSWORD", "acria-local-lavalink").strip(),
            spotify_client_id=os.getenv("SPOTIFY_CLIENT_ID", "").strip(),
            spotify_client_secret=os.getenv("SPOTIFY_CLIENT_SECRET", "").strip(),
            spotify_redirect_uri=os.getenv(
                "SPOTIFY_REDIRECT_URI",
                "http://127.0.0.1:8888/callback",
            ).strip(),
            spotify_token_path=os.getenv("SPOTIFY_TOKEN_PATH", ".spotify_token.json").strip(),
        )

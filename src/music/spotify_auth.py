from __future__ import annotations

import base64
import json
import secrets
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx

from src.config import Settings

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = (
    "user-library-read "
    "playlist-read-private "
    "playlist-read-collaborative "
    "playlist-modify-public "
    "playlist-modify-private"
)


def main() -> None:
    settings = Settings.from_env()
    if not settings.spotify_client_id or not settings.spotify_client_secret:
        raise SystemExit("Configura SPOTIFY_CLIENT_ID y SPOTIFY_CLIENT_SECRET en .env primero.")

    parsed_redirect = urllib.parse.urlparse(settings.spotify_redirect_uri)
    host = parsed_redirect.hostname or "127.0.0.1"
    port = parsed_redirect.port or 8888
    expected_path = parsed_redirect.path or "/callback"

    state = secrets.token_urlsafe(16)
    result: dict[str, str | None] = {"code": None, "error": None}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [None])[0] != state:
                result["error"] = "State inválido en callback OAuth."
            elif "error" in qs:
                result["error"] = qs["error"][0]
            else:
                result["code"] = qs.get("code", [None])[0]

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = (
                "<h2>Spotify conectado correctamente.</h2><p>Ya puedes cerrar esta pestaña.</p>"
                if result["code"]
                else f"<h2>Error: {result['error']}</h2>"
            )
            self.wfile.write(msg.encode("utf-8"))

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    auth_params = urllib.parse.urlencode(
        {
            "client_id": settings.spotify_client_id,
            "response_type": "code",
            "redirect_uri": settings.spotify_redirect_uri,
            "scope": SCOPES,
            "state": state,
        }
    )
    auth_url = f"{SPOTIFY_AUTH_URL}?{auth_params}"

    server = HTTPServer((host, port), CallbackHandler)
    print("Abre esta URL en tu navegador para autorizar Spotify:\n")
    print(auth_url)
    print(f"\nEsperando respuesta en {settings.spotify_redirect_uri} ...")
    try:
        webbrowser.open(auth_url)
    except Exception:
        pass

    while result["code"] is None and result["error"] is None:
        server.handle_request()
    server.server_close()

    if result["error"] or not result["code"]:
        raise SystemExit(f"Autorización cancelada o fallida: {result['error']}")

    raw = f"{settings.spotify_client_id}:{settings.spotify_client_secret}".encode("utf-8")
    basic = "Basic " + base64.b64encode(raw).decode("ascii")
    resp = httpx.post(
        SPOTIFY_TOKEN_URL,
        headers={"Authorization": basic},
        data={
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": settings.spotify_redirect_uri,
        },
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json()

    token_path = Path(settings.spotify_token_path)
    payload = {
        "access_token": data["access_token"],
        "expires_at": time.time() + int(data.get("expires_in", 3600)),
        "refresh_token": data["refresh_token"],
        "scope": data.get("scope", SCOPES),
    }
    token_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    try:
        token_path.chmod(0o600)
    except OSError:
        pass
    print(f"\nListo. Token guardado en {token_path.resolve()} (permisos 600).")


if __name__ == "__main__":
    main()

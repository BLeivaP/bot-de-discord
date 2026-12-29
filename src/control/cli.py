from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import quote

import httpx
from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_DIR / ".env")


def _split_ref(ref: str) -> tuple[str, dict[str, str]]:
    """Convierte 'Servidor/canal' en (canal_encoded, {'guild': 'Servidor'}) para rutas HTTP."""
    raw = ref.strip()
    if "/" in raw:
        g_part, c_part = (p.strip() for p in raw.split("/", 1))
        return quote(c_part, safe=""), {"guild": g_part}
    return quote(raw, safe=""), {}


def _get_connection() -> tuple[str, str]:
    host = os.getenv("CONTROL_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = os.getenv("CONTROL_PORT", "8766").strip() or "8766"
    token = os.getenv("CONTROL_TOKEN", "").strip()
    if not token:
        token_file = PROJECT_DIR / ".control_token"
        if token_file.exists():
            token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        print("Error: no encontré .control_token ni CONTROL_TOKEN. ¿Está corriendo acria-discord?", file=sys.stderr)
        sys.exit(1)
    return f"http://{host}:{port}", token


def _client() -> httpx.Client:
    base_url, token = _get_connection()
    return httpx.Client(
        base_url=base_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(180.0, connect=5.0),
    )


def _print_help() -> None:
    print(
        """Uso de acria-ctl (control privado local para Acria Discord):
  Para especificar servidor y canal usa: "Servidor/canal" o el ID del canal.

  acria-ctl                                         Abre consola interactiva privada
  acria-ctl estado                                  Muestra estado, servidores y directivas
  acria-ctl canales                                 Lista servidores y canales numerados
  acria-ctl ver [servidor/canal]                    Muestra directivas (o últimos mensajes)
  acria-ctl directiva <servidor/canal|global> <txt> Fija instrucción secreta persistente
  acria-ctl limpiar <servidor/canal|global|all>     Borra directivas secretas
  acria-ctl decir <servidor/canal> <mensaje>        Envía un mensaje literal como Acria
  acria-ctl actuar <servidor/canal> <instrucción>   Acria lee el canal y actúa según tu orden
  acria-ctl imaginar <servidor/canal> <prompt>      Genera imagen (Nano Banana) y la envía al canal
  acria-ctl memoria <servidor/canal>                Muestra lo que Acria aprendió de ese servidor
  acria-ctl aprender <servidor/canal>               Escanea últimos 50 mensajes del canal y aprende
  acria-ctl olvidar <servidor/canal> [filtro|todo]  Borra un recuerdo concreto o toda la memoria
  acria-ctl nivel <low|medium|high>                 Cambia esfuerzo por defecto de Hydrogen"""
    )


def _print_channels(channels: list[dict[str, object]], active_id: int | None = None) -> None:
    if not channels:
        print("  (sin canales accesibles)")
        return
    for idx, ch in enumerate(channels, start=1):
        star = " ★" if ch.get("has_directive") else ""
        arrow = " <-- activo" if active_id is not None and ch.get("id") == active_id else ""
        print(f"  [{idx}] {ch['guild']} / #{ch['name']}  (id: {ch['id']}){star}{arrow}")


def _pick_channel_local(channels: list[dict[str, object]], target: str) -> tuple[dict[str, object] | None, str | None]:
    raw = target.strip()
    if not raw:
        return None, "Especifica un número, 'servidor/canal', ID o nombre."
    if raw.isdigit():
        num = int(raw)
        if 1 <= num <= len(channels):
            return channels[num - 1], None
        by_id = next((c for c in channels if int(c["id"]) == num), None)
        if by_id:
            return by_id, None
        return None, f"No encontré canal #{raw}. Usa /canales."

    guild_part = ""
    chan_part = raw
    if "/" in raw:
        guild_part, chan_part = (p.strip() for p in raw.split("/", 1))

    pool = channels
    if guild_part:
        gp = guild_part.lower()
        exact_g = [c for c in pool if str(c["guild"]).lower() == gp]
        pool = exact_g or [c for c in pool if gp in str(c["guild"]).lower()]
        if not pool:
            return None, f"No encontré servidor '{guild_part}'. Usa /canales."

    cp = chan_part.lstrip("#").lower()
    exact_c = [c for c in pool if str(c["name"]).lower() == cp]
    matches = exact_c or [c for c in pool if cp in str(c["name"]).lower()]
    if not matches:
        return None, f"No encontré canal '{raw}'. Usa /canales."
    if len(matches) > 1:
        opts = ", ".join(f"{c['guild']}/#{c['name']}" for c in matches[:6])
        return None, f"Canal ambiguo en varios servidores ({opts}). Usa el número de /canales o 'servidor/canal'."
    return matches[0], None


def _interactive(client: httpx.Client) -> None:
    try:
        ch_resp = client.get("/v1/channels")
        ch_resp.raise_for_status()
        channels: list[dict[str, object]] = ch_resp.json().get("channels", [])
    except Exception as exc:
        print(f"No pude conectar con el bot local: {exc}", file=sys.stderr)
        sys.exit(1)

    active_channel: dict[str, object] | None = channels[0] if len(channels) == 1 else None
    engine = "hydrogen"
    effort = "medium"
    preview_only = False

    print("╔══════════════════════════════════════════════════════════════╗")
    print("║    Acria — Consola Privada de Instrucciones Secretas         ║")
    print("╚══════════════════════════════════════════════════════════════╝")
    print("Comandos: /canales, /canal <num | servidor/canal>, /ver,")
    print("          /directiva <txt>, /global <txt>, /limpiar, /decir <txt>,")
    print("          /imaginar <prompt>, /memoria, /aprender, /olvidar [filtro],")
    print("          /motor <local|low|medium|high>, /borrador, /salir")
    print("Cualquier texto sin '/' se ejecuta como orden secreta en el servidor/canal activo.\n")

    _print_channels(channels, int(active_channel["id"]) if active_channel else None)
    if active_channel is None and len(channels) > 1:
        print("\nHay varios canales disponibles. Elige destino con: /canal 1  (o /canal Servidor/canal)")

    while True:
        ch_label = f"{active_channel['guild']} / #{active_channel['name']}" if active_channel else "sin destino"
        mode_tag = "local" if engine == "local" else f"H-{effort}"
        draft_tag = " [borrador]" if preview_only else ""
        try:
            line = input(f"\n[{ch_label} | {mode_tag}{draft_tag}] > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nSaliendo.")
            return
        if not line:
            continue

        if line in {"/salir", "/exit", "/quit"}:
            return

        if line == "/canales":
            resp = client.get("/v1/channels")
            resp.raise_for_status()
            channels = resp.json().get("channels", [])
            _print_channels(channels, int(active_channel["id"]) if active_channel else None)
            continue

        if line.startswith("/canal "):
            target = line.split(" ", 1)[1].strip()
            # Refrescamos lista por si Acria entró a un servidor nuevo
            resp = client.get("/v1/channels")
            if resp.is_success:
                channels = resp.json().get("channels", [])
            picked, err = _pick_channel_local(channels, target)
            if err or not picked:
                print(err)
            else:
                active_channel = picked
                print(f"Destino activo -> {picked['guild']} / #{picked['name']} (id: {picked['id']})")
            continue

        if line == "/ver":
            if not active_channel:
                print("Selecciona primero un servidor y canal con /canal <num | servidor/canal>.")
                continue
            r_msg = client.get(f"/v1/channels/{active_channel['id']}/messages?limit=12")
            r_dir = client.get("/v1/directives")
            if r_msg.is_success:
                print(f"\n--- Últimos mensajes en {active_channel['guild']} / #{active_channel['name']} ---")
                for m in r_msg.json().get("messages", []):
                    tag = " [BOT]" if m.get("is_bot") else ""
                    print(f"  {m['author']}{tag}: {m['content']}")
            if r_dir.is_success:
                d = r_dir.json()
                g = d.get("global") or "(ninguna)"
                c_dir = (d.get("channels") or {}).get(str(active_channel["id"])) or "(ninguna)"
                print(f"\nDirectiva global: {g}")
                print(f"Directiva del canal: {c_dir}")
            continue

        if line.startswith("/directiva "):
            if not active_channel:
                print("Selecciona primero un destino con /canal.")
                continue
            text = line.split(" ", 1)[1].strip()
            r = client.post("/v1/directives", json={"scope": str(active_channel["id"]), "text": text})
            print(
                f"Directiva secreta guardada para {active_channel['guild']} / #{active_channel['name']}."
                if r.is_success
                else f"Error: {r.text}"
            )
            continue

        if line.startswith("/global "):
            text = line.split(" ", 1)[1].strip()
            r = client.post("/v1/directives", json={"scope": "global", "text": text})
            print("Directiva global guardada." if r.is_success else f"Error: {r.text}")
            continue

        if line.startswith("/limpiar"):
            parts = line.split(" ", 1)
            scope = parts[1].strip() if len(parts) > 1 else (str(active_channel["id"]) if active_channel else "global")
            r = client.delete(f"/v1/directives/{scope}")
            print("Directiva borrada." if r.is_success else f"Error: {r.text}")
            continue

        if line.startswith("/decir "):
            if not active_channel:
                print("Selecciona primero un destino con /canal.")
                continue
            text = line.split(" ", 1)[1].strip()
            r = client.post("/v1/say", json={"channel_id": active_channel["id"], "text": text})
            print(
                f"Enviado a {active_channel['guild']} / #{active_channel['name']}."
                if r.is_success
                else f"Error: {r.text}"
            )
            continue

        if line.startswith("/imaginar "):
            if not active_channel:
                print("Selecciona primero un destino con /canal.")
                continue
            prompt = line.split(" ", 1)[1].strip()
            print("Generando imagen con Nano Banana y enviando al canal...")
            r = client.post("/v1/imagine", json={"channel_id": active_channel["id"], "prompt": prompt})
            if r.is_success:
                res = r.json()
                print(f"Imagen enviada a {res.get('guild')} / #{res.get('channel')} ({res.get('duration_sec', 0):.1f}s).")
            else:
                print(f"Error: {r.text}")
            continue

        if line == "/memoria":
            if not active_channel:
                print("Selecciona primero un destino con /canal.")
                continue
            r = client.get(f"/v1/memory/{active_channel['id']}")
            print(r.json().get("report") if r.is_success else f"Error: {r.text}")
            continue

        if line == "/aprender":
            if not active_channel:
                print("Selecciona primero un destino con /canal.")
                continue
            print("Analizando últimos 50 mensajes con Ollama local (0 tokens)...")
            r = client.post(f"/v1/memory/{active_channel['id']}/learn")
            if r.is_success:
                res = r.json()
                print(f"Escaneados {res.get('scanned')} mensajes (+{res.get('added')} datos nuevos).\n")
                print(res.get("report"))
            else:
                print(f"Error: {r.text}")
            continue

        if line.startswith("/olvidar"):
            if not active_channel:
                print("Selecciona primero un destino con /canal.")
                continue
            parts = line.split(" ", 1)
            q = parts[1].strip() if len(parts) > 1 else "todo"
            r = client.post(f"/v1/memory/{active_channel['id']}/forget", json={"query": q})
            print(r.json().get("message") if r.is_success else f"Error: {r.text}")
            continue

        if line.startswith("/motor "):
            choice = line.split(" ", 1)[1].strip().lower()
            if choice == "local":
                engine = "local"
                print("Motor de la consola -> Ollama local")
            elif choice in {"low", "medium", "high"}:
                engine = "hydrogen"
                effort = choice
                print(f"Motor de la consola -> Gemini Hydrogen ({choice})")
            else:
                print("Usa: /motor local | /motor low | /motor medium | /motor high")
            continue

        if line == "/borrador":
            preview_only = not preview_only
            print(f"Modo borrador (previsualizar sin enviar): {'ON' if preview_only else 'OFF'}")
            continue

        if line.startswith("/"):
            print("Comando desconocido.")
            continue

        if not active_channel:
            print("Primero selecciona el servidor y canal con /canal <num | servidor/canal>.")
            continue

        print(f"Procesando instrucción privada para {active_channel['guild']} / #{active_channel['name']}...")
        r = client.post(
            "/v1/act",
            json={
                "channel_id": active_channel["id"],
                "instruction": line,
                "engine": engine,
                "effort": effort,
                "send": not preview_only,
            },
        )
        if not r.is_success:
            print(f"Error: {r.text}")
            continue
        res = r.json()
        status = f"Enviado a {res.get('guild')} / #{res.get('channel')}" if res.get("sent") else "Borrador"
        print(f"\n[{status} · {res.get('model')}]\n{res.get('reply')}")


def _handle_api_error(resp: httpx.Response) -> None:
    try:
        detail = resp.json().get("error") or resp.text
    except Exception:
        detail = resp.text
    print(f"Error ({resp.status_code}): {detail}", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] in {"-h", "--help", "help"}:
        _print_help()
        return

    with _client() as client:
        if not args:
            _interactive(client)
            return

        cmd = args[0].lower()
        try:
            if cmd == "estado":
                r = client.get("/v1/status")
                if not r.is_success:
                    _handle_api_error(r)
                d = r.json()
                print(f"Bot: {d.get('bot_user')} ({d.get('latency_ms')} ms)")
                guilds = ", ".join(d.get("guild_names") or []) or "(ninguno)"
                print(f"Servidores ({d.get('guilds')}): {guilds}")
                print(f"Modelo Hydrogen por defecto: {d.get('agy_model')}")
                print(
                    f"Búsqueda pública: {d.get('public_search_enabled')} · "
                    f"Imágenes públicas: {d.get('public_imagine_enabled')}"
                )
                dirs = d.get("directives", {})
                print(f"Directiva global: {dirs.get('global') or '(ninguna)'}")
                for cid, txt in (dirs.get("channels") or {}).items():
                    print(f"  Canal {cid}: {txt}")
            elif cmd == "canales":
                r = client.get("/v1/channels")
                if not r.is_success:
                    _handle_api_error(r)
                _print_channels(r.json().get("channels", []))
            elif cmd == "ver":
                if len(args) >= 2:
                    ch_seg, params = _split_ref(args[1])
                    params["limit"] = "15"
                    r = client.get(f"/v1/channels/{ch_seg}/messages", params=params)
                    if not r.is_success:
                        _handle_api_error(r)
                    data = r.json()
                    ch = data["channel"]
                    print(f"--- {ch.get('guild')} / #{ch['name']} ---")
                    for m in data.get("messages", []):
                        tag = " [BOT]" if m.get("is_bot") else ""
                        print(f"{m['author']}{tag}: {m['content']}")
                else:
                    r = client.get("/v1/directives")
                    if not r.is_success:
                        _handle_api_error(r)
                    d = r.json()
                    print(f"Global: {d.get('global') or '(ninguna)'}")
                    for cid, txt in (d.get("channels") or {}).items():
                        print(f"Canal {cid}: {txt}")
            elif cmd == "directiva" and len(args) >= 3:
                scope = args[1]
                text = " ".join(args[2:])
                r = client.post("/v1/directives", json={"scope": scope, "text": text})
                if not r.is_success:
                    _handle_api_error(r)
                print(f"Directiva secreta aplicada en {r.json().get('label')}.")
            elif cmd == "limpiar" and len(args) >= 2:
                ch_seg, params = _split_ref(args[1])
                r = client.delete(f"/v1/directives/{ch_seg}", params=params)
                if not r.is_success:
                    _handle_api_error(r)
                print("Directiva eliminada.")
            elif cmd == "decir" and len(args) >= 3:
                r = client.post("/v1/say", json={"channel_id": args[1], "text": " ".join(args[2:])})
                if not r.is_success:
                    _handle_api_error(r)
                res = r.json()
                print(f"Mensaje enviado a {res.get('guild')} / #{res.get('channel')}.")
            elif cmd == "actuar" and len(args) >= 3:
                r = client.post(
                    "/v1/act",
                    json={"channel_id": args[1], "instruction": " ".join(args[2:]), "send": True},
                )
                if not r.is_success:
                    _handle_api_error(r)
                res = r.json()
                print(f"Enviado a {res.get('guild')} / #{res.get('channel')} ({res.get('model')}):\n{res.get('reply')}")
            elif cmd == "imaginar" and len(args) >= 3:
                r = client.post(
                    "/v1/imagine",
                    json={"channel_id": args[1], "prompt": " ".join(args[2:])},
                )
                if not r.is_success:
                    _handle_api_error(r)
                res = r.json()
                print(
                    f"Imagen enviada a {res.get('guild')} / #{res.get('channel')} "
                    f"({res.get('duration_sec', 0):.1f}s)."
                )
            elif cmd == "memoria" and len(args) >= 2:
                ch_seg, params = _split_ref(args[1])
                r = client.get(f"/v1/memory/{ch_seg}", params=params)
                if not r.is_success:
                    _handle_api_error(r)
                print(r.json().get("report"))
            elif cmd == "aprender" and len(args) >= 2:
                ch_seg, params = _split_ref(args[1])
                r = client.post(f"/v1/memory/{ch_seg}/learn", params=params)
                if not r.is_success:
                    _handle_api_error(r)
                res = r.json()
                print(f"Escaneados {res.get('scanned')} mensajes (+{res.get('added')} datos nuevos).\n")
                print(res.get("report"))
            elif cmd == "olvidar" and len(args) >= 2:
                ch_seg, params = _split_ref(args[1])
                q = " ".join(args[2:]) if len(args) >= 3 else "todo"
                r = client.post(f"/v1/memory/{ch_seg}/forget", params=params, json={"query": q})
                if not r.is_success:
                    _handle_api_error(r)
                print(r.json().get("message"))
            elif cmd == "nivel" and len(args) >= 2:
                r = client.post("/v1/config", json={"effort": args[1]})
                if not r.is_success:
                    _handle_api_error(r)
                print(f"Nivel Hydrogen actualizado -> {r.json().get('agy_model')}")
            else:
                _print_help()
                sys.exit(1)
        except httpx.HTTPError as exc:
            print(f"Error comunicando con acria-discord: {exc}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()

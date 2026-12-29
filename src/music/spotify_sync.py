from __future__ import annotations

import argparse
import asyncio
import sys

from src.config import Settings
from src.music.spotify_client import SpotifyClient


async def _run(name: str, public: bool, shuffle: bool) -> int:
    settings = Settings.from_env()
    client = SpotifyClient(
        client_id=settings.spotify_client_id,
        client_secret=settings.spotify_client_secret,
        token_path=settings.spotify_token_path,
    )
    try:
        result = await client.sync_liked_to_playlist(
            name=name,
            public=public,
            shuffle=shuffle,
        )
    except Exception as exc:
        print(f"Error sincronizando Me Gusta: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.close()

    estado = "creada" if result.created_new else "actualizada"
    orden = "aleatorio" if result.shuffled else "recientes primero"
    print(f"Playlist {estado}: {result.name}")
    print(f"URL (lista para FlaviBot): {result.url}")
    print(
        f"Canciones sincronizadas: {result.synced_count} / {result.total_liked} "
        f"(omitidas: {result.skipped_count}, orden: {orden})"
    )
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sincroniza 'Tus Me Gusta' de Spotify a una playlist pública compartible."
    )
    parser.add_argument(
        "--name",
        default="Me Gusta (Acria)",
        help="Nombre de la playlist espejo (por defecto: 'Me Gusta (Acria)').",
    )
    parser.add_argument(
        "--shuffle",
        action="store_true",
        help="Mezcla el orden de las canciones al sincronizar.",
    )
    parser.add_argument(
        "--private",
        action="store_true",
        help="Crea la playlist como privada (nota: FlaviBot necesita playlist pública).",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args.name, not args.private, args.shuffle)))


if __name__ == "__main__":
    main()

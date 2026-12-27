#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAVALINK_DIR="$ROOT_DIR/lavalink"

if [[ ! -f "$LAVALINK_DIR/Lavalink.jar" ]]; then
  echo "No se encontró lavalink/Lavalink.jar. Ejecuta primero: ./scripts/setup-lavalink.sh"
  exit 1
fi

if ! command -v java >/dev/null 2>&1; then
  echo "Java 17+ no está instalado o no está en PATH."
  exit 1
fi

cd "$LAVALINK_DIR"
exec java -jar Lavalink.jar

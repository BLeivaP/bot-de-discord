#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAVALINK_DIR="$ROOT_DIR/lavalink"
LAVALINK_VERSION="${LAVALINK_VERSION:-4.3.0}"
JAR_PATH="$LAVALINK_DIR/Lavalink.jar"
CONFIG_SRC="$ROOT_DIR/config/lavalink/application.yml"
CONFIG_DST="$LAVALINK_DIR/application.yml"
DOWNLOAD_URL="https://github.com/lavalink-devs/Lavalink/releases/download/${LAVALINK_VERSION}/Lavalink.jar"

mkdir -p "$LAVALINK_DIR"

if [[ ! -f "$JAR_PATH" ]]; then
  echo "Descargando Lavalink v${LAVALINK_VERSION}..."
  curl -fL --progress-bar "$DOWNLOAD_URL" -o "$JAR_PATH"
else
  echo "Lavalink.jar ya existe en $JAR_PATH (omitido)."
fi

if [[ ! -f "$CONFIG_DST" ]]; then
  cp "$CONFIG_SRC" "$CONFIG_DST"
  echo "Configuración copiada a $CONFIG_DST"
else
  echo "Ya existe $CONFIG_DST (no se sobrescribió)."
fi

echo "Listo. Inicia Lavalink con: ./scripts/run-lavalink.sh"

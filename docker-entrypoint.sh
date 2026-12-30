#!/bin/sh
set -e

CONFIG_DIR="$(dirname "${COOKIES_PATH:-/app/config/cookies.json}")"
COOKIES_FILE="${COOKIES_PATH:-/app/config/cookies.json}"

mkdir -p "$CONFIG_DIR"
if [ ! -f "$COOKIES_FILE" ]; then
    echo '{"cookies": {}}' > "$COOKIES_FILE"
fi

# Ensure mounted volumes (e.g. CapRover persistent dirs) are writable, then drop root privileges
if [ "$(id -u)" = "0" ]; then
    chown -R appuser:appuser "$CONFIG_DIR"
    exec setpriv --reuid=appuser --regid=appuser --init-groups "$@"
fi

exec "$@"

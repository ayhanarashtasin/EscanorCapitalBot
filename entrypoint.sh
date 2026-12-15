#!/bin/sh
set -eu

# Ensure SQLite data and backup directories exist on the mounted volume (e.g. Railway /data).
DB_PATH="${DATABASE_PATH:-/data/assistant.sqlite3}"
DB_DIR="$(dirname "$DB_PATH")"
mkdir -p "$DB_DIR"

if [ -n "${BACKUP_DIR:-}" ]; then
    mkdir -p "$BACKUP_DIR"
fi

# Railway mounts persistent volumes owned by root (UID 0) at runtime.
# Fix ownership on the volume directory, then drop privileges to non-root botuser (10001)
# using exec so Python runs directly as PID 1 and handles SIGTERM cleanly.
if [ "$(id -u)" = "0" ]; then
    chown -R 10001:10001 "$DB_DIR"
    if [ -n "${BACKUP_DIR:-}" ]; then
        chown -R 10001:10001 "$BACKUP_DIR"
    fi
    exec setpriv --reuid=10001 --regid=10001 --clear-groups -- "$@"
fi

exec "$@"

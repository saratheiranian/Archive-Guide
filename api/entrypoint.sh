#!/bin/sh
set -e

DB_FILE="${DATABASE_PATH:-/data/cloud_ai.db}"
DATA_DIR="$(dirname "$DB_FILE")"

mkdir -p "$DATA_DIR"
touch "$DB_FILE"
chown -R appuser:appuser "$DATA_DIR"
chmod 0777 "$DATA_DIR" || true
chmod 0666 "$DB_FILE" || true

exec setpriv --reuid=appuser --regid=appuser --init-groups "$@"

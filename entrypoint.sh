#!/bin/sh
set -e
if [ -n "${PRINTHUB_REQUIRED_DB_FILE:-}" ] && [ ! -s "$PRINTHUB_REQUIRED_DB_FILE" ]; then
    echo "Database assente o vuoto: $PRINTHUB_REQUIRED_DB_FILE. Consulta la sezione Produzione del README." >&2
    exit 1
fi
python manage.py migrate --noinput
exec "$@"

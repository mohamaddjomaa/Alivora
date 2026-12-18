#!/bin/sh
set -eu
# One instance for the private beta. Run migrations separately before scaling out.
if [ "${BOOTSTRAP:-1}" = 1 ]; then
    python -m alembic upgrade head
    python -m app.seed
fi
exec python -m uvicorn app.main:create_app --factory --host 0.0.0.0 --port "${PORT:-8000}" \
    --no-access-log --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"

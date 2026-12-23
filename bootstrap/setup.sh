#!/bin/sh
# First run: creates .env and secrets/ with generated passwords. Existing files are kept. Nothing secret is printed.
set -e
cd "$(dirname "$0")/.."
umask 077
[ -e .env ] || { sed "s/^MOM_UID=.*/MOM_UID=$(id -u)/; s/^MOM_GID=.*/MOM_GID=$(id -g)/" .env.example > .env; echo "created .env (edit it)"; }
mkdir -p secrets
[ -s secrets/bot.env ] || { python3 - > secrets/bot.env <<'P'
import base64, secrets
print("DJANGO_SECRET_KEY=" + secrets.token_urlsafe(50))
print("CREDENTIALS_ENCRYPTION_KEY=" + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
print("POSTGRES_PASSWORD=" + secrets.token_urlsafe(24))
P
echo "created secrets/bot.env"; }
. ./.env
STATE="${MOM_STATE_DIR:-./state}"
mkdir -p "$STATE/secrets" "$STATE/data"
if [ "$(id -u)" = 0 ]; then chown -R "${MOM_UID:-1001}:${MOM_GID:-1001}" "$STATE"; fi
echo "ready: docker compose up -d"

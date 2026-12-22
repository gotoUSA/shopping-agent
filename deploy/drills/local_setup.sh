#!/usr/bin/env bash
# Prepare a local run of deploy/compose.yml: fresh secrets in deploy/.env and a
# copy of the shop's local database. The original volume is mounted read-only
# and must not be in use, because copying a live database gives a broken copy.
#
#   GEMINI_API_KEY=... deploy/drills/local_setup.sh <agent tag> <shop tag>
#
# The tags are what deploy/build.sh printed.
set -euo pipefail
cd "$(dirname "$0")/.."

agent_tag="${1:?agent tag}"
shop_tag="${2:?shop tag}"
source_volume="${SOURCE_DB_VOLUME:-myproject_postgres_data}"

[ ! -e .env ] || { echo "deploy/.env exists already; not overwriting it" >&2; exit 2; }
docker volume inspect "$source_volume" >/dev/null
if [ -n "$(docker ps -q --filter "volume=$source_volume")" ]; then
  echo "$source_volume is in use; stop its database first" >&2
  exit 2
fi

secret() { openssl rand -base64 32 | tr '+/' '-_' | tr -d '\r'; } # openssl on Windows ends lines with CR
password="$(secret)"
demo_password="$(secret)"
hash="$(docker run --rm caddy:2-alpine caddy hash-password --plaintext "$demo_password")"

umask 077
cat >.env <<EOF
AGENT_IMAGE=shopping-agent
AGENT_TAG=$agent_tag
SHOP_IMAGE=shop
SHOP_TAG=$shop_tag
SITE_ADDRESS=localhost
BIND_ADDRESS=127.0.0.1
STATUS_DIR=./status
DEMO_USER=demo
DEMO_PASSWORD_HASH='$hash'
DEMO_SHOP_PASSWORD=$(secret)
GEMINI_API_KEY=${GEMINI_API_KEY:?}
AGENT_MODEL=gemini-3.5-flash-lite
AGENT_FALLBACK_MODEL=gemini-3.6-flash
POSTGRES_PASSWORD=$password
DJANGO_SECRET_KEY=$(secret)
ENCRYPTION_KEY=$(secret)
TOSS_CLIENT_KEY=
TOSS_SECRET_KEY=
EOF
# Only the drills need it in the clear; the server keeps the hash.
echo "$demo_password" >.env.demo_password

docker compose create db >/dev/null
docker run --rm -v "$source_volume:/from:ro" -v shopping-agent_db_data:/to \
  postgres:15-alpine sh -c 'cp -a /from/. /to/'
docker compose up -d --wait db
# The copy still has the original's password inside.
docker compose exec -T db psql -q -U shopping_user -d shopping_db \
  -c "ALTER ROLE shopping_user PASSWORD '$password'"
server/set_demo_password.sh
echo "ready: docker compose -f deploy/compose.yml up -d"

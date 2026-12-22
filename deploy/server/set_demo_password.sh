#!/usr/bin/env bash
# Give the demo page's shop account the DEMO_SHOP_PASSWORD of deploy/.env, and shut
# the other test accounts whose password is in this public repository (002 D7).
# The database has to be up. restore.sh runs this before anything can log in; run it
# by hand after a new DEMO_SHOP_PASSWORD in Parameter Store and make_env.sh.
#
#   set_demo_password.sh [database]
set -euo pipefail
cd "$(dirname "$0")/.."

DEMO_SHOP_PASSWORD="$(sed -n 's/^DEMO_SHOP_PASSWORD=//p' .env | tr -d "\"'")"
[ -n "$DEMO_SHOP_PASSWORD" ] || { echo "DEMO_SHOP_PASSWORD is empty in deploy/.env" >&2; exit 1; }
export DEMO_SHOP_PASSWORD
# -e with the name only: the value is not on a command line.
docker compose run --rm --no-deps -T -e DEMO_SHOP_PASSWORD \
  -e "DATABASE_NAME=${1:-shopping_db}" shop python - <server/set_shop_passwords.py

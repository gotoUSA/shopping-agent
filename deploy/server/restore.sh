#!/usr/bin/env bash
# Replace the shop's database with a dump from S3 and start everything (002 D10, E7).
# Orders made after the dump are lost.
#
#   restore.sh latest                          # the newest backup
#   restore.sh backups/20261224T070000Z.dump
#   restore.sh seed/shop.dump                  # the copy sent from the PC
#
# The dump goes into a second database first, and gets the demo password there. Only
# then does it take the place of the current one: a dump that is cut off changes
# nothing, and backup.sh never sees a half-filled database.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
. "${CONF:-/etc/shopping-agent.conf}"
key="${1:?usage: restore.sh latest | <key in the bucket>}"
started=$SECONDS

in_db() { docker compose exec -T db "$@"; }

if [ "$key" = latest ]; then
  # shellcheck disable=SC2016 # the backquotes are for --query
  key="$(aws s3api list-objects-v2 --bucket "$BUCKET" --prefix backups/ \
    --query 'sort_by((Contents || `[]`)[?ends_with(Key, `.dump`)], &LastModified)[-1].Key' --output text)"
  [ "$key" != None ] || { echo "no backup in the bucket" >&2; exit 1; }
fi

server/make_env.sh # the demo password that is in Parameter Store now
umask 077
dump="$(mktemp /var/tmp/shop.dump.XXXXXX)"
trap 'rm -f "$dump"' EXIT
aws s3 cp --only-show-errors "s3://$BUCKET/$key" "$dump"

docker compose up -d --wait db redis
in_db dropdb -U shopping_user --if-exists --force shopping_db_new
in_db createdb -U shopping_user shopping_db_new
in_db pg_restore -U shopping_user -d shopping_db_new --no-owner --exit-on-error <"$dump"
server/set_demo_password.sh shopping_db_new # the dump can hold the old one

docker compose stop web agent shop worker worker_external
in_db dropdb -U shopping_user --if-exists --force shopping_db
in_db psql -q -U shopping_user -d postgres -c "ALTER DATABASE shopping_db_new RENAME TO shopping_db"
# From here on bootstrap.sh must leave the database alone.
mkdir -p "$(dirname "$SEEDED")"
touch "$SEEDED"
docker compose up -d
echo "restored $key in $((SECONDS - started)) s"

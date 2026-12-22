#!/usr/bin/env bash
# Replace the shop's database with a dump from S3 and start everything (002 D10, E7).
# Whatever is in the database now is lost.
#
#   restore.sh latest                          # the newest backup
#   restore.sh backups/20261224T070000Z.dump
#   restore.sh seed/shop.dump                  # the copy sent from the PC
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
. "${CONF:-/etc/shopping-agent.conf}"
key="${1:?usage: restore.sh latest | <key in the bucket>}"
started=$SECONDS

if [ "$key" = latest ]; then
  # shellcheck disable=SC2016 # the backquotes are for --query
  key="$(aws s3api list-objects-v2 --bucket "$BUCKET" --prefix backups/ \
    --query 'sort_by(Contents || `[]`, &LastModified)[-1].Key' --output text)"
  [ "$key" != None ] || { echo "no backup in the bucket" >&2; exit 1; }
fi

# Fetched and read before anything is dropped.
umask 077
dump="$(mktemp /var/tmp/shop.dump.XXXXXX)"
trap 'rm -f "$dump"' EXIT
aws s3 cp --only-show-errors "s3://$BUCKET/$key" "$dump"
docker compose up -d --wait db redis
docker compose exec -T db pg_restore --list <"$dump" >/dev/null

docker compose stop web agent shop worker worker_external
docker compose exec -T db dropdb -U shopping_user --if-exists --force shopping_db
docker compose exec -T db createdb -U shopping_user shopping_db
docker compose exec -T db pg_restore -U shopping_user -d shopping_db --no-owner --exit-on-error <"$dump"
server/set_demo_password.sh # the dump can hold the old one
docker compose up -d
echo "restored $key in $((SECONDS - started)) s"

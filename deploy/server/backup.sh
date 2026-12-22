#!/usr/bin/env bash
# One pg_dump to S3 (002 D10). backup.timer runs it twice a day.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
. "${CONF:-/etc/shopping-agent.conf}"

umask 077
dump="$(mktemp /var/tmp/shop.dump.XXXXXX)"
trap 'rm -f "$dump"' EXIT
docker compose exec -T db pg_dump -U shopping_user -d shopping_db -Fc >"$dump"
# Uploaded only if it can be read back: a broken file would become the newest backup.
docker compose exec -T db pg_restore --list <"$dump" >/dev/null
key="backups/$(date -u +%Y%m%dT%H%M%SZ).dump"
aws s3 cp --only-show-errors "$dump" "s3://$BUCKET/$key"
echo "saved $key, $(stat -c %s "$dump") bytes"

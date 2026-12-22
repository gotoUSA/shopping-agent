#!/usr/bin/env bash
# From an empty server with Docker to a running site. infra/user_data.sh.tftpl runs
# it at the first start; after a failure it can be run again as it is.
set -euo pipefail
cd "$(dirname "$0")"
# shellcheck source=/dev/null
. "${CONF:-/etc/shopping-agent.conf}"

log() { echo "$(date +%T) $*"; }

log "secrets"
./make_env.sh

if ! docker image inspect "shop:$SHOP_TAG" >/dev/null 2>&1; then
  log "shop image"
  aws s3 cp --only-show-errors "s3://$BUCKET/seed/shop-$SHOP_TAG.tar.gz" - | docker load -q
fi
docker compose -f ../compose.yml pull -q --policy missing
# Before Caddy, which mounts the folder.
install -m 644 check.tmpfiles.conf /etc/tmpfiles.d/shopping-agent.conf
systemd-tmpfiles --create /etc/tmpfiles.d/shopping-agent.conf

# Once: running this again must not throw away the orders made since.
if [ ! -e "$SEEDED" ]; then
  log "database"
  ./restore.sh seed/shop.dump # leaves $SEEDED behind
fi
docker compose -f ../compose.yml up -d

install -m 644 backup.service backup.timer check.service check.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now backup.timer check.timer
log "up: https://$SITE_ADDRESS/healthz"

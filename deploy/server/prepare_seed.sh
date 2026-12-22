#!/usr/bin/env bash
# On the PC, before terraform apply: the files the server starts from, in deploy/seed/.
# The local stack's database (a copy of the shop's) has to be up.
#
#   deploy/server/prepare_seed.sh <path to the shop repository>
#
# The image goes through S3 rather than a registry: no new token, no public image,
# and nothing has to be pushed in the shop's repository (002 D14).
set -euo pipefail
cd "$(dirname "$0")/.."
shop="${1:?path to the shop repository}"

tag="$(SHOP_IMAGE=shop ./build.sh shop "$shop")"
umask 077
mkdir -p seed
docker compose exec -T db pg_dump -U shopping_user -d shopping_db -Fc >seed/shop.dump
docker compose exec -T db pg_restore --list <seed/shop.dump >/dev/null
docker save "shop:$tag" | gzip >"seed/shop-$tag.tar.gz"
echo "shop_tag = \"$tag\""

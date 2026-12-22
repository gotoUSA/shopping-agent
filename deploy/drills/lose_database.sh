#!/usr/bin/env bash
# On the server, as root: delete the database's volume and bring it back from S3 (002 E7).
# Prints key=value lines. Orders made between the dump and the loss are the ones lost.
#
#   deploy/drills/lose_database.sh
set -euo pipefail
cd "$(dirname "$0")/.."
[ -e /etc/shopping-agent.conf ] || { echo "this is not the server" >&2; exit 1; }
after_dump=3
volume=shopping-agent_db_data

orders() { docker compose exec -T db psql -U shopping_user -d shopping_db -Atc "SELECT count(*), max(id) FROM shopping_orders"; }
make_orders() { docker compose run --rm --no-deps -T shop python - "$1" 5 140 <drills/shop_orders.py | grep -c '"queued": true'; }
now() { date +%s.%N; }
since() { awk -v a="$1" -v b="$(now)" 'BEGIN { printf "%.1f", b - a }'; }

server/backup.sh
echo "orders_in_dump=$(orders)"
echo "made_after_dump=$(make_orders "$after_dump")"
echo "orders_before_loss=$(orders)"

lost_at="$(now)"
docker compose rm -sf db >/dev/null 2>&1
docker volume rm "$volume" >/dev/null
echo "volume_gone_after=$(since "$lost_at")"
server/restore.sh latest 2>/dev/null | tail -1

# A login goes to the shop, its database and Redis; /healthz does not (the shop's health
# check only says that its web process answers). A refused connection is not a login try,
# so the shop's limit of 3 a minute is not touched.
login='import os, httpx
try:
    print(httpx.post("http://shop:8000/api/auth/login/", timeout=5,
                     json={"username": "probe_buyer", "password": os.environ["DEMO_SHOP_PASSWORD"]}).status_code)
except httpx.HTTPError as exc:
    print(type(exc).__name__)'
site="$(sed -n 's/^SITE_ADDRESS=//p' .env)"
healthz="" logged_in=""
for _ in $(seq 120); do
  [ -n "$healthz" ] || [ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "https://$site/healthz")" != 200 ] || healthz="$(since "$lost_at")"
  answer="$(docker compose exec -T web python -c "$login" 2>/dev/null || true)"
  case "$answer" in
    200) logged_in="$(since "$lost_at")"; break ;;
    [0-9]*) echo "login answered $answer after $(since "$lost_at")"; sleep 20 ;;
  esac
  sleep 0.5
done
[ -n "$healthz" ] || healthz="$(curl -s -m 5 -o /dev/null -w '%{http_code}' "https://$site/healthz") at the end"
echo "seconds_to_healthz=$healthz"
echo "seconds_to_login=$logged_in"
echo "orders_after_restore=$(orders)"
echo "orders_made_afterwards=$(make_orders 1)"
[ -n "$logged_in" ]

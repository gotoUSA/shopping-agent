#!/usr/bin/env bash
# What /healthz does not see: the disk, the database, Redis and the two workers (003 D2).
# check.timer runs it once a minute. The result goes to status.json in STATUS_DIR (in
# memory, so it can be written with a full disk), which Caddy shows to anyone: names with
# ok or fail, nothing else. Why something failed is only in the journal:
#
#   journalctl -u check
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

# Inside the container first: killing only `docker compose exec` leaves the command
# running in there, one more every minute.
LIMIT_INSIDE_SECONDS=25
LIMIT_SECONDS=30
PING_WAIT_SECONDS=5  # Celery's own 1 s is short for a server without CPU credits
DISK_BYTES=16777216  # what PostgreSQL needs for its next WAL file
DISK_FILE=/var/tmp/shopping-agent-check
REDIS_DB=5           # not one of the agent's or the shop's
CHECKS=(disk db redis worker worker_external)

dir="$(sed -n 's/^STATUS_DIR=//p' .env | tr -d "\"'")"
[ -n "$dir" ] || { echo "STATUS_DIR is empty in deploy/.env" >&2; exit 1; }
checked_at="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"

in_container() { # <service> <seconds already used> <command...>
  local service="$1" used="$2"
  shift 2
  [ "$used" -lt "$LIMIT_INSIDE_SECONDS" ] || { echo "$service: no time left to ask" >&2; return 1; }
  timeout -k 2 "$((LIMIT_SECONDS - used))" docker compose exec -T "$service" \
    timeout "$((LIMIT_INSIDE_SECONDS - used))" "$@" </dev/null
}

check_disk() {
  local code=0
  rm -f "$DISK_FILE" # one left behind already has its space and would always pass
  timeout -k 2 "$LIMIT_SECONDS" fallocate -l "$DISK_BYTES" "$DISK_FILE" || code=1
  rm -f "$DISK_FILE"
  return "$code"
}

# Writes to the WAL and waits for the disk, without touching a table of the shop.
check_db() {
  in_container db 0 psql -U shopping_user -d shopping_db -qAtc \
    "select pg_logical_emit_message(true, 'check', '')" >/dev/null
}

# A Redis that cannot save still answers PING, and refuses this with an error text.
check_redis() {
  local answer
  answer="$(in_container redis 0 redis-cli -n "$REDIS_DB" SET check:write 1 EX 60)" && [ "$answer" = OK ] ||
    { echo "redis: ${answer:-no answer}" >&2; return 1; }
}

# One ping for both: starting Python is what costs. From any container with the shop's
# code that is up, so that a stopped one does not make the others look broken.
ping_workers() {
  local up from="" start="$SECONDS"
  up=" $(timeout -k 2 "$LIMIT_SECONDS" docker compose ps --status running --services | tr '\n' ' ')"
  for service in shop worker worker_external; do
    [[ "$up" != *" $service "* ]] || { from="$service"; break; }
  done
  [ -n "$from" ] || { echo "workers: no container to ask from" >&2; return 1; }
  in_container "$from" "$((SECONDS - start))" celery -A myproject inspect ping --timeout "$PING_WAIT_SECONDS"
}

report() { # <name> <command...>
  local name="$1"
  shift
  if "$@"; then echo "$name ok"; else echo "$name fail"; fi
}

report_workers() {
  local answers
  answers="$(ping_workers)" || echo "workers: ping ended with an error" >&2
  report worker grep -q 'main@.*: OK' <<<"$answers"
  report worker_external grep -q 'external@.*: OK' <<<"$answers"
}

# At the same time. Through a pipe, not files: the disk may be full.
results="$(
  report disk check_disk &
  report db check_db &
  report redis check_redis &
  report_workers &
  wait
)"

json="" failed=()
for name in "${CHECKS[@]}"; do
  result=fail
  [[ $'\n'"$results"$'\n' != *$'\n'"$name ok"$'\n'* ]] || result=ok
  [ "$result" = ok ] || failed+=("$name")
  json+="${json:+,}\"$name\":\"$result\""
done
# Renamed into place: Caddy never shows half a file.
mkdir -p "$dir"
printf '{"checked_at":"%s","checks":{%s}}\n' "$checked_at" "$json" >"$dir/status.json.next"
chmod 644 "$dir/status.json.next"
mv "$dir/status.json.next" "$dir/status.json"
[ "${#failed[@]}" -eq 0 ] || echo "failed: ${failed[*]}" >&2

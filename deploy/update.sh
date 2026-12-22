#!/usr/bin/env bash
# Replace the agent and the demo page with another version; go back to the
# previous one if the new one is not healthy in time (002 D9).
#
#   deploy/update.sh <tag>
#
# Healthy means: /healthz, asked from outside through Caddy, answers 200 and
# both containers report the new tag. The shop has to be up for that too.
#
# exit 0  the new version is running
# exit 1  the new version is not running, the previous one is (rolled back, or
#         the image could not be fetched and nothing was touched)
# exit 2  the previous version is not healthy either: someone has to look
#
# Stopped half way (HUP, INT, TERM), it goes back to the previous version too.
set -euo pipefail

HEALTH_TIMEOUT_SECONDS="${HEALTH_TIMEOUT_SECONDS:-60}"
CURL_TIMEOUT_SECONDS=8 # longer than the demo page's 5 s wait for the agent
POLL_SECONDS=1

new="${1:?usage: update.sh <tag>}"
cd "$(dirname "$0")"

# One at a time, whoever starts it: of two at once, the one that goes back would undo
# the other. Not on Git Bash, which has no flock.
if command -v flock >/dev/null; then
  exec 9>.update.lock
  flock -n 9 || { echo "another update is running, nothing done" >&2; exit 1; }
fi

# Without the quotes, as compose reads it.
value() { sed -n "s/^$1=//p" .env | tr -d "\"'"; }

image="$(value AGENT_IMAGE)"
image="${image:-shopping-agent}"
site="$(value SITE_ADDRESS)"
previous="$(value AGENT_TAG)"
[ -n "$previous" ] || { echo "AGENT_TAG is empty in .env: nothing to go back to" >&2; exit 2; }

log() { echo "$(date +%T) $*"; }

# -k: on "localhost" Caddy signs its own certificate. A real site is checked.
insecure=()
[ "$site" = localhost ] && insecure=(-k)

run_version() {
  # The variable wins over .env, which still names the version to go back to.
  AGENT_TAG="$1" docker compose up -d --no-deps --quiet-pull agent web 2>&1
}

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS)) body="" left
  while left=$((deadline - SECONDS)) && [ "$left" -gt 0 ]; do
    # An answer after the deadline does not count, so do not wait for one.
    if body="$(curl -sS "${insecure[@]}" \
      --max-time "$((left < CURL_TIMEOUT_SECONDS ? left : CURL_TIMEOUT_SECONDS))" \
      -w ' %{http_code}' "https://$site/healthz" 2>&1)" &&
      [[ "$body" == *' 200' &&
        "$body" == *"\"version\":\"$1\""* &&
        "$body" == *"\"agent_version\":\"$1\""* ]]; then
      return 0
    fi
    sleep "$POLL_SECONDS"
  done
  log "last answer: $body"
  return 1
}

go_back() {
  trap '' HUP INT TERM
  log "$1, going back to $previous"
  if run_version "$previous" && wait_healthy "$previous"; then
    log "rolled back: $previous"
    exit 1
  fi
  log "$previous is not healthy either"
  exit 2
}

if ! docker image inspect "$image:$new" >/dev/null 2>&1; then
  log "fetching $image:$new"
  docker pull -q "$image:$new" || { log "no such image, nothing changed"; exit 1; }
fi

log "replacing $previous with $new"
trap 'go_back "stopped before $new was healthy"' HUP INT TERM
if run_version "$new" && wait_healthy "$new"; then
  trap '' HUP INT TERM
  # Written last: if this script dies half way, .env still names a good version.
  # The copy holds every secret, so it is created readable by the owner only.
  rm -f .env.next
  (umask 077 && sed "s/^AGENT_TAG=.*/AGENT_TAG=$new/" .env >.env.next)
  mv .env.next .env
  log "healthy: $new"
  exit 0
fi

go_back "$new is not healthy after ${HEALTH_TIMEOUT_SECONDS}s"

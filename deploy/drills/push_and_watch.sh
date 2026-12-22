#!/usr/bin/env bash
# On the PC, for the server's E1 and E2: push master, wait for its Actions run, print
# when each job ended and what the server said. exit 1 if the run failed.
#
#   python deploy/drills/probe.py --url https://<host> --password-file deploy/.env.server_password \
#     --out <file> -- bash deploy/drills/push_and_watch.sh
set -euo pipefail
sha="$(git rev-parse HEAD)"
echo "$(date -u +%T)Z push ${sha:0:12}"
git push -q origin HEAD:master
run=""
for _ in $(seq 30); do
  run="$(gh run list --workflow deploy --commit "$sha" -L 1 --json databaseId -q '.[].databaseId')"
  [ -z "$run" ] || break
  sleep 2
done
[ -n "$run" ] || { echo "no Actions run for $sha" >&2; exit 1; }
result=0
gh run watch "$run" --interval 5 --exit-status >/dev/null 2>&1 || result=1
gh run view "$run" --json jobs -q '.jobs[] | "\(.name): \(.conclusion) \(.startedAt) \(.completedAt)"'
# What update.sh printed on the server, with its own clock (UTC).
gh run view "$run" --log | grep -E 'fetching|replacing|healthy|going back|rolled back|last answer|server: ' |
  cut -f3- | cut -d' ' -f2- || true
exit "$result"

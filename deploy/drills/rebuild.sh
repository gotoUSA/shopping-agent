#!/usr/bin/env bash
# On the PC (002 E10): delete everything Terraform made, make it again, and time it until
# the new server answers by itself. Run only after somebody has read the plan:
#
#   terraform -chdir=infra plan -destroy -out=<absolute path>
#   deploy/drills/rebuild.sh <that path> docs/drills/results/E10_server_run1.json
#
# The secrets in Parameter Store stay: Terraform did not make them.
set -euo pipefail
cd "$(dirname "$0")/../.."
plan="$1" out="$2"
tf() { terraform -chdir=infra "$@"; }
now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
since() { echo $(($(date +%s) - start)); }
wait_for() { # <limit in seconds> <command...>
  local limit=$(($(date +%s) + $1))
  shift
  until "$@"; do
    [ "$(date +%s)" -lt "$limit" ] || { echo "no answer in time: $*" >&2; return 1; }
    sleep 2
  done
}
healthy() { [ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "https://$host/healthz")" = 200 ]; }
checked() { curl -fs -m 5 "https://$host/status.json" -o "$out.status" && grep -q checked_at "$out.status"; }

started="$(now)" start="$(date +%s)"
tf apply -input=false -no-color "$plan"
destroyed="$(since)"
left="$(tf state list | wc -l | tr -d ' ')"
echo "== destroyed after $destroyed s, $left left in the state"
tf apply -input=false -no-color -auto-approve
applied="$(since)"
host="$(tf output -raw site_address)" instance="$(tf output -raw instance_id)"
echo "== applied after $applied s: $instance https://$host"
wait_for 1500 healthy
up="$(since)"
echo "== /healthz 200 after $up s"
wait_for 300 checked
first_check="$(since)"
cat >"$out" <<JSON
{
 "started": "$started", "instance": "$instance", "left_in_state_after_destroy": $left,
 "seconds": {"destroyed": $destroyed, "applied": $applied, "healthz_200": $up, "first_status_json": $first_check},
 "healthz": $(curl -s -m 10 "https://$host/healthz"),
 "first_status": $(cat "$out.status"), "first_status_read_at": "$(now)"
}
JSON
rm -f "$out.status"
cat "$out"

#!/usr/bin/env bash
# In GitHub Actions: have the server run update.sh, wait, pass on how it ended (002 D8).
#
#   deploy/remote_update.sh <tag>
#
# exit 0  the new version is running
# exit 1  it is not. The output says whether the server went back to the old one.
set -euo pipefail
tag="${1:?usage: remote_update.sh <tag>}"
POLL_SECONDS=5
# Longer than the 1800 s the command itself gets on the server (infra/iam.tf).
WAIT_SECONDS=1920

instance="$(aws ec2 describe-instances \
  --filters Name=tag:Name,Values=shopping-agent Name=instance-state-name,Values=running \
  --query 'Reservations[].Instances[].InstanceId' --output text)"
[[ "$instance" =~ ^i-[0-9a-f]+$ ]] || { echo "expected one running server, found: '${instance}'" >&2; exit 1; }

command="$(aws ssm send-command --document-name shopping-agent-deploy \
  --instance-ids "$instance" --parameters "tag=$tag" --query Command.CommandId --output text)"

field() {
  aws ssm get-command-invocation --command-id "$command" --instance-id "$instance" --query "$1" --output text
}

deadline=$((SECONDS + WAIT_SECONDS))
status=Pending
while [ "$SECONDS" -lt "$deadline" ]; do
  sleep "$POLL_SECONDS"
  # Right after sending, the server's side of the command may not exist yet.
  status="$(field Status 2>/dev/null)" || continue
  case "$status" in Pending | InProgress | Delayed) ;; *) break ;; esac
done

field StandardOutputContent || true
field StandardErrorContent >&2 || true
echo "server: $status, exit code $(field ResponseCode || true)"
[ "$status" = Success ]

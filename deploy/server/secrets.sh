#!/usr/bin/env bash
# On the PC: put this deployment's secrets in Parameter Store, or remove them (002 D7).
# They are not in Terraform, so terraform destroy does not delete them.
#
#   deploy/server/secrets.sh put      # asks for the Gemini key, makes the rest up
#   deploy/server/secrets.sh webhook  # the Slack address in deploy/.env.slack_webhook (003 D7)
#   deploy/server/secrets.sh names    # what is there, without values
#   deploy/server/secrets.sh delete
#
# `webhook` can be run again with a new address, also while the server runs: only the
# alert's Lambda function reads it. `put` refuses if there are some already: a new POSTGRES_PASSWORD would lock a running
# server out of its own database. The demo page's password is kept in deploy/.env.server_password
# (ignored by git), because the store only gets its hash.
set -euo pipefail
cd "$(dirname "$0")/.."
export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-ap-southeast-2}"
export MSYS_NO_PATHCONV=1 # Git Bash would turn /shopping-agent into a Windows path
path=/shopping-agent
alert_path=/shopping-agent-alert # infra/alert.tf

# Secrets only: Terraform made the alert's state, a plain String, and removes it.
names() { aws ssm get-parameters-by-path --path "$1" --parameter-filters Key=Type,Values=SecureString --query 'Parameters[].Name' --output text | tr '\t' '\n' | tr -d '\r'; }
random() { openssl rand -base64 32 | tr '+/' '-_' | tr -d '\r'; } # openssl on Windows ends lines with CR
# <full name> <what the value has to look like> [option of put-parameter]
store() { # value on stdin, then in a file only the owner can read: on no command line
  local name="$1" expected="$2" value
  shift 2
  IFS= read -r value || true # a file without a line break at its end
  value="${value%$'\r'}"
  [[ "$value" =~ $expected ]] || { echo "$name: empty, or a character that is not expected" >&2; exit 1; }
  printf '{"Name":"%s","Type":"SecureString","Value":"%s"}' "$name" "$value" >.env.put
  aws ssm put-parameter --cli-input-json file://.env.put "$@" >/dev/null
  echo "put $name"
}
put() { store "$path/$1" '^[A-Za-z0-9_=.$/-]+$'; }

umask 077
trap 'rm -f .env.put' EXIT

case "${1:-}" in
put)
  there="$(names "$path")"
  [ -z "$there" ] || { echo "secrets exist already; delete them first" >&2; exit 1; }
  if [ -z "${GEMINI_API_KEY:-}" ]; then
    read -rsp "Gemini API key, a new one for this server: " GEMINI_API_KEY
    echo
  fi
  random >.env.server_password
  put GEMINI_API_KEY <<<"$GEMINI_API_KEY"
  put DEMO_USER <<<demo
  docker run --rm -i caddy:2-alpine caddy hash-password <.env.server_password | put DEMO_PASSWORD_HASH
  for name in DEMO_SHOP_PASSWORD POSTGRES_PASSWORD DJANGO_SECRET_KEY ENCRYPTION_KEY; do
    random | put "$name"
  done
  ;;
webhook)
  store "$alert_path/slack_webhook" '^https://hooks\.slack\.com/[A-Za-z0-9/]+$' --overwrite <.env.slack_webhook
  ;;
names)
  names "$path"
  names "$alert_path"
  ;;
delete)
  # On lines of their own: a failure here has to stop the script.
  there="$(names "$path")"
  there+=" $(names "$alert_path")"
  for name in $there; do
    aws ssm delete-parameter --name "$name"
    echo "deleted $name"
  done
  ;;
*)
  echo "usage: secrets.sh put | webhook | names | delete" >&2
  exit 2
  ;;
esac

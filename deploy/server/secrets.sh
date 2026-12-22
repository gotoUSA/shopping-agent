#!/usr/bin/env bash
# On the PC: put this deployment's secrets in Parameter Store, or remove them (002 D7).
# They are not in Terraform, so terraform destroy does not delete them.
#
#   deploy/server/secrets.sh put      # asks for the Gemini key, makes the rest up
#   deploy/server/secrets.sh names    # what is there, without values
#   deploy/server/secrets.sh delete
#
# `put` refuses if there are some already: a new POSTGRES_PASSWORD would lock a running
# server out of its own database. The demo page's password is kept in deploy/.env.server_password
# (ignored by git), because the store only gets its hash.
set -euo pipefail
cd "$(dirname "$0")/.."
export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-ap-southeast-2}"
export MSYS_NO_PATHCONV=1 # Git Bash would turn /shopping-agent into a Windows path
path=/shopping-agent

names() { aws ssm get-parameters-by-path --path "$path" --query 'Parameters[].Name' --output text | tr '\t' '\n' | tr -d '\r'; }
random() { openssl rand -base64 32 | tr '+/' '-_' | tr -d '\r'; } # openssl on Windows ends lines with CR
put() { # value on stdin, then in a file only the owner can read: on no command line
  local value
  IFS= read -r value
  [[ "$value" =~ ^[A-Za-z0-9_=.$/-]+$ ]] || { echo "$1: empty, or a character that is not expected" >&2; exit 1; }
  printf '{"Name":"%s/%s","Type":"SecureString","Value":"%s"}' "$path" "$1" "$value" >.env.put
  aws ssm put-parameter --cli-input-json file://.env.put >/dev/null
  echo "put $path/$1"
}

case "${1:-}" in
put)
  there="$(names)"
  [ -z "$there" ] || { echo "secrets exist already; delete them first" >&2; exit 1; }
  umask 077
  trap 'rm -f .env.put' EXIT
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
names) names ;;
delete)
  there="$(names)" # on its own line: a failure here has to stop the script
  for name in $there; do
    aws ssm delete-parameter --name "$name"
    echo "deleted $name"
  done
  ;;
*)
  echo "usage: secrets.sh put | names | delete" >&2
  exit 2
  ;;
esac

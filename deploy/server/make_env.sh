#!/usr/bin/env bash
# Write deploy/.env from Parameter Store (002 D7). Prints names, never values.
# A second run fetches changed secrets and keeps the agent version that is running;
# `docker compose up -d` then restarts what uses them. Two live in the
# database as well: DEMO_SHOP_PASSWORD (then run set_demo_password.sh) and
# POSTGRES_PASSWORD (do not change it on a running server).
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
. "${CONF:-/etc/shopping-agent.conf}"
SECRETS=(DEMO_USER DEMO_PASSWORD_HASH DEMO_SHOP_PASSWORD GEMINI_API_KEY POSTGRES_PASSWORD DJANGO_SECRET_KEY ENCRYPTION_KEY)

agent_tag="$(sed -n 's/^AGENT_TAG=//p' .env 2>/dev/null || true)"

# In a variable, not a file. No value has a tab or a line break in it.
found="$(aws ssm get-parameters-by-path --path "$PARAMETER_PATH" --with-decryption \
  --query 'Parameters[].[Name,Value]' --output text)"

umask 077
trap 'rm -f .env.next' EXIT
{
  echo "AGENT_IMAGE=$AGENT_IMAGE"
  echo "AGENT_TAG=${agent_tag:-$FIRST_AGENT_TAG}"
  echo "SHOP_IMAGE=shop"
  echo "SHOP_TAG=$SHOP_TAG"
  echo "SITE_ADDRESS=$SITE_ADDRESS"
  echo "BIND_ADDRESS=0.0.0.0"
  echo "STATUS_DIR=/run/shopping-agent" # in memory; check.tmpfiles.conf makes it
  # Empty on purpose: this server never talks to the real Toss.
  echo "TOSS_CLIENT_KEY="
  echo "TOSS_SECRET_KEY="
  for name in "${SECRETS[@]}"; do
    value="$(sed -n "s|^$PARAMETER_PATH/$name	||p" <<<"$found")"
    [ -n "$value" ] || { echo "$PARAMETER_PATH/$name is missing" >&2; exit 1; }
    [[ "$value" != *\'* ]] || { echo "$name has a ' in it, which .env cannot hold" >&2; exit 1; }
    echo "$name='$value'"
  done
} >.env.next
mv .env.next .env
echo "deploy/.env: ${SECRETS[*]}"

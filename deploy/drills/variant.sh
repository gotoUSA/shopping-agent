#!/usr/bin/env bash
# Make a new version of a built agent image without a commit, for local drills.
#
#   deploy/drills/variant.sh good   <base tag> <new tag>   # same code, new version (E2)
#   deploy/drills/variant.sh broken <base tag> <new tag>   # /healthz answers 500 (E1)
#
# On the server the same drills push real commits instead (002 D8).
set -euo pipefail
kind="${1:?good|broken}"; base="${2:?base tag}"; new="${3:?new tag}"
image="${AGENT_IMAGE:-shopping-agent}"
{
  echo "FROM $image:$base"
  echo "ENV AGENT_VERSION=$new"
  if [ "$kind" = broken ]; then
    # The handler raises: the page still works, only the health check fails.
    echo 'USER root'
    echo 'RUN python -c "import pathlib; p=pathlib.Path(\"/app/app/main.py\"); s=p.read_text(); t=s.replace(\"request.app.state.shop.is_up(\", \"request.app.state.shop.is_upp(\"); assert s!=t; p.write_text(t)"'
    echo 'USER agent'
  fi
} | docker build -q -t "$image:$new" - >/dev/null
echo "$image:$new"

#!/usr/bin/env bash
# Build an image from the committed files of a repository, tagged with the commit.
#
#   deploy/build.sh agent
#   deploy/build.sh shop <path to the shop repository>
#
# Prints the tag. Uncommitted changes are not in the image.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo="$here/.."

case "${1:-}" in
agent)
  tag="$(git -C "$repo" rev-parse --short=12 HEAD)"
  git -C "$repo" archive HEAD |
    docker build -q -t "${AGENT_IMAGE:-shopping-agent}:$tag" --build-arg "GIT_SHA=$tag" - >/dev/null
  ;;
shop)
  shop="${2:?path to the shop repository}"
  tag="$(git -C "$shop" rev-parse --short=12 HEAD)"
  # The Dockerfile lives here, not in the shop, so it is added to the archive.
  (cd "$here" && git --git-dir="$(git -C "$shop" rev-parse --absolute-git-dir)" \
    archive --add-file=shop.Dockerfile HEAD) |
    docker build -q -t "${SHOP_IMAGE:-shop}:$tag" -f shop.Dockerfile - >/dev/null
  ;;
*)
  echo "usage: build.sh agent | build.sh shop <path>" >&2
  exit 2
  ;;
esac
echo "$tag"

#!/bin/bash
# Builds one AerPlay package in a container of the system it is for.
#
#   scripts/package.sh fedora44|debian13|ubuntu26.04
#
# The package lands in dist/. Needs podman and an internet connection. The Python
# libraries that go inside (requirements.txt) are the newest that fit, so building
# again also brings a newer yt-dlp.
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
TARGET="${1:-}"

case "$TARGET" in
    fedora44)    IMAGE=registry.fedoraproject.org/fedora:44 ;;
    debian13)    IMAGE=docker.io/library/debian:trixie ;;
    ubuntu26.04) IMAGE=docker.io/library/ubuntu:26.04 ;;
    *) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

mkdir -p "$HERE/dist"
podman run --rm --security-opt label=disable \
    -v "$HERE:/src:ro" -v "$HERE/dist:/dist" \
    -e TARGET="$TARGET" "$IMAGE" bash /src/scripts/build-in-container.sh

#!/bin/bash
# Tries a download from dist/ in a fresh container, off-screen.
#
#   scripts/test-package.sh fedora44|debian13|ubuntu26.04                     that system's package
#   scripts/test-package.sh SYSTEM appimage|tar.gz                            a self-contained one,
#                                                on one of the three above, or arch
#
# Checks `aerplay help`, that the videos on a small test page are found, that web pages are
# in their sandbox, and that the window opens. Pictures of the window are saved in dist/test/.
# No TV is involved: the container cannot see the network's.
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
TARGET="${1:-}"
FORMAT="${2:-package}"
VERSION=$(cat "$HERE/VERSION")
case "$TARGET" in
    fedora44)    IMAGE=registry.fedoraproject.org/fedora:44; PACKAGE=aerplay-$VERSION-1.fc44.x86_64.rpm ;;
    debian13)    IMAGE=docker.io/library/debian:trixie; PACKAGE=aerplay_$VERSION-1~debian13_amd64.deb ;;
    ubuntu26.04) IMAGE=docker.io/library/ubuntu:26.04; PACKAGE=aerplay_$VERSION-1~ubuntu26.04_amd64.deb ;;
    arch)        IMAGE=docker.io/library/archlinux:latest; PACKAGE= ;;
    *) TARGET= ;;
esac
case "$FORMAT" in
    package)  ;;
    appimage) PACKAGE=AerPlay-$VERSION-x86_64.AppImage ;;
    tar.gz)   PACKAGE=aerplay-$VERSION-x86_64.tar.gz ;;
    *) TARGET= ;;
esac
if [ -z "$TARGET" ] || [ -z "$PACKAGE" ]; then sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 2; fi
mkdir -p "$HERE/dist/test"
sed -n 's/^yt-dlp==//p' "$HERE/constraints.txt" > "$HERE/tests/yt-dlp-version"
# WebKit puts each page in a sandbox of its own, which it can only set up inside a
# container that is allowed to make namespaces. An AppImage mounts itself with FUSE.
podman run --rm --shm-size=1g --security-opt label=disable --security-opt seccomp=unconfined \
    --security-opt unmask=ALL --cap-add SYS_ADMIN,NET_ADMIN,SYS_RESOURCE --device /dev/fuse \
    -v "$HERE/dist/$PACKAGE:/tmp/$PACKAGE:ro" -v "$HERE/dist/test:/shots" -v "$HERE/tests:/tests:ro" \
    -e TARGET="$TARGET" -e FORMAT="$FORMAT" -e PACKAGE="/tmp/$PACKAGE" "$IMAGE" bash /tests/package-in-container.sh

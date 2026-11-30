#!/usr/bin/env bash
# Builds ONE Linux binary that runs on (almost) every distro, using Docker.
#
# It runs build.sh inside a Debian 11 "bullseye" container (glibc 2.31), so
# the result runs on any x86_64 Linux with glibc 2.31 or newer:
#   Ubuntu 20.04/22.04/24.04+, Debian 11/12+, Fedora 32+, RHEL/Rocky/Alma 9+, Mint 20+ ...
# Not: CentOS/RHEL 8 (glibc 2.28) -- use ./run.sh there instead.
#
# Usage:  ./build-linux-portable.sh        (needs Docker; works from Linux,
#                                           macOS or Windows Git Bash/WSL)
# Output: dist/GoProAgent/
set -euo pipefail
cd "$(dirname "$0")"

IMAGE="${BUILD_IMAGE:-python:3.12-bullseye}"
HOST_UID="$(id -u 2>/dev/null || echo 1000)"
HOST_GID="$(id -g 2>/dev/null || echo 1000)"

# Git Bash on Windows rewrites "/src"-style paths unless told not to.
export MSYS_NO_PATHCONV=1

echo "Building in $IMAGE (glibc 2.31) ..."
docker run --rm --platform linux/amd64 \
  -v "$(pwd)":/src -w /src \
  -e BUILD_VENV=/tmp/venv-build \
  "$IMAGE" bash -c "
    set -e
    # Tk runtime for the window (the python image ships _tkinter; make sure libs are present).
    apt-get update -qq && apt-get install -y -qq --no-install-recommends tk >/dev/null
    # Piped (not copied elsewhere) so build.sh still runs from /src; sed
    # tolerates a CRLF checkout made on Windows.
    sed 's/\r\$//' build.sh | bash -s
    chown -R $HOST_UID:$HOST_GID dist build GoProAgent.spec 2>/dev/null || true
  "

echo
echo "Portable Linux build ready: dist/GoProAgent/  (copy the whole folder)"

#!/usr/bin/env bash
# Builds the ONE file to send people: dist/GoProAgent-Setup-<version>-linux-x86_64
# Running it installs the agent for that user and starts it.
#
# PORTABILITY: a PyInstaller binary only runs on Linux systems whose glibc is
# the SAME OR NEWER than the one it was built on. Building on Ubuntu 24.04
# gives a binary that fails on 22.04/20.04 with "GLIBC_2.38 not found".
# For one binary that runs on (almost) every distro, use
#     ./build-linux-portable.sh
# which runs this script inside an old Debian (glibc 2.31) container: the
# result runs on Ubuntu 20.04+, Debian 11+, Fedora 32+, RHEL/Rocky 9+.
#
# No build needed at all?  ./run.sh starts the agent straight from source.
#
# Usage:  ./build.sh
# Env:    BUILD_VENV  virtualenv to build in (default: .venv-build)
set -euo pipefail
cd "$(dirname "$0")"

VENV="${BUILD_VENV:-.venv-build}"

if [ ! -x "$VENV/bin/python" ]; then
  PY=""
  for cand in python3.12 python3.13 python3.11 python3.10 python3.14 python3.9 python3; do
    if command -v "$cand" >/dev/null 2>&1 &&
       "$cand" -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>/dev/null; then
      PY="$cand"; break
    fi
  done
  if [ -z "$PY" ]; then
    echo "ERROR: Python 3.9+ not found (Ubuntu/Debian: sudo apt install python3 python3-venv)."
    exit 1
  fi
  echo "Creating $VENV with $PY ($("$PY" --version 2>&1)) ..."
  "$PY" -m venv "$VENV" || {
    echo "ERROR: could not create a venv. On Ubuntu/Debian: sudo apt install python3-venv"
    exit 1
  }
fi
PY="$VENV/bin/python"
echo "Using Python: $PY ($("$PY" --version 2>&1))"

if ! "$PY" -c "import tkinter" >/dev/null 2>&1; then
  echo
  echo "ERROR: tkinter isn't available for $PY, so the binary would have no window."
  echo "  Debian/Ubuntu:  sudo apt install python3-tk   (or python3.X-tk for your version)"
  echo "  Fedora:         sudo dnf install python3-tkinter"
  echo "  Arch:           sudo pacman -S tk"
  echo "Then delete $VENV and re-run this script."
  exit 1
fi

"$PY" -m pip install --disable-pip-version-check --upgrade pip pyinstaller
"$PY" -m pip install --disable-pip-version-check -r requirements.txt "pillow>=10"

# Builds the app, bundles ffmpeg (downloads a static build if you didn't put an
# ffmpeg binary next to this script) and packs it all into ONE file:
#   dist/GoProAgent-Setup-<version>-linux-x86_64
"$PY" build_dist.py "$@"

GLIBC="$(ldd --version 2>/dev/null | head -1 | grep -oE '[0-9]+\.[0-9]+$' || echo '?')"
echo
echo "Built against glibc $GLIBC: runs on Linux systems with glibc $GLIBC or newer."
echo "Send people the single file dist/GoProAgent-Setup-*-linux-x86_64"
echo "(they run: chmod +x GoProAgent-Setup-*  then  ./GoProAgent-Setup-*)"

#!/usr/bin/env bash
# Start the GoPro agent from source on Linux or macOS -- no build needed.
#
#   ./run.sh               window if a display is available, console otherwise
#   ./run.sh --headless    console only (servers, SSH, systemd)
#
# First run creates .venv and installs the (small) dependencies; later runs
# start straight away. Works with any Python 3.9 or newer.
set -euo pipefail
cd "$(dirname "$0")"

MIN_MINOR=9  # Python 3.9+

find_python() {
  for cand in python3.13 python3.12 python3.11 python3.10 python3.14 python3.9 python3 python; do
    if command -v "$cand" >/dev/null 2>&1 &&
       "$cand" -c "import sys; sys.exit(0 if sys.version_info >= (3, $MIN_MINOR) else 1)" 2>/dev/null; then
      echo "$cand"; return 0
    fi
  done
  return 1
}

venv_ok() {
  [ -x ".venv/bin/python" ] && .venv/bin/python -c "import sys; sys.exit(0 if sys.version_info >= (3, $MIN_MINOR) else 1)" 2>/dev/null
}

if ! venv_ok; then
  if [ -d ".venv" ]; then
    # e.g. a .venv copied from Windows (has Scripts\ instead of bin/) or from another machine.
    echo "Existing .venv is not usable on this machine -- recreating it."
    rm -rf .venv
  fi
  if ! PY="$(find_python)"; then
    echo "ERROR: Python 3.$MIN_MINOR or newer is required but was not found."
    echo "  Ubuntu/Debian:  sudo apt install python3 python3-venv"
    echo "  Fedora/RHEL:    sudo dnf install python3"
    echo "  macOS:          brew install python   (or https://www.python.org/downloads/)"
    exit 1
  fi
  echo "Creating .venv with $PY ($("$PY" --version 2>&1)) ..."
  if ! "$PY" -m venv .venv; then
    rm -rf .venv
    echo
    echo "ERROR: could not create a virtual environment."
    echo "  On Ubuntu/Debian install the venv module first, then run this again:"
    echo "    sudo apt install python3-venv"
    echo "  (if that's not enough: sudo apt install python$("$PY" -c 'import sys;print(f"{sys.version_info[0]}.{sys.version_info[1]}")')-venv)"
    exit 1
  fi
  rm -f .venv/.deps-installed
fi

PY=".venv/bin/python"
# Reinstall dependencies only when requirements.txt changed.
STAMP=".venv/.deps-installed"
if [ ! -f "$STAMP" ] || [ requirements.txt -nt "$STAMP" ]; then
  echo "Installing dependencies ..."
  "$PY" -m pip install --disable-pip-version-check -q --upgrade pip || true
  "$PY" -m pip install --disable-pip-version-check -q -r requirements.txt
  # Optional, for the "Test camera" window only.
  "$PY" -m pip install --disable-pip-version-check -q "pillow>=10" ||
    echo "NOTE: Pillow could not be installed -- everything works except the 'Test camera' preview window."
  touch "$STAMP"
fi

if ! "$PY" -c "import tkinter" >/dev/null 2>&1; then
  echo "NOTE: tkinter is missing, so the agent runs in this terminal without a window."
  echo "      For the window: sudo apt install python3-tk  (Fedora: python3-tkinter), then rerun."
fi
if ! command -v ffmpeg >/dev/null 2>&1 && [ ! -e ffmpeg ] && [ -z "${FFMPEG_PATH:-}" ]; then
  echo "NOTE: ffmpeg not found -- recording works, but live preview and the browser-friendly"
  echo "      copies need it:  sudo apt install ffmpeg"
fi

exec "$PY" launcher.py "$@"

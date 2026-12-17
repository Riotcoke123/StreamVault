#!/usr/bin/env bash
# StreamVault launcher for macOS / Linux
set -e
cd "$(dirname "$0")"
command -v python3 >/dev/null || { echo "Python 3.10+ is required"; exit 1; }
command -v ffmpeg >/dev/null || echo "WARNING: ffmpeg not found (macOS: brew install ffmpeg, Debian/Ubuntu: sudo apt install ffmpeg)"
if [ ! -x .venv/bin/python ]; then
  echo "First run: setting up..."
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip >/dev/null
  .venv/bin/python -m pip install -r requirements.txt
fi
# keep yt-dlp current - sites change often and old versions break
.venv/bin/python -m pip install -q -U "yt-dlp[default,curl-cffi]" >/dev/null 2>&1 || true
# make sure newly added packages are installed in an existing setup
.venv/bin/python -m pip install -q -r requirements.txt >/dev/null 2>&1 || true
exec .venv/bin/python streamvault.py "$@"

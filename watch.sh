#!/usr/bin/env bash
# StreamVault live monitor: checks your channels nonstop and starts recording
# automatically the moment one goes live. Restarts itself if it ever crashes.
cd "$(dirname "$0")"
while true; do
  ./start.sh watch "$@"
  code=$?
  [ "$code" -eq 0 ] && exit 0          # stopped on purpose (Ctrl+C)
  [ "$code" -eq 3 ] && exit 3          # no channels to watch
  echo "Monitor stopped unexpectedly (code $code). Restarting in 30s - Ctrl+C to quit."
  sleep 30
done

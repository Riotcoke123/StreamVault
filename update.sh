#!/usr/bin/env bash
# Safe StreamVault update (Docker).
#
#   bash update.sh            get the new code (git pull, if this folder is a git clone), build it while the current version keeps
#                             recording, then switch over once nothing is recording,
#                             downloading or uploading (the switch itself takes seconds)
#   ./update.sh --max-wait=60 same, but switch after 60 minutes even if a stream is still live
#   ./update.sh --now         switch right away
#
# Switching while something is recording is safe too: the recording is saved as an MP4 part,
# and recording carries on in a new part as soon as the new version starts (a few seconds of the
# stream are missed). Unfinished uploads run again after the switch. Your ./storage folder
# (recordings, archive, accounts, Activity log) is never touched by an update.
set -euo pipefail
cd "$(dirname "$0")"

NOW=0
MAXWAIT=0          # minutes; 0 = wait as long as it takes
for a in "$@"; do
  case "$a" in
    --now) NOW=1 ;;
    --max-wait=*) MAXWAIT="${a#*=}" ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "Unknown option: $a (try --help)"; exit 1 ;;
  esac
done

if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi
STATUS="storage/data/status.json"

field() {  # field NAME -> number from status.json (0 if StreamVault isn't running / file is stale)
  [ -f "$STATUS" ] || { echo 0; return; }
  local age=$(( $(date +%s) - $(stat -c %Y "$STATUS" 2>/dev/null || echo 0) ))
  [ "$age" -le 60 ] || { echo 0; return; }
  grep -o "\"$1\": *[0-9]*" "$STATUS" | grep -o '[0-9]*$' || echo 0
}

if [ -d .git ]; then
  echo "== Getting the new code"
  git pull --ff-only
else
  echo "== Not a git folder: using the code already in this folder (copy the new files in first)"
fi
echo "== Building the new version (the current one keeps recording meanwhile)"
$DC build

if [ "$NOW" -eq 0 ]; then
  start=$(date +%s)
  while [ "$(field busy)" -gt 0 ]; do
    if [ "$MAXWAIT" -gt 0 ] && [ $(( $(date +%s) - start )) -ge $(( MAXWAIT * 60 )) ]; then
      echo "== Waited ${MAXWAIT} min: switching now (active recordings are saved and carry on right after)"
      break
    fi
    echo "$(date +%H:%M:%S)  waiting: $(field recording) recording, $(field downloads) downloading, $(field uploads) uploading  (Ctrl+C to cancel, or run with --now)"
    sleep 30
  done
fi

echo "== Switching to the new version"
$DC up -d
echo "== Done. Watch it start with:  $DC logs -f"

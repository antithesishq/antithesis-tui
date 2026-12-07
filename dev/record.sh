#!/usr/bin/env bash
# Record a finished run's data so dev/replay.sh can play it back as if live.
#   dev/record.sh <run_id> [dir]     (default dir: dev/fixtures/<run_id>)
set -euo pipefail
R=$1; D=${2:-"$(dirname "$0")/fixtures/$R"}; mkdir -p "$D"
snouty --json runs show "$R" > "$D/show.json"
snouty --json runs properties "$R" > "$D/props.ndjson"
snouty --json runs build-logs "$R" > "$D/build.ndjson"
snouty --json runs search "$R" 'filter(ev => ev.antithesis_setup)' -n 5 > "$D/setup.ndjson"
echo "recorded to $D"

#!/usr/bin/env bash
# Replay a recorded run through atui on a compressed ~80s timeline:
# starting → build → in_progress (streamed verdicts) → completed.
#   dev/replay.sh <run_id>           (record it first with dev/record.sh)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
R=$1; export FAKE_DIR="$here/fixtures/$R"
[ -f "$FAKE_DIR/show.json" ] || { echo "no fixtures; run dev/record.sh $R" >&2; exit 1; }
touch "$FAKE_DIR/t0"
ATUI_SNOUTY="$here/fake_snouty.py" ATUI_POLL_SCALE=0.15 exec uv run --project "$here/.." atui "$R"

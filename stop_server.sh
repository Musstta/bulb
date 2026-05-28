#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIDFILE="$DIR/server.pid"
APP_CMD="$DIR/.venv/bin/python $DIR/app.py"

PIDS=()
if [[ -f "$PIDFILE" ]]; then
  PIDS+=("$(cat "$PIDFILE")")
fi
while IFS= read -r pid; do
  [[ -n "$pid" ]] && PIDS+=("$pid")
done < <(pgrep -f "$APP_CMD" || true)

if [[ ${#PIDS[@]} -eq 0 ]]; then
  echo "No running Flask MIoT server found."
  rm -f "$PIDFILE"
  exit 0
fi

UNIQUE_PIDS="$(printf '%s\n' "${PIDS[@]}" | awk '!seen[$0]++')"
while IFS= read -r PID; do
  [[ -z "$PID" ]] && continue
  if kill -0 "$PID" 2>/dev/null; then
    echo "Stopping Flask MIoT server (PID $PID)..."
    kill "$PID"
  fi
done <<<"$UNIQUE_PIDS"

rm -f "$PIDFILE"
echo "Stopped."

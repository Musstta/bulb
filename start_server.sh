#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIDFILE="$DIR/server.pid"
LOGFILE="$DIR/server.log"
PYTHON="$DIR/.venv/bin/python"
APP_CMD="$PYTHON $DIR/app.py"

if [[ ! -x "$PYTHON" ]]; then
  echo "Virtualenv python not found at $PYTHON"
  exit 1
fi

RUNNING_PID="$(pgrep -f "$APP_CMD" | head -n 1 || true)"
if [[ -n "$RUNNING_PID" ]] && kill -0 "$RUNNING_PID" 2>/dev/null; then
  echo "$RUNNING_PID" >"$PIDFILE"
  echo "Server already running with PID $RUNNING_PID."
  exit 0
fi

cd "$DIR"
echo "Starting Flask MIoT server..."
FLASK_DEBUG=0 nohup "$PYTHON" app.py >> "$LOGFILE" 2>&1 &

NEW_PID=""
for _ in {1..20}; do
  NEW_PID="$(pgrep -f "$APP_CMD" | head -n 1 || true)"
  if [[ -n "$NEW_PID" ]] && kill -0 "$NEW_PID" 2>/dev/null; then
    break
  fi
  sleep 0.2
done
if [[ -z "$NEW_PID" ]]; then
  echo "Failed to detect running server process. Check logs: $LOGFILE"
  exit 1
fi
echo "$NEW_PID" >"$PIDFILE"
echo "Started PID $NEW_PID. Logs: $LOGFILE"

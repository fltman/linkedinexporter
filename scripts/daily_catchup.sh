#!/bin/bash
# Daily LinkedIn catch-up. Kept deliberately small: the export stops as soon as
# it reaches posts already in the database, so a normal day is a handful of
# scrolls. Scheduled via launchd - see scripts/install_schedule.sh.

set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$PROJECT_DIR/venv/bin/python"
LOG_DIR="$PROJECT_DIR/logs"
LOG_FILE="$LOG_DIR/catchup-$(date +%Y-%m).log"
mkdir -p "$LOG_DIR"

notify() {
    /usr/bin/osascript -e "display notification \"$1\" with title \"LinkedIn Archive\"" 2>/dev/null || true
}

# Jitter up to 45 minutes so runs do not land on the same clock minute daily.
if [ "${NO_JITTER:-0}" != "1" ]; then
    sleep $((RANDOM % 2700))
fi

echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) starting catch-up ===" >> "$LOG_FILE"
"$PYTHON" "$PROJECT_DIR/linkedin_exporter.py" export \
    --headless --max-scrolls "${MAX_SCROLLS:-15}" >> "$LOG_FILE" 2>&1
status=$?
# Keep the format reference's snapshot counts honest after a successful run.
if [ $status -eq 0 ]; then
    "$PYTHON" "$PROJECT_DIR/linkedin_exporter.py" docs >> "$LOG_FILE" 2>&1
fi

echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) finished, exit $status ===" >> "$LOG_FILE"

if [ $status -eq 2 ]; then
    notify "Session expired - run: linkedin_exporter.py login"
elif [ $status -eq 3 ]; then
    # A live browser holds the profile; a stale lock is cleared automatically.
    notify "Skipped: browser profile in use. Close the Chromium window."
elif [ $status -eq 4 ]; then
    notify "No posts recognised - wrong profile URL or LinkedIn changed its page. See logs/"
elif [ $status -ne 0 ]; then
    notify "Catch-up failed (exit $status) - see logs/"
fi
exit $status

#!/bin/bash
# Install (or reinstall) the daily catch-up as a launchd user agent.
#
#   ./scripts/install_schedule.sh            install / reinstall
#   ./scripts/install_schedule.sh --remove   uninstall
#   ./scripts/install_schedule.sh --run-now  trigger one run immediately

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.andersbjarby.linkedin-archive"
AGENT_DIR="$HOME/Library/LaunchAgents"
TARGET="$AGENT_DIR/$LABEL.plist"
DOMAIN="gui/$(id -u)"

case "${1:-}" in
  --remove)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$TARGET"
    echo "Removed $LABEL"
    exit 0
    ;;
  --run-now)
    launchctl kickstart -k "$DOMAIN/$LABEL"
    echo "Triggered $LABEL (note: the wrapper still applies its jitter delay)"
    exit 0
    ;;
esac

if [ ! -x "$PROJECT_DIR/venv/bin/python" ]; then
    echo "error: $PROJECT_DIR/venv/bin/python not found" >&2
    exit 1
fi

mkdir -p "$AGENT_DIR" "$PROJECT_DIR/logs"
sed "s|__PROJECT_DIR__|$PROJECT_DIR|g" \
    "$PROJECT_DIR/scripts/$LABEL.plist" > "$TARGET"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$TARGET"
launchctl enable "$DOMAIN/$LABEL"

echo "Installed $TARGET"
echo "Runs daily at 08:20 plus up to 45 min jitter."
echo "Check with:  launchctl print $DOMAIN/$LABEL | head -20"
echo "Logs:        $PROJECT_DIR/logs/"

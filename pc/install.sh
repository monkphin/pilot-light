#!/usr/bin/env bash
# Installs pilot-light-agent into $HOME only. Same script works on Bazzite and SteamOS:
# nothing touches the read-only root, so OS updates (and the OS swap) don't wipe it.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$HOME/.local/share/pilot-light"
UNIT_DIR="$HOME/.config/systemd/user"
CONF_DIR="$HOME/.config/pilot-light"

command -v python3 >/dev/null || { echo "python3 not found"; exit 1; }

mkdir -p "$APP_DIR" "$UNIT_DIR" "$CONF_DIR"
install -m 0755 "$HERE/pilot_light_agent.py" "$APP_DIR/pilot_light_agent.py"
install -m 0644 "$HERE/pilot-light-agent.service" "$UNIT_DIR/pilot-light-agent.service"

if [ ! -f "$CONF_DIR/env" ]; then
  # Random token so randoms on your LAN can't read your stats. The Pi gets a copy.
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  cat > "$CONF_DIR/env" <<EOF
PILOTLIGHT_AGENT_PORT=9876
PILOTLIGHT_AGENT_INTERVAL=2
PILOTLIGHT_AGENT_TOKEN=$TOKEN
EOF
  chmod 600 "$CONF_DIR/env"
  echo "Generated token in $CONF_DIR/env"
fi

systemctl --user daemon-reload
systemctl --user enable pilot-light-agent.service
systemctl --user restart pilot-light-agent.service   # restart, so re-running this picks up a new version

# Start at boot, not only after login (sudo needed once).
if ! loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes; then
  echo "Enabling linger so the agent starts at boot (asks for your password)..."
  sudo loginctl enable-linger "$USER"
fi

sleep 3
TOKEN_VAL="$(grep '^PILOTLIGHT_AGENT_TOKEN=' "$CONF_DIR/env" | cut -d= -f2-)"
PORT_VAL="$(grep '^PILOTLIGHT_AGENT_PORT=' "$CONF_DIR/env" | cut -d= -f2-)"
echo "--- health check ---"
curl -s -H "X-Token: $TOKEN_VAL" "http://127.0.0.1:${PORT_VAL:-9876}/health" && echo
echo "Full output:  curl -s -H 'X-Token: <token>' http://127.0.0.1:${PORT_VAL:-9876}/stats | python3 -m json.tool"
echo "Logs:         journalctl --user -u pilot-light-agent -f"

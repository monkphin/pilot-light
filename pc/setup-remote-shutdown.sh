#!/usr/bin/env bash
# Run ON THE PC (Bazzite / SteamOS) as your normal user. Lets the Pi shut the PC down cleanly
# and do NOTHING else:
#   * an SSH key that can only ever run "systemctl poweroff" (forced command, no shell, no tunnels)
#   * a sudo rule allowing exactly that one command without a password
#   * optional: key only accepted from the Pi's IP
#
# Usage:  ./setup-remote-shutdown.sh "ssh-ed25519 AAAA... pilot-light@pi" [PI_IP]
set -euo pipefail

PUBKEY="${1:?usage: setup-remote-shutdown.sh PUBLIC-KEY-FROM-THE-PI-IN-QUOTES [PI_IP]}"
PI_IP="${2:-}"
case "$PUBKEY" in
  ssh-ed25519\ *) ;;
  *) echo "That doesn't look like an ed25519 public key."; exit 1 ;;
esac

SYSTEMCTL="$(command -v systemctl)"
ME="$(id -un)"

echo "==> sudo rule: $ME may run '$SYSTEMCTL poweroff' without a password (nothing else)"
TMP="$(mktemp)"
echo "$ME ALL=(root) NOPASSWD: $SYSTEMCTL poweroff" > "$TMP"
sudo visudo -cf "$TMP"
sudo install -m 0440 -o root -g root "$TMP" /etc/sudoers.d/pilot-light-poweroff
rm -f "$TMP"

echo "==> authorized_keys entry (forced command)"
mkdir -p ~/.ssh && chmod 700 ~/.ssh
touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys
OPTS="command=\"sudo -n $SYSTEMCTL poweroff\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty"
[ -n "$PI_IP" ] && OPTS="from=\"$PI_IP\",$OPTS"
KEYBODY="$(echo "$PUBKEY" | awk '{print $2}')"
if grep -qF "$KEYBODY" ~/.ssh/authorized_keys; then
  grep -vF "$KEYBODY" ~/.ssh/authorized_keys > ~/.ssh/authorized_keys.tmp || true
  mv ~/.ssh/authorized_keys.tmp ~/.ssh/authorized_keys
  chmod 600 ~/.ssh/authorized_keys
fi
echo "$OPTS $PUBKEY" >> ~/.ssh/authorized_keys

echo "==> SSH server on"
sudo systemctl enable --now sshd 2>/dev/null || sudo systemctl enable --now ssh

if command -v firewall-cmd >/dev/null 2>&1 && sudo firewall-cmd --state >/dev/null 2>&1; then
  echo "==> firewalld: allowing ssh and the stats agent port (9876)"
  sudo firewall-cmd --permanent --add-service=ssh >/dev/null
  sudo firewall-cmd --permanent --add-port=9876/tcp >/dev/null
  sudo firewall-cmd --reload >/dev/null
fi

cat <<EOF

Done. On the Pi, make sure 'PC username for clean remote shutdown' is: $ME
  (sudo pilot-light configure, then sudo systemctl restart pilot-light-core)
Then test from the phone UI: Power -> Shut down cleanly.

Notes:
 * SteamOS: if your user has no password yet, set one first with 'passwd' (sudo needs it).
 * SteamOS can reset files outside /home on big updates. If clean shutdown stops working
   after an update, just run this script again.
 * Password SSH logins are still allowed by this script. Consider turning them off
   (PasswordAuthentication no) if you don't use them.
EOF

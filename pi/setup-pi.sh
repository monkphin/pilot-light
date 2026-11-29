#!/usr/bin/env bash
# pilot-light installer for a Pi Zero 2 W on Raspberry Pi OS Lite (64-bit, Bookworm or newer).
# Run from the unpacked pilot-light/pi folder:   sudo ./setup-pi.sh
# Prototype 800x600 panel:                  sudo PANEL_MODE=800x600@60 ./setup-pi.sh
# (the 1024x600 layout is scaled to fit; re-run without PANEL_MODE for the final screen)
# Safe to re-run: it updates the code and leaves your settings, layout and history alone.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo ./setup-pi.sh"; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/pilot-light
DATA=/var/lib/pilot-light
PANEL_MODE="${PANEL_MODE:-1024x600@60}"

echo "==> Packages"
apt-get update
apt-get install -y python3 python3-pygame python3-pil python3-gpiozero python3-lgpio fonts-dejavu-core openssh-client sqlite3

echo "==> Service user"
if ! id pilotlight >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin pilotlight
fi
for g in gpio video render input; do
  getent group "$g" >/dev/null && usermod -aG "$g" pilotlight
done

echo "==> Code -> $APP"
rm -rf "$APP.new"
mkdir -p "$APP.new"
cp -r "$SRC/core" "$SRC/display" "$SRC/config" "$APP.new/"
rm -rf "$APP.old"; [ -d "$APP" ] && mv "$APP" "$APP.old"
mv "$APP.new" "$APP"
rm -rf "$APP.old"
chmod 755 "$APP/core/panel_core.py" "$APP/display/panel_display.py"

echo "==> Data dir $DATA"
install -d -o pilotlight -g pilotlight -m 0750 "$DATA" "$DATA/ssh" "$DATA/widgets" "$DATA/media" "$DATA/themes" "$DATA/fonts"

echo "==> Helper command: pilot-light"
cat > /usr/local/bin/pilot-light <<'EOF'
#!/bin/sh
# pilot-light configure | set-password | show-config
exec sudo -u pilotlight env PILOTLIGHT_DATA=/var/lib/pilot-light /usr/bin/python3 /opt/pilot-light/core/panel_core.py "$@"
EOF
chmod 755 /usr/local/bin/pilot-light

echo "==> SSH key for clean remote shutdown"
if [ ! -f "$DATA/ssh/id_ed25519" ]; then
  sudo -u pilotlight ssh-keygen -q -t ed25519 -N "" -C "pilot-light@$(hostname)" -f "$DATA/ssh/id_ed25519"
fi

echo "==> systemd units"
install -m 0644 "$SRC/systemd/pilot-light-core.service" /etc/systemd/system/
install -m 0644 "$SRC/systemd/pilot-light-display.service" /etc/systemd/system/
install -m 0644 "$SRC/systemd/pilot-light.tmpfiles.conf" /etc/tmpfiles.d/pilot-light.conf
systemd-tmpfiles --create /etc/tmpfiles.d/pilot-light.conf

echo "==> SD card wear: journal in RAM"
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/pilot-light-volatile.conf <<'EOF'
[Journal]
Storage=volatile
RuntimeMaxUse=24M
EOF
systemctl restart systemd-journald

echo "==> HDMI: force ${PANEL_MODE} on even when the screen is unpowered at boot"
CMDLINE=/boot/firmware/cmdline.txt
[ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
cp -n "$CMDLINE" "$CMDLINE.pilot-light-backup" || true
for p in "video=HDMI-A-1:${PANEL_MODE}D" "vt.global_cursor_default=0" "consoleblank=0"; do
  key="${p%%=*}"
  # drop any existing value for this key, then append ours (cmdline.txt must stay ONE line)
  sed -i -E "s/(^| )${key//./\\.}=[^ ]*//g" "$CMDLINE"
  sed -i -E "1 s/\$/ ${p}/" "$CMDLINE"
done
sed -i -E 's/  +/ /g; s/^ //' "$CMDLINE"
echo "    $CMDLINE: $(cat "$CMDLINE")"

systemctl daemon-reload

if [ ! -f "$DATA/settings.json" ] || ! grep -q '"password_hash": "pbkdf2' "$DATA/settings.json"; then
  echo
  echo "==> First-time settings"
  pilot-light configure
  echo
  echo "==> Web UI password (this can power your PC on and off: make it a real one)"
  pilot-light set-password
fi

systemctl enable pilot-light-core pilot-light-display
systemctl restart pilot-light-core
sleep 2
systemctl restart pilot-light-display

IP="$(hostname -I | awk '{print $1}')"
cat <<EOF

==================================================================
 Done.
   Phone UI:      http://$IP/   (or http://$(hostname).local/)
   Logs:          journalctl -u pilot-light-core -u pilot-light-display -f
   Change setup:  sudo pilot-light configure && sudo systemctl restart pilot-light-core

 For clean remote shutdown, run pc/setup-remote-shutdown.sh ON THE PC
 with this public key (one line):

$(cat "$DATA/ssh/id_ed25519.pub")

 Reboot once so the HDMI settings apply:  sudo reboot
==================================================================
EOF

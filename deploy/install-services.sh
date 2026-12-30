#!/bin/bash
# Install the arlomon systemd services on the Pi. Run with sudo:
#   sudo bash deploy/install-services.sh
#
# It templates the unit files for your user/home, installs the dnsmasq config,
# and enables the services. It does NOT power-cycle anything: start arlo-ap only
# when the real SmartHub is off (that is the step that moves the cameras onto
# the Pi). Safe to re-run.
set -eu

RUN_USER="${SUDO_USER:-$(whoami)}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
REPO="$RUN_HOME/arlo-monitor"
UNIT_DIR=/etc/systemd/system

echo "Installing services for user=$RUN_USER home=$RUN_HOME"
[ -d "$REPO/deploy" ] || { echo "expected repo at $REPO"; exit 1; }

# 1. dnsmasq config for the AP subnet.
install -m 644 "$REPO/pi/arlo-dnsmasq.conf" /etc/arlo-dnsmasq.conf
echo "installed /etc/arlo-dnsmasq.conf"

# 2. hostapd config - generate it if missing (SSID/channel from make-hostapd.sh).
if [ ! -f /etc/hostapd/arlo-test.conf ]; then
  echo "NOTE: /etc/hostapd/arlo-test.conf not found."
  echo "      Create it from pi/make-hostapd.sh (it captures the hub SSID/channel)."
fi

# 3. Template + install unit files (replace the baked-in teja/home paths).
for unit in arlo-ap.service arlo-cam-api.service arlomon.service healer.service; do
  sed -e "s#/home/teja#$RUN_HOME#g" -e "s#User=teja#User=$RUN_USER#g" \
      -e "s#Group=teja#Group=$RUN_USER#g" \
      "$REPO/deploy/$unit" > "$UNIT_DIR/$unit"
  echo "installed $UNIT_DIR/$unit"
done

chmod +x "$REPO/pi/ap-up.sh" "$REPO/pi/ap-down.sh" 2>/dev/null || true
systemctl daemon-reload

# 4. Enable (but don't necessarily start) the services.
systemctl enable arlomon.service
systemctl enable healer.service          # observe-only watchdog; safe to run
echo
echo "Done. Next:"
echo "  sudo systemctl start arlomon           # the app + web UI (safe any time)"
echo "  sudo systemctl start healer            # observe-only watchdog (safe any time)"
echo "  # When you're ready to move the cameras onto the Pi (SmartHub OFF):"
echo "  sudo systemctl enable --now arlo-ap arlo-cam-api"
echo "  # To hand the cameras back to the SmartHub:"
echo "  sudo systemctl stop arlo-cam-api arlo-ap   # then power the SmartHub on"

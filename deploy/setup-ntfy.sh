#!/bin/bash
# Phone push notifications via ntfy, self-hosted on the Pi (fully local).
# Run on the Pi with sudo:  sudo bash deploy/setup-ntfy.sh
# Prefer not to self-host? Skip this and point config.yaml at the public server:
#   ntfy: { url: https://ntfy.sh, topic: arlo-<something-random-and-secret> }
# then subscribe to that topic in the ntfy app.
set -eu

if ! command -v ntfy >/dev/null 2>&1; then
  echo "Installing ntfy..."
  curl -fsSL https://archive.ntfy.sh/apt/key.gpg | gpg --dearmor -o /etc/apt/keyrings/ntfy.gpg 2>/dev/null \
    || curl -fsSL https://archive.ntfy.sh/apt/key.gpg | apt-key add - 2>/dev/null || true
  mkdir -p /etc/apt/keyrings
  echo "deb [signed-by=/etc/apt/keyrings/ntfy.gpg] https://archive.ntfy.sh/apt stable main" \
    > /etc/apt/sources.list.d/ntfy.list
  apt update && apt install -y ntfy
fi

# Minimal server config: listen on all interfaces so the phone can reach it over Tailscale.
mkdir -p /etc/ntfy
cat > /etc/ntfy/server.yml <<'YML'
base-url: "http://127.0.0.1:2586"
listen-http: ":2586"
behind-proxy: false
# For access from your phone over Tailscale, set base-url to the Pi's Tailscale
# name, e.g. http://arlo-hub-anthony-pl:2586, and (recommended) add auth:
# auth-file: "/var/lib/ntfy/user.db"
# auth-default-access: "deny-all"
YML

systemctl enable --now ntfy
sleep 1
systemctl --no-pager status ntfy | head -5 || true

echo
echo "ntfy is running on port 2586."
echo "Set this in config.yaml, then 'sudo systemctl restart arlomon':"
echo "  ntfy:"
echo "    url: http://127.0.0.1:2586"
echo "    topic: arlo-monitor"
echo
echo "On your phone: install the ntfy app, add server http://<pi-tailscale-name>:2586,"
echo "and subscribe to the 'arlo-monitor' topic. Test it with:"
echo "  curl -d 'hello from the hub' http://127.0.0.1:2586/arlo-monitor"

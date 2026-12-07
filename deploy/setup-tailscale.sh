#!/bin/bash
# Remote access from anywhere, with no port-forwarding. Tailscale puts the Pi on
# a private WireGuard network you can reach from your phone over the internet.
# Run on the Pi with sudo:  sudo bash deploy/setup-tailscale.sh
set -eu

if ! command -v tailscale >/dev/null 2>&1; then
  echo "Installing Tailscale..."
  curl -fsSL https://tailscale.com/install.sh | sh
fi

# Brings up Tailscale and opens a login URL to approve this device once.
tailscale up --ssh

echo
echo "This Pi's Tailscale address:"
tailscale ip -4 || true
NAME="$(tailscale status --json 2>/dev/null | grep -o '"DNSName":"[^"]*"' | head -1 | cut -d'"' -f4 | sed 's/\.$//')"
[ -n "${NAME:-}" ] && echo "MagicDNS name: $NAME"
echo
echo "Next:"
echo "  1. Install Tailscale on your phone and sign in with the same account."
echo "  2. Set server.public_url in config.yaml to this Pi's Tailscale name, e.g.:"
echo "        public_url: http://${NAME:-<pi-tailscale-name>}:8080"
echo "  3. Set a server.auth_token in config.yaml as a second lock, then:"
echo "        sudo systemctl restart arlomon"
echo "  4. Open http://${NAME:-<pi-tailscale-name>}:8080 on your phone (over Tailscale)."
echo
echo "For HTTPS (needed for the phone mic in two-way audio on some browsers), run:"
echo "  sudo tailscale cert ${NAME:-<pi-tailscale-name>}    # then serve TLS, or use 'tailscale serve'"
echo "  sudo tailscale serve --bg 8080                      # exposes https://${NAME:-<pi>}/ -> :8080"

#!/bin/bash
# One-command deploy from your Mac to the Pi.
#
#   bash deploy/push-to-pi.sh
#
# It copies the latest arlomon-full.tgz (sitting next to this script) to the Pi,
# then runs deploy/update.sh there to extract, refresh deps, and restart arlomon.
# Your Pi-side config.yaml, recordings and virtualenv are left untouched.
#
# Override the target if needed:
#   PI=teja@arlo-hub-anthony-pl bash deploy/push-to-pi.sh   # over Tailscale, from anywhere
#   PI=teja@192.168.0.15 DIR='~/arlo-monitor' bash deploy/push-to-pi.sh
set -e

PI="${PI:-teja@192.168.0.15}"      # Pi ssh target (LAN IP by default)
DIR="${DIR:-~/arlo-monitor}"       # repo path on the Pi
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TGZ="$ROOT/arlomon-full.tgz"

[ -f "$TGZ" ] || { echo "No $TGZ found. Pull the latest build into this folder first."; exit 1; }

echo "== copying $(basename "$TGZ") to $PI:$DIR =="
scp "$TGZ" "$PI:$DIR/"

echo "== updating + restarting on the Pi =="
# Prefer the Pi-side update script; fall back to a plain extract+restart if it's an older checkout.
ssh -t "$PI" "cd $DIR && if [ -f deploy/update.sh ]; then bash deploy/update.sh; else tar xzf arlomon-full.tgz && sudo systemctl restart arlomon && systemctl is-active arlomon; fi"

echo "== done. Open the app and hard-reload. =="

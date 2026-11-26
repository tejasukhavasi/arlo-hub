#!/bin/bash
# Start the fake base station: AP (hostapd) + DHCP (dnsmasq) + arlo-cam-api server.
# Power the real SmartHub OFF before running this (same SSID would otherwise clash).
# Everything here is transient; teardown.sh restores normal Wi-Fi.
set -e

BASE="${BASE:-/home/teja/arlo-hub-test}"

sudo rfkill unblock wlan
sudo nmcli dev set wlan0 managed no
sudo ip addr flush dev wlan0
sudo ip addr add 172.14.0.1/24 dev wlan0
sudo ip link set wlan0 up

sudo systemctl reset-failed arlo-hostapd arlo-dnsmasq 2>/dev/null || true
sudo systemd-run --unit=arlo-dnsmasq --collect dnsmasq -k -C /etc/arlo-dnsmasq.conf
sleep 1
sudo systemd-run --unit=arlo-hostapd --collect hostapd /etc/hostapd/arlo-test.conf
sleep 2

cd "$BASE/arlo-cam-api"
nohup "$BASE/venv/bin/python" server.py > "$BASE/server.log" 2>&1 &
echo $! > "$BASE/server.pid"
sleep 1
echo "BRINGUP_DONE  (watch: journalctl -u arlo-hostapd -f ; tail -f $BASE/server.log)"

#!/bin/bash
# Stop the fake base station and return wlan0 to NetworkManager.
# After this, power the real SmartHub back ON and the cameras rejoin it.
BASE="${BASE:-/home/teja/arlo-hub-test}"

sudo systemctl stop arlo-hostapd arlo-dnsmasq 2>/dev/null
[ -f "$BASE/server.pid" ] && sudo kill "$(cat "$BASE/server.pid")" 2>/dev/null
sudo pkill -f arlo-cam-api/server.py 2>/dev/null
sudo ip addr flush dev wlan0
sudo nmcli dev set wlan0 managed yes
sleep 2
echo TEARDOWN_DONE
nmcli -t -f DEVICE,STATE dev | grep wlan0

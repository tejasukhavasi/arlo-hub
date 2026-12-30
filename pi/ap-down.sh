#!/bin/bash
# Tear down the fake-base-station AP and return wlan0 to NetworkManager.
# After this, power the real SmartHub back ON and the cameras rejoin it.
sudo systemctl stop arlo-hostapd arlo-dnsmasq 2>/dev/null
sudo ip addr flush dev wlan0
sudo nmcli dev set wlan0 managed yes
sleep 2
echo "AP_DOWN"
nmcli -t -f DEVICE,STATE dev | grep wlan0 || true

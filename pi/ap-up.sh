#!/bin/bash
# Bring up ONLY the fake-base-station access point: wlan0 static IP + hostapd + dnsmasq.
# (The arlo-cam-api server runs as its own service; see deploy/arlo-cam-api.service.)
# Power the real SmartHub OFF before enabling this, or the duplicate SSID will clash.
set -e

sudo rfkill unblock wlan
sudo nmcli dev set wlan0 managed no
sudo ip addr flush dev wlan0
sudo ip addr add 172.14.0.1/24 dev wlan0
sudo ip link set wlan0 up

# Idempotent: clear any existing AP units so this can be re-run / started by systemd
# whether or not the AP is already up.
sudo systemctl stop arlo-hostapd arlo-dnsmasq 2>/dev/null || true
sudo systemctl reset-failed arlo-hostapd arlo-dnsmasq 2>/dev/null || true
sudo systemd-run --unit=arlo-dnsmasq --collect dnsmasq -k -C /etc/arlo-dnsmasq.conf
sleep 1
sudo systemd-run --unit=arlo-hostapd --collect hostapd /etc/hostapd/arlo-test.conf
sleep 2
echo "AP_UP (ssid from /etc/hostapd/arlo-test.conf, gateway 172.14.0.1)"

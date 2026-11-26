#!/bin/bash
# Generate /etc/hostapd/arlo-test.conf from the WPS-captured SmartHub key.
# Run as root:  sudo bash make-hostapd.sh
# Reads the psk from ~/arlo-wps/wpa.conf (see capture-wifi.md).
set -e

SRC="${1:-/home/teja/arlo-wps/wpa.conf}"
SSID="${SSID:-ARLO_VMB_8216399961}"   # the captured SmartHub SSID
CHANNEL="${CHANNEL:-6}"               # 2.4 GHz; Pro 3 / VMB4540 are single-band

PSK=$(sed -n 's/^[[:space:]]*psk=//p' "$SRC" | tr -d '"')
if [ -z "$PSK" ]; then echo "no psk found in $SRC" >&2; exit 1; fi
# 64 hex chars -> raw PSK; otherwise an 8-63 char ASCII passphrase
if [ ${#PSK} -eq 64 ]; then KEYLINE="wpa_psk=$PSK"; else KEYLINE="wpa_passphrase=$PSK"; fi

mkdir -p /etc/hostapd
cat > /etc/hostapd/arlo-test.conf <<CONF
interface=wlan0
driver=nl80211
country_code=US
ieee80211n=1
hw_mode=g
channel=$CHANNEL
ssid=$SSID
auth_algs=1
wpa=2
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
$KEYLINE
ignore_broadcast_ssid=0
CONF
chmod 600 /etc/hostapd/arlo-test.conf
echo "wrote /etc/hostapd/arlo-test.conf (ssid=$SSID channel=$CHANNEL keylen=${#PSK})"

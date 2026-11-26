# Capturing the SmartHub's Wi-Fi credentials (one-time)

The cameras only join a network whose name (SSID) and key they already trust —
the one their SmartHub broadcasts. To make the Pi's AP look identical, copy the
SmartHub's Wi-Fi name and key using WPS push-button, exactly as a new camera
would. **Nothing on the SmartHub or cameras is changed.**

```bash
# wpa_supplicant config that advertises as a Netgear/Arlo device
mkdir -p ~/arlo-wps && cd ~/arlo-wps
cat > wpa.conf <<'EOF'
ctrl_interface=/var/run/wpa_supplicant
ctrl_interface_group=0
update_config=1
device_name=NTGRDEV
manufacturer=broadcom technology, Inc.
EOF

# Hand wlan0 to wpa_supplicant and scan for the hub (SSID like ARLO_VMB_xx… or NETGEARxx)
sudo nmcli dev set wlan0 managed no
sudo ip link set wlan0 up
sudo iw dev wlan0 scan | grep -iE 'SSID|BSS' | grep -iE 'arlo|netgear|vmb'

# Start WPS toward the hub's BSSID, then press SYNC on the SmartHub:
sudo wpa_supplicant -B -Dnl80211 -i wlan0 -c ~/arlo-wps/wpa.conf -f /tmp/wps.log
sudo wpa_cli -i wlan0 wps_pbc <HUB_BSSID>
#   ... press the SmartHub SYNC button now ...

# On success wpa.conf gains the ssid= and psk= of the hub's camera network:
sudo grep -E 'ssid|key_mgmt' ~/arlo-wps/wpa.conf        # psk is secret
sudo wpa_cli -i wlan0 terminate
sudo chmod 600 ~/arlo-wps/wpa.conf
```

`make-hostapd.sh` reads the `psk=` from this file to build the AP config. Keep
`~/arlo-wps/wpa.conf` readable only by root.

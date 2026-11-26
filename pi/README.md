# Pi fake base station (arlo-hub)

Turns a Raspberry Pi 5 into a stand-in for an Arlo SmartHub, so the cameras talk
to the Pi instead of Netgear/Arlo's cloud. Built on
[brianschrameck/arlo-cam-api](https://github.com/brianschrameck/arlo-cam-api)
(a maintained fork of [Meatballs1/arlo-cam-api](https://github.com/Meatballs1/arlo-cam-api)),
which reverse-engineered the base<->camera protocol.

## Confirmed working

- **Hardware:** Raspberry Pi 5 (8 GB), onboard Wi-Fi in AP mode, booted from USB SSD.
- **Cameras:** Arlo **Pro 3 (VMC4040P)** on a VMB4540 SmartHub.
- **Result (2026-11-26):** with the VMB4540 powered off, three Pro 3 cameras
  associated with the Pi's AP, authenticated (WPA2), took DHCP leases, and one
  completed the Arlo `registerSet` registration handshake and sent a
  `pirMotionAlert` motion event. No camera factory reset was needed.

The Pro 3 was previously **untested** by every DIY-base project (they target the
older Pro / Pro 2 / VMC4030). This is the first confirmation it works.

## How it works

```
Arlo cameras ──Wi-Fi(AP)──▶ Pi: hostapd (AP) + dnsmasq (DHCP, 172.14.0.1/24)
                                 arlo-cam-api server.py (TCP 4000/4100, Flask 5000)
                                   │ webhooks: motion / button / status
                                   ▼
                                 arlomon (../) records, detects, alerts
```

The Pi reaches the home network / internet over **Ethernet**; its Wi-Fi is
dedicated to the cameras. The cameras are 2.4 GHz only, so the AP runs on
channel 6 (hw_mode=g).

## Files

| File | Purpose |
|---|---|
| `capture-wifi.md` | One-time: copy the SmartHub's Wi-Fi name + key via WPS |
| `make-hostapd.sh` | Generate `/etc/hostapd/arlo-test.conf` from the captured key |
| `arlo-dnsmasq.conf` | DHCP for the camera network (DNS disabled) |
| `bringup.sh` | Start AP + DHCP + arlo server (switched off by default) |
| `teardown.sh` | Stop everything and return Wi-Fi to NetworkManager |

Nothing here runs at boot. `bringup.sh` is only for a deliberate test/run; the
cameras stay on the real SmartHub until you decide to move them permanently.

## Quick start

```bash
# 0. Install deps (Raspberry Pi OS Bookworm/Trixie, 64-bit)
sudo apt-get install -y git python3-venv ffmpeg hostapd dnsmasq iw
git clone https://github.com/brianschrameck/arlo-cam-api ~/arlo-hub-test/arlo-cam-api
python3 -m venv ~/arlo-hub-test/venv
~/arlo-hub-test/venv/bin/pip install Flask==3.1.3 PyYAML==6.0.3 webhooks==0.4.2

# 1. Capture the SmartHub Wi-Fi (see capture-wifi.md), then:
sudo bash make-hostapd.sh              # writes /etc/hostapd/arlo-test.conf
sudo cp arlo-dnsmasq.conf /etc/arlo-dnsmasq.conf

# 2. Run a test (power the SmartHub OFF first):
bash bringup.sh
#    ... wake a camera; watch:
sudo journalctl -u arlo-hostapd -f     # AP-STA-CONNECTED, 4-way handshake
cat /var/lib/misc/dnsmasq.leases       # camera IP + VMC4040P-xxxxx hostname
tail -f ~/arlo-hub-test/server.log     # registerSet / Ack / pirMotionAlert
bash teardown.sh                       # restore; power the SmartHub back ON
```

## Known next step: video

The upstream author documented that FFmpeg does not send RTCP receiver reports
often enough, so these cameras kill the RTSP stream after ~6 seconds. Use
GStreamer (or drop RTCP) for live view and recording. `arlomon`'s recorder is
being switched accordingly.

# HomeKit (Apple Home) setup

arlomon can expose the cameras to Apple Home **locally** — no Arlo hub, no cloud,
no subscription — via HAP-python. Per camera it publishes a **motion sensor** and
(optionally) a **camera accessory** (live view + snapshot), plus one **security
system** accessory mapped to Home/Away/Disarmed.

Bring it up in order of reliability: motion + arm/disarm first (robust), camera
live view last (depends on RTSP streaming, a known P2 reliability item).

## 1. Install the dependency (one-time, on the Pi)

```bash
cd ~/arlo-monitor
.venv/bin/pip install -r requirements-homekit.txt
```

Needs network to PyPI. aarch64 wheels exist for `cryptography`/`zeroconf`, so there's
no long compile on a Pi 5.

## 2. Enable it in config.yaml

```yaml
homekit:
  enabled: true
  pin: "031-45-154"       # format NNN-NN-NNN
  bridge_name: Arlo Hub
  cameras: false          # leave off until motion + arm/disarm are confirmed
  motion_sensors: true
  security_system: true
  max_width: 1280
```

Restart and confirm it started:

```bash
sudo systemctl restart arlomon
journalctl -u arlomon | grep homekit
# -> homekit: bridge 'Arlo Hub' started on port 51826; pair with code 031-45-154
```

## 3. Pair

iPhone/iPad on the **same LAN** as the Pi → Home app → **+** → **Add Accessory** →
**More options…** → enter the code `031-45-154`. A motion sensor per camera and an
"Arlo Security" accessory appear under the "Arlo Hub" bridge.

The PIN is baked into `data/homekit.state` on first pair. To change it or re-pair
from scratch: `sudo systemctl stop arlomon`, delete `data/homekit.state`, restart,
pair again.

## 4. Validate

- **Motion** — trigger motion in front of a camera; its HomeKit motion sensor flips
  to *Detected* and clears ~`clip_seconds` later. (Requires arlomon motion detection
  enabled.)
- **Arm/disarm** — set the Security accessory to Home / Away / Off; arlomon's mode
  should change (`curl -s localhost:8080/api/mode`). Changing mode in arlomon should
  reflect back in Home. Mapping: Home→home, Away→away, Off→disarmed, Night→home.
- **Camera live view (later)** — set `cameras: true`, restart (no re-pair needed),
  tap the camera tile. See the caveat below.

## Caveat: camera live view

HomeKit live view shares arlomon's own live pipeline (the camera's **single** RTSP
client), so it adds a few seconds of latency and the first frame takes roughly
5-10s while the camera wakes. A stream ends after the configured live maximum. It
is video-only. HomeKit Secure Video (HKSV) is a later phase.

Camera tiles show arlomon's **last saved snapshot**, not a fresh one: the Home app
polls tiles every few seconds, and waking a battery camera each time would drain
and eventually wedge it. Take a snapshot in arlomon to refresh the tile.

## Network notes

- HAP port `51826/tcp` and mDNS `5353/udp` must be reachable on the LAN; no VLAN or
  NAT between the iPhone and the Pi.
- The bridge advertises on the Pi's home-LAN IP (not the camera AP subnet). Pairing
  over Tailscale generally won't work — HomeKit discovery needs mDNS on the local
  link.

## Troubleshooting

- *Accessory not found* — mDNS isn't reaching the iPhone; confirm same subnet and
  check the `journalctl` "started" line for the port.
- *Wrong PIN / won't pair* — delete `data/homekit.state`, restart, re-pair.
- *`pyhap not installed`* in the log — the dependency step (1) didn't take; re-run it
  in the venv.

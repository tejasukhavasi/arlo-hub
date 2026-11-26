# Arlo Monitor

A self-hosted security monitor for Arlo cameras. Clips are saved on your own disk, the
security logic runs on your own server, and your phone gets push alerts and a web app
you can open from anywhere.

```
 Arlo cameras ──(camera Wi-Fi)──▶ emulated base station (arlo-cam-api)
                                        │ webhooks: motion / button / status
                                        ▼
 ┌──────────────────────── arlomon (this project) ─────────────────────────┐
 │  source ─▶ recorder (ffmpeg) ─▶ analyzer ─▶ rules ─▶ signals ─▶ notify │
 │                                   motion,     armed mode,     ntfy push │
 │                                   objects,    zones, cooldown,          │
 │                                   zones       quiet hours, health       │
 │  SQLite + media on disk  ◀──────────────┘                               │
 │  HTTP API + live updates (SSE) + phone web app                          │
 └─────────────────────────────────────────────────────────────────────────┘
                                        ▲
                  phone / laptop ── Tailscale (private, no open ports)
```

## Status

| Part | State |
|---|---|
| Event store, retention, rules, signals | Working, tested |
| Motion confirmation (rejects PIR false alarms) | Working, tested |
| Person/vehicle detection (YOLO ONNX) | Working; needs a model file (below) |
| Zones, armed modes, cooldown, quiet hours, battery/offline alerts | Working, tested |
| Phone web app (installable), live updates | Working |
| ntfy push notifications | Written, not yet tested against a live ntfy server |
| Simulated cameras | Working (default) |
| Pi fake base station (`pi/`) | **Working** - Pro 3 (VMC4040P) join, register and send motion (2026-11-26) |
| Real Arlo cameras (`arlo_local` source wiring) | Draft - fake hub proven; webhook wiring + recording next |

> **Hardware proven:** Arlo **Pro 3 (VMC4040P)** cameras register with a Raspberry Pi 5
> standing in for the SmartHub and send motion events over the Arlo protocol. See
> [`pi/README.md`](pi/README.md) for the setup and the test result. The remaining work is
> wiring the fake hub's webhooks into `arlomon` and switching the recorder off FFmpeg
> (the cameras drop FFmpeg's RTSP after ~6 s; GStreamer works).

## Run it now with fake cameras

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt          # needs ffmpeg installed too
cp config.example.yaml config.yaml
python -m arlomon -c config.yaml
```

Open http://localhost:8080. Fake cameras trigger every ~45 s, or on demand:

```bash
curl -X POST "localhost:8080/hooks/sim/trigger?camera=front_door"           # person walks by
curl -X POST "localhost:8080/hooks/sim/trigger?camera=backyard&moving=0"    # false alarm
pytest                                                                       # run the tests
```

## How an event flows

1. The camera source reports a trigger (`motion`, `button`, `audio`).
2. The recorder pulls the camera's stream for `clip_seconds` and saves an MP4 + thumbnail
   under `data/media/<camera>/<yyyy>/<mm>/<dd>/`.
3. The analyzer samples frames: pixel-motion check, then (if enabled) object detection,
   then zone assignment.
4. The rule engine decides: **alert** (high-priority push), **warning** (normal push) or
   **info** (timeline only). See the docstring in `arlomon/rules.py` for the exact order.
5. Everything is stored in SQLite and broadcast to open web apps.

## Person / vehicle detection

On any machine with Python:

```bash
pip install ultralytics
yolo export model=yolov8n.pt format=onnx imgsz=640
```

Copy `yolov8n.onnx` into `models/`, `pip install onnxruntime` on the server (or
`onnxruntime-openvino` on an Intel mini PC), and set `detection.objects_enabled: true`.
Cameras then alert only for their `alert_labels` (default: `person`).

## Remote access and notifications

- **Tailscale**: install on the server and on your phone; open
  `http://<server-name>:8080` from anywhere. Nothing is exposed to the internet. Set
  `server.public_url` to that address so notification taps open the right event.
- **Install the app**: open the page in Safari/Chrome on your phone, choose *Add to
  Home Screen*.
- **ntfy**: run an ntfy server on the same box, set `ntfy.url` and `ntfy.topic`, and
  subscribe to the topic in the ntfy phone app. iPhone needs the server's
  `upstream-base-url` set for instant delivery (check ntfy's docs when we set it up).
- **Optional token**: set `server.auth_token` for a second lock behind Tailscale.

## Hooking up the real cameras (next step)

The cameras currently pair with an Arlo base station. The plan is to replace it with
[arlo-cam-api](https://github.com/Meatballs1/arlo-cam-api) (an emulated base station) on
the server, point its webhooks at `/hooks/arlo/<motion|status|registered|button|audio>`,
and switch `source.type` to `arlo_local`. The REST paths, webhook fields and RTSP URL in
`arlomon/sources/arlo_local.py` are educated guesses until we check them against the real
cameras. They can all be overridden in config.

## Layout

```
arlomon/
  models.py        data types           store.py     SQLite + retention
  config.py        YAML config          rules.py     alert decisions + health
  service.py       the orchestrator     recorder.py  ffmpeg recording
  api.py           HTTP API + SSE       bus.py       in-process pub/sub
  sources/         camera adapters (simulated, arlo_local)
  detection/       motion, objects (YOLO ONNX), zones, analyzer
  notify/          ntfy + log notifiers
web/               phone web app (no build step)
deploy/            systemd unit
tests/             pytest suite
```

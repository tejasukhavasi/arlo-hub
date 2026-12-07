# Arlo Monitor

A self-hosted security monitor for Arlo cameras. Clips are saved on your own disk, the
security logic runs on your own server, and your phone gets push alerts plus a web app
you can open from anywhere. No Arlo cloud, no subscription.

```
 Arlo cameras ──(camera Wi-Fi)──▶ emulated base station (arlo-cam-api)
    ▲  │                                  │ webhooks: motion / button / status
    │  └── RTSP (live / recording)        ▼
    │     backchannel audio (RTP)   ┌──────────── arlomon (this project) ────────────┐
    └──────────────────────────────│  source ─▶ recorder ─▶ analyzer ─▶ rules ─▶ notify │
       live view: RTSP ─▶ HLS       │   (events)   (GStreamer)  motion/objects/  ntfy push │
       call: mic ─▶ RTP             │                           zones, modes            │
                                    │  SQLite + media on your disk                      │
                                    │  HTTP API + SSE + installable phone web app       │
                                    └──────────────────────┬────────────────────────────┘
                                                           ▲
                        phone / laptop ── Tailscale (private, no open ports)
```

## What you can do

- **Camera grid** — every camera as a tile (snapshot, battery, signal). Battery cameras
  don't stream 24/7 (by design — it would wreck battery life), so the grid is a set of
  *controls*, not a video wall.
- **Live** — tap a tile to wake that camera and watch a live view on demand. The backend
  pulls the camera's RTSP and serves HLS (plays natively on iPhone; hls.js elsewhere). A
  short idle timeout lets the camera sleep again.
- **Call** — two-way audio to a camera (Pro 3 has a speaker + mic). *Experimental* — see
  the caveats below.
- **Motion alerts + saved clips** — every motion/doorbell/audio event is recorded to your
  disk, analyzed (motion confirmation, optional person/vehicle detection, zones), and
  pushed to your phone with a thumbnail. The timeline shows everything.
- **Snapshot** — the ⟳ on a tile asks the camera for a fresh still without a full stream.

## Status

| Part | State |
|---|---|
| Fake base station (Pi): Pro 3 join / register / **motion → webhook → event stored** | **Working** |
| `arlo_local` source wired to the real fork API (`/device/...`) | **Working**, tested |
| Motion clip recording (GStreamer, FFmpeg fallback) | Working |
| Event store, retention, rules, signals, zones, modes, cooldown, quiet hours | Working, tested |
| Motion confirmation + person/vehicle detection (YOLO ONNX, optional) | Working, tested |
| **On-demand live view (RTSP → HLS)** | Implemented + unit-tested; verify on a real camera |
| **Snapshots (tile image on demand)** | Implemented + tested |
| **Two-way audio ("Call")** | Implemented, **experimental** — untested on a real camera |
| Phone web app (installable PWA), live updates (SSE) | Working |
| ntfy push notifications | Working (self-host script included) |
| systemd services, Tailscale, ntfy deploy scripts | Included |

The hard protocol work is done: three Pro 3 (VMC4040P) cameras associate with a
Raspberry Pi 5 standing in for the SmartHub, register, and their motion events reach
`arlomon` and land in the timeline. What remains is on-camera verification of the live /
snapshot / call paths against the real stream.

## Run it now with fake cameras

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt          # also install ffmpeg + gstreamer (below)
cp config.example.yaml config.yaml
python -m arlomon -c config.yaml
```

Open http://localhost:8080. Fake cameras trigger every ~45 s, or on demand:

```bash
curl -X POST "localhost:8080/hooks/sim/trigger?camera=front_door"           # person walks by
curl -X POST "localhost:8080/hooks/sim/trigger?camera=backyard&moving=0"    # false alarm
pytest                                                                       # 30 tests
```

The simulated source also serves a fake live stream + snapshot, so the grid, **Live** and
**Snapshot** buttons all work end-to-end without hardware (two-way audio needs a real
camera).

## System dependencies

- **ffmpeg** — recording fallback, thumbnails, and the two-way-audio transcode.
- **GStreamer** — recording and live view (Arlo drops FFmpeg's RTSP after ~6 s because it
  sends RTCP receiver reports too rarely; GStreamer doesn't).

```bash
sudo apt install -y ffmpeg gstreamer1.0-tools gstreamer1.0-plugins-good gstreamer1.0-plugins-bad
```

## How a motion event flows

1. The camera fires; the base station calls `POST /hooks/arlo/motion` on arlomon.
2. The recorder wakes the camera (`UserStreamActive=1`), pulls its RTSP for `clip_seconds`
   with GStreamer, and saves an MP4 + thumbnail under
   `data/media/<camera>/<yyyy>/<mm>/<dd>/`, then releases the camera.
3. The analyzer samples frames: pixel-motion check, then (if enabled) object detection,
   then zone assignment.
4. The rule engine decides **alert** / **warning** / **info** (see `arlomon/rules.py`).
5. Everything is stored in SQLite, pushed to open web apps (SSE), and sent to ntfy.

## On-demand live view

Tapping **Live** → `POST /api/cameras/<id>/live`. The backend wakes the camera and starts
a GStreamer pipeline that repackages the camera's H.264 RTSP into HLS (no re-encode) under
`data/live/<id>/`. The browser plays `/live/<id>/index.m3u8`. The app sends a keepalive
every ~20 s; when you close it (or after `live.idle_timeout`), the stream stops and the
camera sleeps. `live.max_seconds` is a hard cap to protect the battery.

HLS latency is a few seconds. For near-real-time **WebRTC**, run
[go2rtc](https://github.com/AlexxIT/go2rtc) or MediaMTX pointed at `rtsp://<ip>/live`, and
set `live.external_hls` to its stream URL (`...?src={id}`) — arlomon then only does
wake/keepalive/sleep and hands the browser the low-latency stream.

## Two-way audio ("Call") — experimental

Pro 3 cameras accept a backchannel audio stream (G.711 µ-law, 8 kHz mono, RTP to the
camera on UDP 5000). The browser captures your mic, streams raw PCM over a WebSocket, and
ffmpeg transcodes it to the camera. Enable with `audio.talk_enabled: true`.

Caveats, so you know what to expect when testing on a real camera:
- The fork's notes warn that sending audio *while the camera is also video-streaming* tends
  to kill the audio, so a call is **audio-only by default** (`audio.start_video: false`).
- Browsers only allow microphone capture from a **secure context**. Over Tailscale that
  means you need HTTPS — use `tailscale serve` (see below). `http://localhost` is exempt
  for local testing.
- This is the least-proven path. If audio doesn't reach the camera, check that UDP 5000 is
  reachable, that `audiospeaker`/`audiomic` returned `{"result": true}`, and watch the
  arlomon log for the ffmpeg/RTP line.

## Deploy on the Pi (production)

From `~/arlo-monitor` on the Pi:

```bash
bash pi/install_arlomon.sh                 # venv, deps, config, tests  (no sudo)
sudo apt install -y ffmpeg gstreamer1.0-tools gstreamer1.0-plugins-good gstreamer1.0-plugins-bad
sudo bash deploy/install-services.sh       # installs + enables systemd services
sudo systemctl start arlomon               # app + web UI (safe any time)
```

Remote access + push (run once, on the Pi):

```bash
sudo bash deploy/setup-tailscale.sh        # private access from your phone, anywhere
sudo bash deploy/setup-ntfy.sh             # self-hosted push; prints the config to paste
```

Then set `server.public_url` (your Tailscale name) and `server.auth_token` in
`config.yaml` and `sudo systemctl restart arlomon`.

### Moving the cameras onto the Pi

This is the one disruptive step — while the cameras are on the Pi they are off the real
SmartHub. Do it when you're ready:

```bash
# 1. Power the real Arlo SmartHub OFF (same SSID would clash).
# 2. Bring up the fake base station + its API:
sudo systemctl enable --now arlo-ap arlo-cam-api
# 3. Press sync on each camera (or wait for them to roam over).
# To hand the cameras back to the SmartHub:
sudo systemctl stop arlo-cam-api arlo-ap   # then power the SmartHub on
```

See [`pi/README.md`](pi/README.md) for the AP/Wi-Fi capture details and the boot-drive
notes, and [`pi/capture-wifi.md`](pi/capture-wifi.md) for grabbing the hub's Wi-Fi
credentials via WPS.

## The arlo-cam-api fork, as actually used

Verified against [brianschrameck/arlo-cam-api](https://github.com/brianschrameck/arlo-cam-api).
Flask API on `:5000`, rooted at **`/device`** (the old `/camera` path 404s). All of these
are configurable under `source.endpoints` if you run a different fork:

| Purpose | Call |
|---|---|
| List cameras | `GET /device` |
| Status (battery, signal, capabilities) | `GET /device/<serial>` |
| Ask camera to refresh status | `POST /device/<serial>/statusrequest` |
| Start / stop a stream | `POST /device/<serial>/registerset` `{"UserStreamActive": 1|0}` |
| Snapshot (camera uploads a JPEG) | `POST /device/<serial>/snapshot` `{"url": ...}` → `GET /snapshot/<serial>` |
| Speaker / mic (two-way audio) | `POST /device/<serial>/audiospeaker` / `audiomic` `{"enabled": bool}` |
| RTSP stream | `rtsp://<camera-ip>/live` (port 554; 4K models use 555) |

Point the fork's `config.yaml` webhooks at this server:

```
MotionRecordingWebHookUrl: http://127.0.0.1:8080/hooks/arlo/motion
ButtonPressWebHookUrl:     http://127.0.0.1:8080/hooks/arlo/button
RegistrationWebHookUrl:    http://127.0.0.1:8080/hooks/arlo/registered
StatusUpdateWebHookUrl:    http://127.0.0.1:8080/hooks/arlo/status
AudioRecordingWebHookUrl:  http://127.0.0.1:8080/hooks/arlo/audio
```

## Other cameras (e.g. Eufy)

Non-Arlo cameras won't join the Arlo base station — different ecosystem. The clean way to
add them is a new `CameraSource` (see `arlomon/sources/base.py`): if the camera exposes
RTSP (many Eufy models do via their HomeBase/RTSP setting), a source that reports motion
and returns an `rtsp://` URL plugs into recording and live view with no other changes.

## Person / vehicle detection

```bash
pip install ultralytics && yolo export model=yolov8n.pt format=onnx imgsz=640
```

Copy `yolov8n.onnx` into `models/`, `pip install onnxruntime` on the server, and set
`detection.objects_enabled: true`. Cameras then alert only for their `alert_labels`
(default: `person`).

## Layout

```
arlomon/
  models.py        data types           store.py     SQLite + retention + snapshots
  config.py        YAML config          rules.py     alert decisions + health
  service.py       the orchestrator     recorder.py  GStreamer/ffmpeg recording
  api.py           HTTP API + SSE       live.py      on-demand RTSP→HLS live view
  talk.py          two-way audio        bus.py       in-process pub/sub
  sources/         camera adapters (simulated, arlo_local)
  detection/       motion, objects (YOLO ONNX), zones, analyzer
  notify/          ntfy + log notifiers
web/               phone web app (app/live/call/util .js, no build step)
deploy/            systemd units + Tailscale/ntfy/service install scripts
pi/                fake base station: AP up/down, hostapd/dnsmasq, install, config
tests/             pytest suite (30 tests)
```

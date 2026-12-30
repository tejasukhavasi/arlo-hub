# arlomon — TODO / feature backlog

Status as of 2026-12-29. Priority: **P1 = high**, **P2 = low**.
`[ ]` open, `[x]` done, `[~]` in progress / needs validation.

## P1 — high priority

- [~] **(Feature) HomeKit (Apple Home) bridge.** **Motion sensors + arm/disarm
  validated on real hardware (2026-12-29)** — paired, motion sensors trip, and
  arm/disarm is bidirectional with arlomon's mode. Setup/validation in
  `docs/homekit.md`. (Fixes shipped: pincode passed to the HAP driver, advertise on
  the home-LAN IP, `requirements-homekit.txt`.)
  - [ ] **Camera live view — blocked on a pyhap options bug.** With `cameras: true`,
    every camera accessory fails to construct: `pyhap/camera.py
    get_supported_video_stream_config → tlv.encode → TypeError: object of type 'int'
    has no len()`. The `options` dict built in `homekit.py start()` (video codec
    profiles/levels + `_resolutions(...)`) doesn't match pyhap 4.x's expected schema.
    Caught per-camera, so the bridge + motion + security still start (just no camera
    tiles, + 3 startup tracebacks). Fix needs: match pyhap's real camera options
    schema (verify against HAP-python's camera example), and confirm whether a HomeKit
    camera must be a **standalone/unbridged** accessory rather than added to the
    bridge. NOTE: earlier "can't be bridged" claim was unverified — construction fails
    before that matters. Also still gated by RTSP streaming reliability (P2).
  - [ ] HomeKit Secure Video (HKSV) — later.
  - Meanwhile keep `homekit.cameras: false` to avoid the startup tracebacks.

- [ ] **(Feature) Autonomous deploy + validation cycle — "self-shepherding".** Let
  Claude run the full push → deploy → validate → fix / roll-back → report loop on
  the Pi with no human. Architecture: **deterministic rails always-on** (git-pull
  deploy, `validate.py` smoke suite = service up + gentle live/snapshot + log scan,
  and **auto-rollback** on failed validation) **+ Claude Code running on the Pi**,
  invoked only on an anomaly to diagnose/fix with judgment, re-validate, commit+push,
  and report. GitHub is the control plane (this chat pushes; the Pi deploys itself;
  status returns via a committed `ops/status.json` + ntfy) — needed because the
  cloud workspace can't reach the Pi directly; only GitHub is shared. Guardrails:
  allowed-tools limited to the arlomon app + git + probes (never AP/base/system/
  network config), auto-rollback, a `PAUSE` kill-switch file, cost caps (Claude only
  on anomaly, cheap model), every autonomous action reported for audit; physical
  fixes (power-cycle a wedged camera) reported, never automated. One-time setup:
  Node + Claude Code CLI on the Pi + auth, then a `CLAUDE.md` playbook + scripts +
  systemd timer (Claude writes/pushes those). Build order: rails first
  (deploy/validate/rollback/status contract), then the on-Pi operator. **Absorbs the
  old "self-healing agent" item.** Full design: **`docs/orchestration.md`** (Pi-Claude
  primary across all tiers; off-box Claude = break-glass; two-plane model).
  - [x] **Phase 1 — observe-only rails (shipped 2026-12-29).** `/api/healthz`
    (side-effect-free health model in `Monitor.health_snapshot`), `pi/healer.py`
    (stdlib-only, edge-triggered detection → ntfy + `data/incidents.jsonl`, no
    actions), systemd supervision + restart circuit breaker (`StartLimitBurst`),
    `deploy/healer.service`. **Needs deploy + real-world validation on the Pi.**
  - [ ] **Phase 2 — assisted recovery.** Tier-0 deterministic restart-on-health-fail
    with notification; Pi-Claude triages but only proposes.
  - [ ] **Phase 3 — closed loop.** Allowlisted autonomous actions; `ops/validate.py`
    smoke suite + last-known-good rollback; `ops/status.json` contract; merge gate.
  - [ ] **Phase 0 (prereq) — Claude Code on the Pi.** Installed 2026-12-29
    (v2.1.358); needs login (paid plan) + a `CLAUDE.md` operator playbook.

- [ ] **(Major feature) Audio + full two-way conversation.** Hear a camera and talk
  back through it at the same time, from the web app and Apple Home. Today live view
  is video-only, and the web "Call" button (`arlomon/talk.py`, `web/call.js`, off by
  default via `audio.talk_enabled`) only sends browser mic → camera speaker; it is
  untested on a real camera and plays nothing back.
  - [ ] **Find out what the hardware allows (do first).** On a healthy camera: does
    its RTSP stream carry an audio track, and in what codec? Does the existing
    talk-back reach the speaker (RTP G.711 µ-law, UDP 5000)? The arlo-cam-api fork
    warns that sending audio while video is streaming tends to kill the audio; if
    that holds, simultaneous talk + live video needs another approach.
  - [ ] **Listen:** carry camera audio through the live HLS pipeline (`live.py`), then
    into recorded clips.
  - [ ] **Two-way in the web app:** play camera audio during a call, with echo
    cancellation. HLS lags by seconds, too slow for conversation, so this likely needs
    a low-latency path (WebRTC, e.g. go2rtc/MediaMTX). Browser mic access needs HTTPS.
  - [ ] **Apple Home:** send audio in the HomeKit stream (currently `-an`) and accept
    talk-back (pyhap has a talkback receiver).
  - Constraints: one RTSP client per camera, so audio must share the existing live
    session; watch battery drain and the RTSP wedge.

## P2 — lower priority

### Streaming / wedge reliability
- [~] **Validate wedge-prevention over time.** Gentle streaming shipped (≤2 patient
  attempts, SIGINT clean teardown, cooldown). Hypothesis: the old thrash (8-retry
  bursts + SIGKILL) was wedging cameras. Only real-world use over days confirms it.
  Watch `/api/logs` for `live:/snapshot: ffmpeg` failures and "RTSP never opened".
- [ ] **Serialize the motion recorder with live/snapshot.** The recorder opens RTSP
  independently, so a motion event during a live view can still collide on the
  camera's single stream. Groundwork is in (`LiveManager.camera_lock()` /
  `is_active()`); wrap `service._handle`'s record path in the per-camera lock, and
  skip/reuse when a live stream is already active.
- [ ] **Characterize natural deep-sleep** (shelved experiment). Run
  `pi/link_probe.py --passive` for a long soak, keepalive off, cameras untouched, to
  find the real sleep threshold without the probe keeping them awake. Determines
  whether keepalive is even needed and at what interval.
- [ ] **Revisit keepalive** once wedge + sleep are understood. Currently
  `policy: all` @ 150s (`pi/config.pi.yaml`). The earlier 150s "optimum" was likely
  measuring wedging, not sleep — re-tune or disable to save battery.
- [ ] **Consider a go2rtc / MediaMTX restreamer.** Pulls the camera's RTSP once
  (primed via arlomon), fans out to HLS + WebRTC (lower-latency live) and solves the
  single-stream concurrency cleanly. Also the cleanest base for HomeKit.
  `live.external_hls` already supports pointing at it.
- [ ] **If the on-demand path stays weak**, mimic the motion-trigger stream path for
  on-demand live (the camera's motion recording path seems more robust than
  UserStreamActive — worth probing).

### Operational / infra
- [ ] **Boot resilience after power loss.** First real cold-boot (2026-12-28) failed:
  two USB drives + an Ethernet-port change left it off the network; a warm reboot
  fixed it. Harden: mount the recordings drive by UUID with
  `nofail,x-systemd.device-timeout=10`; document the USB boot-order caveat
  (`pi/BOOT_ORDER_NOTES.md`); consider keeping only the boot SSD plugged in.

### Smaller fixes / polish
- [ ] **Trim the snapshot camera-upload fallback.** Now that the HLS/RTSP path works,
  the legacy camera-upload fallback just adds a 12s timeout on failure — shorten or
  drop it so failures return fast.
- [ ] **`/etc/hosts` sudo hostname warning** — cosmetic; add the hostname line.
- [ ] **Browser "always allow site" not persisting** (user-side) — re-prompts on each
  closed-loop check; check Claude site-permission settings.

## Done (recent)

- [x] **(Bug) Snapshot tile now persists + is shared across clients** (fixed
  2026-12-29). `service.snapshot` broadcasts `snapshot_ts` alongside `snapshot_url`
  over the live bus so every client's "newest wins" tile switches to the new
  snapshot; `/api/cameras` cache-busts `snapshot_url`; `store.save_snapshot` returns
  one shared timestamp so the broadcast and a later reload agree.
- [x] **Orchestration Phase 1 (observe-only rails)** — see the P1 item + design doc.
- [x] Live view: keep-stream-on fix, then **gentle streaming** (clean SIGINT teardown,
  no retry bursts, cooldown).
- [x] Snapshots: decode via HLS playlist (active) / clean `_launch` (cold); real JPEGs
  verified (0.3s active). Added ffmpeg failure logging.
- [x] Camera tile shows the most recent **motion-alert** image (newest wins).
- [x] Notifications, Home-mode (save-not-notify), battery alert ≤10%, camera
  disable/rename, diagnostics panel + persistent logs.
- [x] Keep-alive **adaptive tuner** + runtime control (`/api/keepalive`); link-state
  visibility; fast-fail live on an unreachable camera.
- [x] Boot persistence (systemd services enabled) + **passwordless** service restarts
  (sudoers drop-in).
- [x] Diagnostics tooling: `pi/link_probe.py` (WiFi assoc vs reachability),
  `pi/stream_probe.py` (can a camera open 554?), `find-pi.sh` (locate the Pi on LAN).
- [x] Copied recordings off the old pen drive onto the boot SSD.
- [x] Direct GitHub push from Claude (GitHub App installed); bundle workflow retired.
- [x] Pi is now a **git checkout** (public repo, anonymous HTTPS pull); deploy =
  `git pull` + restart. Committed the +x bit on deploy/pi scripts so `chmod +x`
  no longer dirties the tree and blocks pulls.
- [x] **Recovered AB0AD** (serial A6P10773AB0AD) via manual power cycle — back
  online, charging, reachable (2026-12-29).
- [x] **Operator playbook `CLAUDE.md`** — standing brief + action allowlist for the
  on-Pi Claude (triage-and-propose by default; kill switch; validation gate).

## Key facts / gotchas (reference)

- Cameras serve **one RTSP client at a time**; port 4000 = command (survives light
  idle), port 554 = RTSP (only after quality + UserStreamActive, takes ~3s).
- A **wedged** camera ACKs commands but never opens 554 — recoverable only by power
  cycle. Caused by stream churn; avoid hammering.
- Pi reachable via Tailscale name `arlo-hub-anthony-pl`, or mDNS/LAN `arlo-hub.local`;
  LAN IP is DHCP and changes.
- Base station (brianschrameck/arlo-cam-api) API on `:5000`; its `/userstreamactive`
  route is a **no-op stub** — use `/registerset {"UserStreamActive":1}` (what arlomon
  does).
- Deploy to the Pi: the Pi is now a **git checkout**, so deploy is
  `cd ~/arlo-monitor && bash deploy/update.sh` (does `git pull --ff-only` + restart).
  Claude pushes directly to `github.com/tejasukhavasi/arlo-hub` (GitHub App
  installed); the repo is **public**, so the Pi pulls anonymously over HTTPS — no key
  needed. The Mac `push-to-pi.sh` tarball path still works as a fallback.
- Health probe: `GET /api/healthz` (open, no token) returns the full health model.
  The observe-only watchdog is `pi/healer.py` / `healer.service`; incidents land in
  `data/incidents.jsonl`. Kill switch for future action phases: `AUTOPILOT_OFF` file.

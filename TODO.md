# arlomon — TODO / feature backlog

Status as of 2026-12-28. Priority: **P1 = high**, **P2 = low**.
`[ ]` open, `[x]` done, `[~]` in progress / needs validation.

## P1 — high priority

- [ ] **(Bug) Snapshot tile doesn't persist / isn't shared across clients.** After
  taking a snapshot, the camera thumbnail differs per client — one image on the
  phone, a different one on the Mac — and it isn't preserved as *the* server-side
  thumbnail; the update looks client-local. Likely cause: a manual snapshot updates
  only the requesting client's in-memory `cam.snapshot_url` / `snapshot_ts` in
  `web/app.js` and is **not broadcast over the live bus** (motion-alert thumbs are
  broadcast via `{"type":"camera"}`, snapshots aren't), so other clients keep what
  they last had until they re-fetch `/api/cameras`; per-client image caching on
  `/media/snapshots/<id>.jpg` compounds it. Fix: make the server the single source
  of truth — `service.snapshot` publishes a camera update to all clients after
  saving, and `/api/cameras` always returns the freshest, cache-busted
  `snapshot_url`+`snapshot_ts`. Reported 2026-12-28.

- [ ] **(Feature) HomeKit (Apple Home) bridge** — phase 1: motion sensors +
  arm/disarm + live view; HomeKit Secure Video later. Code is scaffolded
  (`arlomon/homekit.py`, optional `pyhap` dep, `homekit:` config, off by default)
  but **not deployed or validated**. Needs `pip install HAP-python` on the Pi.
  Note the dependency on streaming reliability (P2): live view must actually open
  RTSP or the Home app shows the same failure. Sub-tasks: pairing/accessory setup →
  motion sensors → arm/disarm → live view → HKSV.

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
  old "self-healing agent" item.**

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
- [ ] **Recover AB0AD** (serial A6P10773AB0AD) — manual. Its RTSP daemon is wedged
  (ACKs commands, refuses 554 for everything). Needs a **power cycle** (unplug/replug
  charger or reseat battery); software cannot recover it.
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
- Deploy to the Pi: `bash ~/src/arlo-monitor/deploy/push-to-pi.sh`. GitHub: Claude
  pushes directly to `github.com/tejasukhavasi/arlo-hub` (GitHub App installed) — no
  bundle needed.

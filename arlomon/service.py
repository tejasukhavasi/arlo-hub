"""The orchestrator: camera event -> record -> analyze -> store -> rules -> notify."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import time
import urllib.parse
from pathlib import Path

from .bus import Bus
from .config import Config
from .detection import Analyzer
from .homekit import HomeKitBridge
from .keepalive import KeepAlive
from .live import LiveManager
from .models import Camera, CameraEvent, EventKind, Mode, Severity, Signal
from .notify import Notifier, make_notifiers
from .recorder import extract_thumbnail, grab_frame, record_clip, record_live
from .rules import RuleEngine
from .sources import CameraSource, make_source
from .store import Store

log = logging.getLogger(__name__)

RECORD_KINDS = {EventKind.MOTION, EventKind.BUTTON, EventKind.AUDIO}


class Monitor:
    def __init__(self, cfg: Config, notifiers: list[Notifier] | None = None) -> None:
        self.cfg = cfg
        self.store = Store(cfg.data_dir)
        self.bus = Bus()
        self.rules = RuleEngine(cfg)
        self.analyzer = Analyzer(cfg.detection)
        self.notifiers = notifiers if notifiers is not None else make_notifiers(cfg.ntfy)
        self.source: CameraSource = make_source(cfg.source, self.on_event, self.on_camera)
        self.live = LiveManager(
            self.source, cfg.data_dir / "live",
            segment_seconds=cfg.live.segment_seconds, playlist_files=cfg.live.playlist_files,
            idle_timeout=cfg.live.idle_timeout, max_seconds=cfg.live.max_seconds,
            start_timeout=cfg.live.start_timeout, external_hls=cfg.live.external_hls,
        ) if cfg.live.enabled else None
        self.keepalive = KeepAlive(
            policy=cfg.live.keepalive,
            min_interval=cfg.live.keepalive_min_interval,
            max_interval=cfg.live.keepalive_max_interval,
            step=cfg.live.keepalive_step,
            grow_after=cfg.live.keepalive_grow_after,
        )
        self.homekit = HomeKitBridge(cfg.homekit, self)
        self._busy: dict[str, asyncio.Lock] = {}
        self._tasks: list[asyncio.Task] = []
        self._inflight: set[asyncio.Task] = set()
        self._started: float | None = None
        if self.store.get_setting("mode") is None:
            self.store.set_setting("mode", cfg.initial_mode.value)

    # ---- mode --------------------------------------------------------
    @property
    def mode(self) -> Mode:
        return Mode(self.store.get_setting("mode", Mode.AWAY.value))

    def set_mode(self, mode: Mode) -> None:
        self.store.set_setting("mode", mode.value)
        self.bus.publish("live", {"type": "mode", "mode": mode.value})
        self.homekit.on_mode(mode.value)

    # ---- health ------------------------------------------------------
    @staticmethod
    async def _tcp_ok(host: str | None, port: int, timeout: float = 1.5) -> bool:
        """Can we open a TCP connection? Proves a listener (e.g. the base
        station Flask API) is accepting, without assuming any HTTP route."""
        if not host:
            return False
        try:
            fut = asyncio.open_connection(host, port)
            _, writer = await asyncio.wait_for(fut, timeout)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return True
        except Exception:
            return False

    async def health_snapshot(self) -> dict:
        """A cheap, side-effect-free view of system health for the healer and
        the /api/healthz probe. Must never trigger a snapshot or stream: an
        active probe is exactly what churns cameras toward the RTSP wedge, so
        this only reads already-recorded state (freshness, battery, disk)."""
        now = time.time()
        rules = self.cfg.rules
        stale_after = max(60, rules.offline_after_minutes * 60)

        cams, online, stale, low_batt = [], 0, 0, 0
        for c in self.store.list_cameras():
            if self.store.camera_disabled(c.id):
                continue
            age = (now - c.last_seen) if c.last_seen else None
            _, s_ts = self.store.snapshot_info(c.id)
            ka = self.keepalive.tuners.get(c.id)
            is_stale = age is None or age > stale_after
            if c.online and not is_stale:
                online += 1
            if is_stale:
                stale += 1
            if c.battery is not None and c.battery <= rules.battery_low_percent:
                low_batt += 1
            cams.append({
                "id": c.id, "name": c.name, "online": bool(c.online), "stale": is_stale,
                "last_seen_age_s": round(age, 1) if age is not None else None,
                "battery": c.battery, "signal": c.signal,
                "reachable": ka.reachable if ka else None,
                "charging": (c.extra or {}).get("charging"),
                "snapshot_age_s": round(now - s_ts, 1) if s_ts else None,
            })

        cam_api = None
        api_url = getattr(self.source, "api", None)
        if api_url:
            p = urllib.parse.urlparse(api_url)
            cam_api = await self._tcp_ok(p.hostname, p.port or 5000)

        disk, disk_ok = {}, True
        try:
            du = shutil.disk_usage(self.store.media_dir)
            disk = {"free_gb": round(du.free / 2 ** 30, 2),
                    "used_pct": round(100 * du.used / du.total, 1)}
            disk_ok = du.free > 2 * 2 ** 30
        except Exception:
            pass

        temp = None
        try:
            raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()
            temp = round(int(raw) / 1000, 1)
        except Exception:
            pass

        checks = {
            "app": True,
            "cam_api": cam_api is not False,       # None (n/a, e.g. simulated) counts ok
            "disk_ok": disk_ok,
            "temp_ok": temp is None or temp < 82.0,
            "cameras_fresh": stale == 0,
        }
        return {
            "ok": all(checks.values()),
            "ts": now,
            "mode": self.mode.value,
            "uptime_s": round(now - self._started, 1) if self._started else None,
            "service": {"arlomon": True, "cam_api": cam_api},
            "cameras": cams,
            "camera_summary": {"total": len(cams), "online": online,
                               "stale": stale, "low_battery": low_batt},
            "disk": disk,
            "cpu_temp_c": temp,
            "live_subscribers": len(self.bus._subs.get("live", ())),
            "ntfy_configured": bool(self.cfg.ntfy.url),
            "checks": checks,
        }

    # ---- lifecycle ---------------------------------------------------
    async def start(self) -> None:
        self._started = time.time()
        await self.source.start()
        if self.live:
            self.live.start()
        self._tasks = [asyncio.create_task(self._health_loop()),
                       asyncio.create_task(self._retention_loop()),
                       asyncio.create_task(self._keepalive_loop())]
        try:
            self.homekit.start(asyncio.get_running_loop())
        except Exception:
            log.exception("homekit: failed to start bridge")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        self.homekit.stop()
        if self.live:
            await self.live.shutdown()
        await self.source.stop()
        if self._inflight:
            await asyncio.gather(*self._inflight, return_exceptions=True)
        self.store.close()

    # ---- on-demand snapshot ------------------------------------------
    async def snapshot(self, camera_id: str) -> str | None:
        """Ask the camera for a still, store it as the tile image, return its URL."""
        # Primary path: reuse the live pipeline, which reliably opens the camera's
        # RTSP server (keep-stream-on retry). If live is already running we just
        # steal a frame from its newest segment - no camera interaction.
        data = None
        if self.live:
            try:
                data = await self.live.snapshot_frame(camera_id)
            except Exception:
                log.exception("snapshot via live path failed for %s", camera_id)
        # Fallback: the camera's own upload-snapshot (unreliable on battery cams).
        if not data:
            data = await self.source.snapshot(camera_id)
        if not data:
            return None
        rel, ts = self.store.save_snapshot(camera_id, data)
        url = f"/media/{rel}?t={int(ts)}"
        cam = self.store.get_camera(camera_id)
        if cam:
            # Broadcast snapshot_url AND snapshot_ts so every other client's tile
            # (which picks the newest of snapshot_ts vs thumb_ts) actually switches
            # to the new snapshot instead of keeping its last alert thumbnail.
            self.bus.publish("live", {"type": "camera",
                                      "camera": {**cam.to_dict(),
                                                 "snapshot_url": url, "snapshot_ts": ts}})
        return url

    async def drain(self) -> None:
        """Wait for in-flight event processing (used by tests)."""
        while self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)

    # ---- callbacks from the camera source ----------------------------
    async def on_camera(self, cam: Camera) -> None:
        cfg_name = self.cfg.camera(cam.id).name
        if cfg_name:
            cam.name = cfg_name
        override = self.store.camera_name_override(cam.id)   # app rename wins
        if override:
            cam.name = override
        prev = self.store.get_camera(cam.id)
        self.store.upsert_camera(cam)
        if prev and not prev.online and cam.online:
            await self._emit_signal(Signal(cam.id, Severity.INFO, f"{cam.name} back online", ""))
        for s in self.rules.check_health([cam]):
            await self._emit_signal(s)
        self.bus.publish("live", {"type": "camera", "camera": cam.to_dict()})

    async def on_event(self, ev: CameraEvent) -> None:
        t = asyncio.create_task(self._process(ev))
        self._inflight.add(t)
        t.add_done_callback(self._inflight.discard)

    async def _process(self, ev: CameraEvent) -> None:
        if ev.kind in RECORD_KINDS and self.store.camera_disabled(ev.camera_id):
            log.info("camera %s is disabled; ignoring %s", ev.camera_id, ev.kind.value)
            return
        lock = self._busy.setdefault(ev.camera_id, asyncio.Lock())
        if ev.kind in RECORD_KINDS and lock.locked():
            log.info("%s already recording; folding event %s into it", ev.camera_id, ev.id)
            return
        async with lock:
            try:
                await self._handle(ev)
            except Exception:
                log.exception("failed to process event %s", ev.id)

    async def _handle(self, ev: CameraEvent) -> None:
        clip = thumb = None
        detections = []
        if ev.kind in RECORD_KINDS:
            clip = await self._record(ev)
            if clip:
                thumb = await extract_thumbnail(clip, self.store.media_path_for(
                    ev.camera_id, ev.id, ev.ts, ".jpg"))
                detections = await asyncio.to_thread(
                    self.analyzer.analyze, clip, self.cfg.camera(ev.camera_id))

        cam = self.store.get_camera(ev.camera_id)
        signal = self.rules.evaluate(ev, detections, self.mode, cam)
        self.store.add_event(ev, clip, thumb, detections, signal.severity.value)
        event = self.store.get_event(ev.id)
        for k in ("clip", "thumb"):
            event[f"{k}_url"] = f"/media/{event[k]}" if event.get(k) else None
        self.bus.publish("live", {"type": "event", "event": event})
        if ev.kind in RECORD_KINDS:
            self._homekit_motion(ev.camera_id)
        await self._emit_signal(signal, thumb)

    async def _record(self, ev: CameraEvent) -> Path | None:
        cid = ev.camera_id
        out = self.store.media_path_for(cid, ev.id, ev.ts, ".mp4")

        def keepalive():
            return self.source.wake(cid)

        if self.source.single_client and self.live and self.live.can_share:
            # Never open a second connection: record from the shared live stream.
            st = await self.live.acquire(cid)
            if not st:
                return None
            try:
                return await record_live(st.playlist, out, self.cfg.clip_seconds,
                                         st.alive, keepalive=keepalive)
            finally:
                await self.live.release(st)

        url = await self.source.stream_url(cid)
        if not url:
            return None
        try:
            return await record_clip(url, out, self.cfg.clip_seconds, keepalive=keepalive)
        finally:
            await self.source.end_stream(cid)

    def _homekit_motion(self, camera_id: str) -> None:
        """Pulse the camera's HomeKit motion sensor (on now, off shortly after)."""
        if not self.homekit.available:
            return
        self.homekit.on_motion(camera_id, True)

        async def _reset():
            await asyncio.sleep(max(10, self.cfg.clip_seconds))
            self.homekit.on_motion(camera_id, False)

        t = asyncio.create_task(_reset())
        self._inflight.add(t)
        t.add_done_callback(self._inflight.discard)

    async def _emit_signal(self, s: Signal, image: Path | None = None) -> None:
        if s.severity == Severity.INFO:
            return
        self.store.add_signal(s)
        self.bus.publish("live", {"type": "signal", "signal": s.to_dict()})
        link = f"{self.cfg.public_url}/#event/{s.event_id}" if s.event_id else self.cfg.public_url
        await asyncio.gather(*(n.send(s, link, image) for n in self.notifiers))

    # ---- background loops --------------------------------------------
    async def check_offline(self, now: float | None = None) -> None:
        for cam in self.rules.offline_cameras(self.store.list_cameras(), now):
            cam.online = False
            self.store.upsert_camera(cam)
            mins = int(((now or time.time()) - (cam.last_seen or 0)) / 60)
            await self._emit_signal(Signal(cam.id, Severity.WARNING, f"Camera offline: {cam.name}",
                                           f"No contact for {mins} minutes.", labels=["offline"]))
            self.bus.publish("live", {"type": "camera", "camera": cam.to_dict()})

    async def _health_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.check_offline()
                # Continuous battery monitoring: alert on low battery even if a
                # camera hasn't sent an update recently (dedup is in the rules).
                for s in self.rules.check_health(self.store.list_cameras()):
                    await self._emit_signal(s)
            except Exception:
                log.exception("health check failed")

    async def _keepalive_loop(self) -> None:
        """Poke cameras per policy so they stay reachable, letting the tuner find
        the longest workable interval per camera (see keepalive.py)."""
        # Only run if the source actually overrides keepalive_poke (not the base stub).
        if type(self.source).keepalive_poke is CameraSource.keepalive_poke:
            log.info("keepalive: source has no poke mechanism; loop disabled")
            return
        # Keep looping even when policy is "off" so it can be flipped on at runtime.
        tick = max(1, self.cfg.live.keepalive_tick)
        while True:
            await asyncio.sleep(tick)
            if self.keepalive.policy == "off":
                continue
            now = time.monotonic()
            try:
                for cam in self.store.list_cameras():
                    charging = (cam.extra or {}).get("charging")
                    if not self.keepalive.applies(charging):
                        continue
                    if not self.keepalive.due(cam.id, now):
                        continue
                    ok = bool(await self.source.keepalive_poke(cam.id))
                    t = self.keepalive.tuner(cam.id)
                    was = t.reachable
                    self.keepalive.record(cam.id, ok, time.monotonic())
                    self._note_reachability(cam, was, t.reachable)
            except Exception:
                log.exception("keepalive loop iteration failed")

    def _keepalive_ever_on(self) -> bool:
        return self.keepalive.policy in ("charging", "all")

    def _note_reachability(self, cam, was, now_reach) -> None:
        """Log transitions and push online state to the UI when it flips."""
        if was == now_reach:
            return
        t = self.keepalive.tuner(cam.id)
        if now_reach:
            log.info("keepalive: %s REACHABLE (interval now %.0fs)", cam.id, t.interval)
        else:
            ceil = t.last_drop_interval
            log.warning("keepalive: %s UNREACHABLE after poke at %.0fs interval "
                        "(proven-stable %.0fs); camera slept",
                        cam.id, ceil or t.interval, t.proven or 0)
        cam.online = bool(now_reach)
        self.store.upsert_camera(cam)
        d = cam.to_dict()
        d["reachable"] = now_reach
        self.bus.publish("live", {"type": "camera", "camera": d})

    async def source_reachable(self, camera_id: str) -> bool | None:
        probe = getattr(self.source, "reachable", None)
        if probe is None:
            return None
        try:
            return await probe(camera_id)
        except Exception:
            return None

    async def _retention_loop(self) -> None:
        while True:
            try:
                n = await asyncio.to_thread(self.store.enforce_retention, self.cfg.retention_days,
                                            int(self.cfg.max_storage_gb * 1024 ** 3))
                if n:
                    log.info("retention removed %d events", n)
            except Exception:
                log.exception("retention failed")
            await asyncio.sleep(3600)

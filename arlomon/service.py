"""The orchestrator: camera event -> record -> analyze -> store -> rules -> notify."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from .bus import Bus
from .config import Config
from .detection import Analyzer
from .live import LiveManager
from .models import Camera, CameraEvent, EventKind, Mode, Severity, Signal
from .notify import Notifier, make_notifiers
from .recorder import extract_thumbnail, grab_frame, record_clip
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
        self._busy: dict[str, asyncio.Lock] = {}
        self._tasks: list[asyncio.Task] = []
        self._inflight: set[asyncio.Task] = set()
        if self.store.get_setting("mode") is None:
            self.store.set_setting("mode", cfg.initial_mode.value)

    # ---- mode --------------------------------------------------------
    @property
    def mode(self) -> Mode:
        return Mode(self.store.get_setting("mode", Mode.AWAY.value))

    def set_mode(self, mode: Mode) -> None:
        self.store.set_setting("mode", mode.value)
        self.bus.publish("live", {"type": "mode", "mode": mode.value})

    # ---- lifecycle ---------------------------------------------------
    async def start(self) -> None:
        await self.source.start()
        if self.live:
            self.live.start()
        self._tasks = [asyncio.create_task(self._health_loop()),
                       asyncio.create_task(self._retention_loop())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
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
        rel = self.store.save_snapshot(camera_id, data)
        url = f"/media/{rel}?t={int(time.time())}"
        cam = self.store.get_camera(camera_id)
        if cam:
            self.bus.publish("live", {"type": "camera",
                                      "camera": {**cam.to_dict(), "snapshot_url": url}})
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
            url = await self.source.stream_url(ev.camera_id)
            if url:
                try:
                    clip = await record_clip(
                        url, self.store.media_path_for(ev.camera_id, ev.id, ev.ts, ".mp4"),
                        self.cfg.clip_seconds,
                        keepalive=lambda: self.source.wake(ev.camera_id))
                finally:
                    await self.source.end_stream(ev.camera_id)
            if clip:
                thumb = await extract_thumbnail(clip, self.store.media_path_for(
                    ev.camera_id, ev.id, ev.ts, ".jpg"))
                detections = await asyncio.to_thread(
                    self.analyzer.analyze, clip, self.cfg.camera(ev.camera_id))

        cam = self.store.get_camera(ev.camera_id)
        signal = self.rules.evaluate(ev, detections, self.mode, cam)
        self.store.add_event(ev, clip, thumb, detections, signal.severity.value)
        event = self.store.get_event(ev.id)
        self.bus.publish("live", {"type": "event", "event": event})
        await self._emit_signal(signal, thumb)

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

"""Turns camera events + detections into signals (the things that reach your phone).

Decision order for a motion event:
  1. Is the camera armed in the current mode?           no  -> info (timeline only)
  2. Is object detection on and the camera has alert_labels?
       require a matching label above min confidence
       (and inside one of alert_zones, if set)          no  -> info
     otherwise require confirmed pixel motion           no  -> info
  3. Within cooldown for this camera?                    yes -> info
  4. Quiet hours?                                        yes -> downgrade alert to warning
"""
from __future__ import annotations

import time
from datetime import datetime

from .config import Config
from .models import Camera, CameraEvent, Detection, EventKind, Mode, Severity, Signal


def _in_quiet_hours(spec: str | None, now: float) -> bool:
    if not spec:
        return False
    start_s, end_s = spec.split("-")
    t = datetime.fromtimestamp(now)
    minutes = t.hour * 60 + t.minute
    sh, sm = map(int, start_s.split(":"))
    eh, em = map(int, end_s.split(":"))
    start, end = sh * 60 + sm, eh * 60 + em
    return start <= minutes < end if start <= end else (minutes >= start or minutes < end)


class RuleEngine:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._last_alert: dict[str, float] = {}
        self._battery_warned: set[str] = set()

    def evaluate(self, ev: CameraEvent, detections: list[Detection], mode: Mode,
                 camera: Camera | None = None) -> Signal:
        """Always returns a Signal; severity INFO means 'record but don't push'."""
        name = (camera.name if camera else None) or self.cfg.camera(ev.camera_id).name or ev.camera_id
        cam_cfg = self.cfg.camera(ev.camera_id)

        if ev.kind == EventKind.BUTTON:
            return Signal(ev.camera_id, Severity.ALERT, f"Doorbell: {name}",
                          "Someone pressed the doorbell.", ev.id, ["doorbell"])

        if ev.kind in (EventKind.MOTION, EventKind.AUDIO):
            return self._motion(ev, detections, mode, name, cam_cfg)

        return Signal(ev.camera_id, Severity.INFO, f"{name}: {ev.kind.value}", "", ev.id)

    def _motion(self, ev, detections, mode, name, cam_cfg) -> Signal:
        labels = sorted({d.label for d in detections})
        info = lambda why: Signal(ev.camera_id, Severity.INFO, f"Activity: {name}", why, ev.id, labels)

        if mode == Mode.DISARMED or mode.value not in cam_cfg.arm_modes:
            return info(f"Camera not armed in {mode.value} mode.")

        det_cfg = self.cfg.detection
        if det_cfg.objects_enabled and cam_cfg.alert_labels:
            hits = [d for d in detections
                    if d.label in cam_cfg.alert_labels
                    and d.confidence >= det_cfg.objects_min_confidence
                    and (not cam_cfg.alert_zones or d.zone in cam_cfg.alert_zones)]
            if not hits:
                return info("No alert-worthy objects detected.")
            best = max(hits, key=lambda d: d.confidence)
            where = f" in {best.zone}" if best.zone else ""
            msg = f"{best.label.capitalize()} detected{where} ({best.confidence:.0%})."
            hit_labels = sorted({d.label for d in hits})
        else:
            if det_cfg.motion_enabled and not any(d.label == "motion" for d in detections):
                return info("Sensor triggered but no motion visible in the clip.")
            msg, hit_labels = "Motion detected.", labels or ["motion"]

        now = ev.ts
        last = self._last_alert.get(ev.camera_id)
        if last is not None and now - last < self.cfg.rules.cooldown_seconds:
            return info("Within cooldown of a previous alert.")
        self._last_alert[ev.camera_id] = now

        sev = Severity.ALERT
        if _in_quiet_hours(self.cfg.rules.quiet_hours, now):
            sev = Severity.WARNING
        return Signal(ev.camera_id, sev, f"{name}: {', '.join(hit_labels)}", msg, ev.id, hit_labels)

    # ---- health ------------------------------------------------------
    def check_health(self, cameras: list[Camera], now: float | None = None) -> list[Signal]:
        now = now or time.time()
        out: list[Signal] = []
        low = self.cfg.rules.battery_low_percent
        for cam in cameras:
            if cam.battery is not None:
                if cam.battery <= low and cam.id not in self._battery_warned:
                    self._battery_warned.add(cam.id)
                    out.append(Signal(cam.id, Severity.WARNING, f"Battery low: {cam.name}",
                                      f"Battery at {cam.battery}%.", labels=["battery"]))
                elif cam.battery > low + 5:
                    self._battery_warned.discard(cam.id)
        return out

    def offline_cameras(self, cameras: list[Camera], now: float | None = None) -> list[Camera]:
        now = now or time.time()
        limit = self.cfg.rules.offline_after_minutes * 60
        return [c for c in cameras if c.online and c.last_seen and now - c.last_seen > limit]

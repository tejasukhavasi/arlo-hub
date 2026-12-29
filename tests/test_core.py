import time
from pathlib import Path

import numpy as np

from arlomon.config import CameraConfig, Config, DetectionConfig, load_config
from arlomon.detection import Analyzer
from arlomon.detection.motion import MotionDetector
from arlomon.detection.objects import COCO, postprocess
from arlomon.detection.zones import assign_zones, point_in_polygon
from arlomon.models import Camera, CameraEvent, Detection, EventKind, Mode, Severity, Signal
from arlomon.rules import RuleEngine, _in_quiet_hours
from arlomon.sources.simulated import make_clip
from arlomon.store import Store

ROOT = Path(__file__).resolve().parent.parent


def test_example_config_loads():
    cfg = load_config(ROOT / "config.example.yaml")
    assert cfg.camera("front_door").arm_modes == ["away", "home"]
    assert cfg.camera("unknown").arm_modes == ["away"]


# ---------- store ----------
def test_store_roundtrip_and_retention(tmp_path):
    s = Store(tmp_path)
    s.upsert_camera(Camera("c1", "Cam", battery=50))
    old = CameraEvent("c1", EventKind.MOTION, ts=time.time() - 40 * 86400)
    new = CameraEvent("c1", EventKind.MOTION)
    clip = s.media_path_for("c1", old.id, old.ts, ".mp4"); clip.write_bytes(b"x" * 10)
    s.add_event(old, clip=clip, severity="info")
    s.add_event(new, detections=[Detection("person", .9, (0, 0, .1, .1))], severity="alert")
    assert s.get_event(new.id)["labels"] == ["person"]
    assert [e["id"] for e in s.list_events(alerts_only=True)] == [new.id]
    assert s.enforce_retention(30, 10 ** 9) == 1
    assert not clip.exists() and s.get_event(old.id) is None
    s.add_signal(Signal("c1", Severity.ALERT, "t", "m"))
    assert len(s.list_signals()) == 1


def test_tile_image_latest_alert_and_snapshot(tmp_path):
    s = Store(tmp_path)
    s.upsert_camera(Camera("c1", "Cam"))
    # No alerts yet -> no thumb.
    assert s.latest_thumb_info("c1") == (None, None)
    assert s.snapshot_info("c1") == (None, None)
    # Two alerts; the newer one's thumbnail wins, with its event time.
    e1 = CameraEvent("c1", EventKind.MOTION, ts=1000.0)
    e2 = CameraEvent("c1", EventKind.MOTION, ts=2000.0)
    t1 = s.media_path_for("c1", e1.id, e1.ts, ".jpg"); t1.write_bytes(b"j")
    t2 = s.media_path_for("c1", e2.id, e2.ts, ".jpg"); t2.write_bytes(b"j")
    s.add_event(e1, thumb=t1, severity="alert")
    s.add_event(e2, thumb=t2, severity="alert")
    rel, ts = s.latest_thumb_info("c1")
    assert ts == 2000.0 and rel == s.rel(t2)
    # An on-demand snapshot records its own timestamp, returned for reuse by the
    # broadcast + cache-bust so every client's tile converges on it.
    rel, snap_ts = s.save_snapshot("c1", b"snap")
    assert rel and snap_ts > 0
    srel, sts = s.snapshot_info("c1")
    assert srel == rel and sts == snap_ts
    assert snap_ts > ts  # newer than the latest alert thumbnail -> snapshot wins


# ---------- zones ----------
def test_zones():
    sq = [[0, .5], [1, .5], [1, 1], [0, 1]]
    assert point_in_polygon(.5, .75, sq) and not point_in_polygon(.5, .25, sq)
    d = assign_zones([Detection("person", .9, (.4, .2, .1, .5))], {"porch": sq})  # feet at y=.7
    assert d[0].zone == "porch"


# ---------- rules ----------
def _engine(**kw):
    cfg = Config(cameras={"c1": CameraConfig(name="Front", arm_modes=["away", "home"],
                                             alert_labels=["person"], alert_zones=kw.get("zones", []))})
    cfg.detection.objects_enabled = kw.get("objects", True)
    return RuleEngine(cfg)


def test_rules_object_mode_and_cooldown():
    r = _engine()
    person = [Detection("person", .8, (0, 0, .1, .1), zone="porch")]
    ev = lambda t: CameraEvent("c1", EventKind.MOTION, ts=t)
    assert r.evaluate(ev(1000), person, Mode.AWAY).severity == Severity.ALERT
    assert r.evaluate(ev(1010), person, Mode.AWAY).severity == Severity.INFO       # cooldown
    assert r.evaluate(ev(2000), person, Mode.DISARMED).severity == Severity.INFO
    assert r.evaluate(ev(3000), [Detection("cat", .9, (0, 0, .1, .1))], Mode.AWAY).severity == Severity.INFO
    assert r.evaluate(ev(4000), person, Mode.HOME).severity == Severity.ALERT


def test_rules_zone_filter_and_motion_only():
    r = _engine(zones=["porch"])
    outside = [Detection("person", .8, (0, 0, .1, .1), zone=None)]
    assert r.evaluate(CameraEvent("c1", EventKind.MOTION, ts=1), outside, Mode.AWAY).severity == Severity.INFO
    m = _engine(objects=False)
    assert m.evaluate(CameraEvent("c1", EventKind.MOTION, ts=1), [], Mode.AWAY).severity == Severity.INFO
    assert m.evaluate(CameraEvent("c1", EventKind.MOTION, ts=2),
                      [Detection("motion", .5, (0, 0, .2, .2))], Mode.AWAY).severity == Severity.ALERT


def test_doorbell_always_alerts_and_battery_once():
    r = _engine()
    assert r.evaluate(CameraEvent("c1", EventKind.BUTTON), [], Mode.DISARMED).severity == Severity.ALERT
    cam = Camera("c1", "Front", battery=15)
    assert len(r.check_health([cam])) == 1 and r.check_health([cam]) == []


def test_quiet_hours():
    t = time.mktime(time.strptime("2026-11-25 23:30", "%Y-%m-%d %H:%M"))
    assert _in_quiet_hours("23:00-06:00", t) and not _in_quiet_hours("08:00-17:00", t)


# ---------- detection ----------
def test_motion_detector_on_synthetic_clips(tmp_path):
    a = Analyzer(DetectionConfig())
    moving = a.analyze(make_clip(tmp_path / "m.mp4", True, seed=1), CameraConfig())
    still = a.analyze(make_clip(tmp_path / "s.mp4", False, seed=1), CameraConfig())
    assert [d.label for d in moving] == ["motion"]
    assert still == []


def test_motion_detector_needs_two_frames():
    assert MotionDetector().detect([np.zeros((10, 10, 3), np.uint8)]) == []


def test_yolo_postprocess():
    n, C = 3, len(COCO)
    out = np.zeros((1, 4 + C, n), np.float32)
    # a person box centred at (320, 320) 100x200 in letterboxed 640 space, plus a duplicate and a low-conf car
    out[0, :4, 0] = [320, 320, 100, 200]; out[0, 4 + 0, 0] = .9
    out[0, :4, 1] = [322, 318, 100, 200]; out[0, 4 + 0, 1] = .8
    out[0, :4, 2] = [100, 100, 50, 50];   out[0, 4 + 2, 2] = .2
    dets = postprocess(out, scale=0.5, pad=(0, 140), orig_wh=(1280, 720), min_conf=.5, keep={"person"})
    assert len(dets) == 1 and dets[0].label == "person"
    x, y, w, h = dets[0].box
    assert abs(x - (270 / .5) / 1280) < 1e-3 and abs(w - 200 / 1280) < 1e-3
    assert abs(y - ((220 - 140) / .5) / 720) < 1e-3

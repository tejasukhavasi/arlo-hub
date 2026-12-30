"""Phase-1 orchestration: /api/healthz endpoint and the healer's edge logic."""
import importlib.util
from pathlib import Path

from starlette.testclient import TestClient

from arlomon.api import create_app
from arlomon.config import CameraConfig, Config
from arlomon.service import Monitor


def make(tmp_path, **kw):
    cfg = Config(data_dir=tmp_path, source={"type": "simulated", "interval": 0},
                 cameras={"front_door": CameraConfig(name="Front door")}, **kw)
    return cfg, Monitor(cfg)


def test_healthz_shape(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        h = c.get("/api/healthz").json()
    assert h["ok"] is True
    assert {"checks", "cameras", "camera_summary", "disk", "service"} <= set(h)
    assert h["checks"]["app"] is True
    assert h["service"]["arlomon"] is True
    # simulated source has no base-station API -> cam_api is N/A and counts ok
    assert h["service"]["cam_api"] is None
    assert h["checks"]["cam_api"] is True
    assert h["camera_summary"]["total"] >= 1


def test_healthz_is_open_without_token(tmp_path):
    # The local healer must be able to poll health even when the UI is locked.
    cfg, mon = make(tmp_path, auth_token="secret")
    with TestClient(create_app(cfg, mon)) as c:
        assert c.get("/api/healthz").status_code == 200
        assert c.get("/api/cameras").status_code == 401   # protected, by contrast


def _load_healer():
    path = Path(__file__).resolve().parent.parent / "pi" / "healer.py"
    spec = importlib.util.spec_from_file_location("healer", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_healer_conditions_edges():
    h = _load_healer()
    # Unreachable app is a single condition.
    assert set(h.conditions(None)) == {"app_unreachable"}
    # All-green health yields no conditions.
    healthy = {"ok": True, "cameras": [],
               "checks": {"app": True, "cam_api": True, "disk_ok": True,
                          "temp_ok": True, "cameras_fresh": True}}
    assert h.conditions(healthy) == {}
    # Failing checks and bad cameras each surface as their own keyed condition.
    bad = {"ok": False, "disk": {},
           "checks": {"app": True, "cam_api": False, "disk_ok": True,
                      "temp_ok": True, "cameras_fresh": False},
           "cameras": [{"id": "c1", "name": "Backyard", "stale": True,
                        "last_seen_age_s": 600, "battery": 15}]}
    cond = h.conditions(bad)
    assert "check:cam_api" in cond
    assert "camera_stale:c1" in cond
    assert "camera_low_battery:c1" in cond

"""API tests for the new camera-control routes (live, snapshot, talk flags)."""
from starlette.testclient import TestClient

from arlomon.api import create_app
from arlomon.config import AudioConfig, CameraConfig, Config, LiveConfig
from arlomon.service import Monitor


def make(tmp_path, **kw):
    cfg = Config(data_dir=tmp_path, clip_seconds=2,
                 source={"type": "simulated", "interval": 0},
                 cameras={"front_door": CameraConfig(name="Front door")}, **kw)
    return cfg, Monitor(cfg)


def test_cameras_expose_capabilities(tmp_path):
    cfg, mon = make(tmp_path, audio=AudioConfig(talk_enabled=True))
    with TestClient(create_app(cfg, mon)) as c:
        cams = {x["id"]: x for x in c.get("/api/cameras").json()}
        fd = cams["front_door"]
        assert "can_live" in fd and "snapshot_url" in fd
        assert fd["can_talk"] is True            # talk enabled + no capability list


def test_talk_disabled_by_default(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        cams = {x["id"]: x for x in c.get("/api/cameras").json()}
        assert cams["front_door"]["can_talk"] is False


def test_snapshot_route_returns_url(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        r = c.post("/api/cameras/front_door/snapshot")
        assert r.status_code == 200
        url = r.json()["snapshot_url"]
        assert url.startswith("/media/snapshots/front_door.jpg")
        # and it now shows up as the tile image
        cams = {x["id"]: x for x in c.get("/api/cameras").json()}
        assert cams["front_door"]["snapshot_url"].startswith("/media/snapshots/front_door.jpg")


def test_snapshot_unknown_camera_404(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        assert c.post("/api/cameras/nope/snapshot").status_code == 404


def test_live_unknown_camera_404(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        assert c.post("/api/cameras/nope/live").status_code == 404


def test_live_disabled_returns_503(tmp_path):
    cfg, mon = make(tmp_path, live=LiveConfig(enabled=False))
    with TestClient(create_app(cfg, mon)) as c:
        assert c.post("/api/cameras/front_door/live").status_code == 503
        assert c.get("/api/cameras").json()[0]["can_live"] is False


def test_rename_camera_persists_and_overrides(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        r = c.put("/api/cameras/front_door", json={"name": "Garage Side"})
        assert r.status_code == 200 and r.json()["name"] == "Garage Side"
        cams = {x["id"]: x for x in c.get("/api/cameras").json()}
        assert cams["front_door"]["name"] == "Garage Side"
        # clearing it falls back to the underlying name
        c.put("/api/cameras/front_door", json={"name": ""})
        cams = {x["id"]: x for x in c.get("/api/cameras").json()}
        assert cams["front_door"]["name"] != "Garage Side"


def test_rename_unknown_camera_404(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        assert c.put("/api/cameras/nope", json={"name": "x"}).status_code == 404


def _cams(c):
    return {x["id"]: x for x in c.get("/api/cameras").json()}


def test_disable_and_enable_camera(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        assert _cams(c)["front_door"]["enabled"] is True
        r = c.put("/api/cameras/front_door", json={"enabled": False})
        assert r.status_code == 200 and r.json()["enabled"] is False
        assert mon.store.camera_disabled("front_door") is True
        assert _cams(c)["front_door"]["enabled"] is False
        c.put("/api/cameras/front_door", json={"enabled": True})
        assert mon.store.camera_disabled("front_door") is False


def test_disabled_camera_drops_events(tmp_path):
    import asyncio
    from arlomon.models import CameraEvent, EventKind
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)):
        mon.store.set_camera_disabled("front_door", True)
        before = len(mon.store.list_events(limit=100))
        asyncio.run(mon._process(CameraEvent("front_door", EventKind.MOTION)))
        assert len(mon.store.list_events(limit=100)) == before  # nothing recorded


def test_live_file_rejects_traversal(tmp_path):
    cfg, mon = make(tmp_path)
    with TestClient(create_app(cfg, mon)) as c:
        assert c.get("/live/front_door/..%2f..%2fsecret").status_code in (400, 404)
        assert c.get("/live/front_door/missing.m3u8").status_code == 404

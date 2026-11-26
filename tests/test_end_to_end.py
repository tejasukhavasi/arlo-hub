"""Simulated camera -> record (ffmpeg) -> analyze -> rules -> store -> API."""
import asyncio

from starlette.testclient import TestClient

from arlomon.api import create_app
from arlomon.config import CameraConfig, Config
from arlomon.models import Severity
from arlomon.service import Monitor


class Capture:
    def __init__(self):
        self.sent = []

    async def send(self, signal, link, image):
        self.sent.append((signal, link, image))


def make(tmp_path, **kw):
    cfg = Config(data_dir=tmp_path, clip_seconds=3,
                 source={"type": "simulated", "interval": 0},
                 cameras={"front_door": CameraConfig(name="Front door")}, **kw)
    cap = Capture()
    return cfg, Monitor(cfg, notifiers=[cap]), cap


def test_pipeline_records_and_alerts(tmp_path):
    cfg, mon, cap = make(tmp_path)

    async def run():
        await mon.start()
        await mon.source.trigger("front_door", moving=True)
        await mon.drain()
        mon.rules._last_alert.clear()
        await mon.source.trigger("backyard", moving=False)   # PIR false alarm
        await mon.drain()
        await mon.stop()

    asyncio.run(run())
    from arlomon.store import Store
    s = Store(tmp_path)
    evs = {e["camera_id"]: e for e in s.list_events()}
    assert evs["front_door"]["severity"] == "alert" and evs["front_door"]["clip"]
    assert (s.media_dir / evs["front_door"]["thumb"]).exists()
    assert evs["backyard"]["severity"] == "info"
    alerts = [x for x in cap.sent if x[0].severity == Severity.ALERT]
    assert len(alerts) == 1 and alerts[0][1].endswith(f"#event/{evs['front_door']['id']}")


def test_api_and_auth(tmp_path):
    cfg, mon, _ = make(tmp_path, auth_token="secret")
    app = create_app(cfg, mon)
    with TestClient(app) as c:
        assert c.get("/").status_code == 200                       # shell is public
        assert c.get("/api/cameras").status_code == 401
        assert c.post("/api/login", json={"token": "nope"}).status_code == 401
        assert c.post("/api/login", json={"token": "secret"}).status_code == 200
        cams = c.get("/api/cameras").json()
        assert {x["id"] for x in cams} == {"front_door", "backyard"}
        assert c.put("/api/mode", json={"mode": "home"}).json() == {"mode": "home"}
        assert c.put("/api/mode", json={"mode": "party"}).status_code == 400

        r = c.post("/hooks/sim/trigger?camera=front_door")
        assert r.status_code == 200
        ev_id = r.json()["event_id"]
        c.portal.call(mon.drain)
        ev = c.get(f"/api/events/{ev_id}").json()
        assert ev["clip_url"].startswith("/media/")
        clip = c.get(ev["clip_url"], headers={"Range": "bytes=0-99"})
        assert clip.status_code == 206 and len(clip.content) == 100   # seekable on phones
        assert c.get("/api/events?alerts=1").status_code == 200

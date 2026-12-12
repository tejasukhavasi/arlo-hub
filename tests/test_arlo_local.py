"""Tests for the arlo-cam-api adapter: endpoint shapes, payload parsing, and the
stream/snapshot/talk calls. The HTTP layer is faked so no base station is needed."""
import asyncio
import io
import json

import pytest

from arlomon.sources import arlo_local
from arlomon.sources.arlo_local import ArloLocalSource


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200):
        super().__init__(data)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeHTTP:
    """Records requests and replies from a routing table keyed by 'METHOD path'."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, req, timeout=0):
        if isinstance(req, str):          # _get_snapshot_bytes passes a plain URL
            method, full_url, body = "GET", req, None
        else:
            method = req.get_method()
            full_url = req.full_url
            body = req.data.decode() if req.data else None
        # full_url like http://127.0.0.1:5000/device/XYZ/registerset
        path = full_url.split("5000", 1)[1] if "5000" in full_url else full_url
        self.calls.append((method, path, body))
        key = f"{method} {path}"
        payload = self.routes.get(key, self.routes.get(method, b""))
        if callable(payload):
            payload = payload(method, path, body)
        if isinstance(payload, str):
            payload = payload.encode()
        return FakeResponse(payload if isinstance(payload, (bytes, bytearray)) else b"")


def make_source(monkeypatch, routes):
    http = FakeHTTP(routes)
    monkeypatch.setattr(arlo_local.urllib.request, "urlopen", http)
    emitted, updated = [], []

    async def emit(ev):
        emitted.append(ev)

    async def update(cam):
        updated.append(cam)

    src = ArloLocalSource({"type": "arlo_local", "api_url": "http://127.0.0.1:5000"}, emit, update)
    return src, http, emitted, updated


def test_endpoints_use_device_base():
    # The fork is rooted at /device, not /camera (that path 404s).
    assert arlo_local.DEFAULT_ENDPOINTS["list"] == "GET /device"
    assert "/device/{serial}/registerset" in arlo_local.DEFAULT_ENDPOINTS["register_set"]
    assert "/camera" not in json.dumps(arlo_local.DEFAULT_ENDPOINTS)


def test_refresh_parses_list_and_status(monkeypatch):
    routes = {
        "GET /device": json.dumps([
            {"ip": "172.14.0.90", "hostname": "cam1", "serial_number": "ABC123",
             "friendly_name": "Front Door"},
        ]),
        "GET /device/ABC123": json.dumps(
            {"BatPercent": 76, "SignalStrengthIndicator": 3,
             "Capabilities": ["Speaker", "Microphone", "H.264Streaming"]}),
    }
    src, http, _, updated = make_source(monkeypatch, routes)
    asyncio.run(src.refresh())
    cam = src.cams["ABC123"]
    assert cam.name == "Front Door"
    assert cam.battery == 76 and cam.signal == 3
    assert cam.extra["ip"] == "172.14.0.90"
    assert "Speaker" in cam.extra["capabilities"]
    assert updated and updated[-1].id == "ABC123"


def test_stream_url_pokes_userstreamactive_and_returns_rtsp(monkeypatch):
    routes = {
        "GET /device": json.dumps([{"ip": "172.14.0.73", "serial_number": "CAM2"}]),
        "GET /device/CAM2": json.dumps({"BatPercent": 50}),
        "POST /device/CAM2/registerset": json.dumps({"result": True}),
    }
    src, http, _, _ = make_source(monkeypatch, routes)
    url = asyncio.run(src.stream_url("CAM2"))
    assert url == "rtsp://172.14.0.73/live"
    poke = [c for c in http.calls if c[0] == "POST" and c[1].endswith("/registerset")]
    assert poke and json.loads(poke[-1][2]) == {"UserStreamActive": 1}


def test_end_stream_sets_userstreamactive_zero(monkeypatch):
    routes = {"GET /device": json.dumps([{"ip": "1.2.3.4", "serial_number": "C"}]),
              "GET /device/C": b"", "POST /device/C/registerset": json.dumps({"result": True})}
    src, http, _, _ = make_source(monkeypatch, routes)
    asyncio.run(src.refresh())
    asyncio.run(src.end_stream("C"))
    poke = [c for c in http.calls if c[1].endswith("/registerset")][-1]
    assert json.loads(poke[2]) == {"UserStreamActive": 0}


def test_snapshot_requests_then_fetches(monkeypatch):
    jpg = b"\xff\xd8\xff\xe0JPEGDATA"
    state = {"uploaded": False}

    def snapshot_get(method, path, body):
        # First poll returns empty (not uploaded yet), then the bytes.
        if not state["uploaded"]:
            state["uploaded"] = True
            return b""
        return jpg

    routes = {
        "GET /device": json.dumps([{"ip": "172.14.0.9", "serial_number": "S"}]),
        "GET /device/S": b"",
        "POST /device/S/snapshot": json.dumps({"result": True}),
        "GET /snapshot/S": snapshot_get,
    }
    src, http, _, _ = make_source(monkeypatch, routes)
    src.snapshot_wait = 3
    asyncio.run(src.refresh())
    data = asyncio.run(src.snapshot("S"))
    assert data == jpg
    snap = [c for c in http.calls if c[1].endswith("/snapshot") and c[0] == "POST"][0]
    # The camera must upload to the gateway IP, not 127.0.0.1.
    assert json.loads(snap[2])["url"] == "http://172.14.0.1:5000/snapshot/S/"


def test_set_talk_toggles_speaker_and_mic(monkeypatch):
    routes = {
        "GET /device": json.dumps([{"ip": "172.14.0.5", "serial_number": "T"}]),
        "GET /device/T": b"",
        "POST /device/T/audiospeaker": json.dumps({"result": True}),
        "POST /device/T/audiomic": json.dumps({"result": True}),
    }
    src, http, _, _ = make_source(monkeypatch, routes)
    asyncio.run(src.refresh())
    asyncio.run(src.set_talk("T", True))
    assert src.audio_target("T") == "rtp://172.14.0.5:5000"
    spk = [c for c in http.calls if c[1].endswith("/audiospeaker")][-1]
    mic = [c for c in http.calls if c[1].endswith("/audiomic")][-1]
    assert json.loads(spk[2]) == {"enabled": True}
    assert json.loads(mic[2]) == {"enabled": True}


def test_webhook_without_serial_is_rejected(monkeypatch):
    src, _, emitted, _ = make_source(monkeypatch, {})
    cam = src._camera_from({"friendly_name": "no serial here"})
    assert cam is None


class _FakeReq:
    def __init__(self, qs=None):
        self.query_params = qs or {}


def test_parse_webhook_accepts_json_form_and_query():
    # JSON body (one fork)
    p = ArloLocalSource._parse_webhook(json.dumps({"serial_number": "S1"}).encode(), _FakeReq())
    assert p["serial_number"] == "S1"
    # urlencoded form body (another fork) -- this is the case that was 400ing
    p = ArloLocalSource._parse_webhook(b"serial_number=S2&friendly_name=Door&zone=yard", _FakeReq())
    assert p["serial_number"] == "S2" and p["friendly_name"] == "Door"
    # empty body but serial in the query string
    p = ArloLocalSource._parse_webhook(b"", _FakeReq({"serial_number": "S3"}))
    assert p["serial_number"] == "S3"
    # genuinely empty -> empty dict (still rejected upstream)
    assert ArloLocalSource._parse_webhook(b"", _FakeReq()) == {}

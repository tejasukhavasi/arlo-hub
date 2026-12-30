import asyncio
from types import SimpleNamespace

import pytest

from arlomon import homekit as hk
from arlomon.config import HomeKitConfig

if hk.HAP_AVAILABLE:
    from pyhap.loader import get_loader


def test_module_imports_without_pyhap():
    # pyhap is optional; the module must import regardless so the core app runs.
    assert hasattr(hk, "HomeKitBridge")
    assert isinstance(hk.HAP_AVAILABLE, bool)


def test_mode_mappings_round_trip():
    for mode in ("home", "away", "disarmed"):
        assert hk.HK_TO_MODE[hk.MODE_TO_HK[mode]] == mode


def test_resolutions_respects_cap():
    res = hk._resolutions(1280, 24)
    assert res and all(w <= 1280 for w, h, fps in res)
    assert [1920, 1080, 24] not in res
    # a tiny cap still yields at least one usable resolution
    assert hk._resolutions(100, 24)


def test_stream_cmd_has_srtp_and_rtsp():
    cmd = hk._stream_cmd("rtsp://10.0.0.5/live")
    assert "rtsp://10.0.0.5/live" in cmd
    assert "srtp://" in cmd and "{v_srtp_key}" in cmd


def test_bridge_inert_when_disabled():
    bridge = hk.HomeKitBridge(HomeKitConfig(enabled=False), service=object())
    assert bridge.available is False
    # start() is a no-op and must not raise even with a dummy service/loop.
    bridge.start(loop=None)
    bridge.on_motion("cam1", True)   # no accessories -> safe
    bridge.on_mode("away")
    bridge.stop()


def test_bridge_unavailable_without_pyhap(monkeypatch):
    monkeypatch.setattr(hk, "HAP_AVAILABLE", False)
    bridge = hk.HomeKitBridge(HomeKitConfig(enabled=True), service=object())
    assert bridge.available is False


def test_start_passes_configured_pincode_and_lan_address(monkeypatch, tmp_path):
    """Regression guard: the driver must get the configured PIN (else pyhap makes
    its own and pairing fails) and advertise on the home-LAN address."""
    captured: dict = {}

    class FakeDriver:
        def __init__(self, **kw):
            captured.update(kw)

        def add_accessory(self, accessory=None):
            captured["bridge"] = accessory

        def start(self):
            pass

        def stop(self):
            pass

    class FakeBridge:
        def __init__(self, driver, name):
            self.accessories = []

        def add_accessory(self, acc):
            self.accessories.append(acc)

    class FakeMotion:
        def __init__(self, driver, name, camera_id):
            self.camera_id = camera_id

    class FakeSecurity:
        def __init__(self, driver, name, caller):
            pass

        def set_mode(self, mode_str):
            pass

    monkeypatch.setattr(hk, "HAP_AVAILABLE", True)
    monkeypatch.setattr(hk, "AccessoryDriver", FakeDriver, raising=False)
    monkeypatch.setattr(hk, "Bridge", FakeBridge, raising=False)
    monkeypatch.setattr(hk, "MotionAccessory", FakeMotion, raising=False)
    monkeypatch.setattr(hk, "SecuritySystem", FakeSecurity, raising=False)
    monkeypatch.setattr(hk.HomeKitBridge, "_local_ip", lambda self: "192.168.1.50")

    cam = SimpleNamespace(id="c1", name="Front")
    svc = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path, list_cameras=lambda: [cam]),
        mode=SimpleNamespace(value="away"), source=None, live=None)
    cfg = HomeKitConfig(enabled=True, cameras=False, motion_sensors=True,
                        security_system=True, pin="031-45-154", port=51826)

    bridge = hk.HomeKitBridge(cfg, svc)
    bridge.start(loop=SimpleNamespace())
    bridge.stop()

    assert captured["pincode"] == b"031-45-154"
    assert captured["address"] == "192.168.1.50"
    assert captured["port"] == 51826


# ---- against the real pyhap (skipped where the optional dep is missing) ------
needs_hap = pytest.mark.skipif(not hk.HAP_AVAILABLE, reason="HAP-python not installed")


class FakeProc:
    def __init__(self):
        self.returncode = None
        self.pid = 1
        self.terminated = False
        self._done = asyncio.Event()

    def terminate(self):
        self.terminated = True
        self.returncode = 0
        self._done.set()

    async def wait(self):
        await self._done.wait()

    async def communicate(self):
        await self.wait()
        return b"", b""


class FakeCaller:
    def __init__(self, src="/tmp/live/c1/index.m3u8"):
        self.src = src
        self.gate = None

    async def live_input(self, camera_id):
        if self.gate:
            await self.gate.wait()
        return self.src

    def touch(self, camera_id):
        return True


CONFIG = {"address": "192.168.1.9", "v_port": 5000, "v_srtp_key": "a2V5", "v_ssrc": 7,
          "v_payload_type": b"\x63", "v_max_bitrate": 299, "fps": 24,
          "width": 1280, "height": 720}


def hap_camera(caller):
    options = {"video": hk._video_options(1280, 24),
               "audio": {"codecs": [{"type": "OPUS", "samplerate": 24}]},
               "srtp": True, "address": "192.168.1.50"}
    driver = SimpleNamespace(loader=get_loader(), add_job=lambda *a: None)
    cam = hk.ArloHapCamera(options, driver, "Front", "c1", caller)
    session = {"id": "s1", "stream_idx": 0}
    cam.sessions["s1"] = session
    return cam, session


def spawn_recorder(monkeypatch):
    calls = []

    async def spawn(*cmd, **kw):
        calls.append((cmd, FakeProc()))
        return calls[-1][1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return calls


@needs_hap
def test_camera_accessory_builds_with_real_pyhap():
    """Regression: int profiles/levels made every camera fail to construct, so
    Apple Home only ever saw the motion sensors."""
    cam, _ = hap_camera(FakeCaller())
    assert cam.get_service("CameraRTPStreamManagement") is not None


@needs_hap
def test_stream_start_and_stop_own_the_ffmpeg_process(monkeypatch):
    calls = spawn_recorder(monkeypatch)

    async def go():
        cam, session = hap_camera(FakeCaller())
        assert await cam.start_stream(session, dict(CONFIG)) is True
        cmd, proc = calls[0]
        assert cmd[cmd.index("-payload_type") + 1] == "99"
        assert cmd[cmd.index("-i") + 1] == "/tmp/live/c1/index.m3u8"
        assert await cam.reconfigure_stream(session, dict(CONFIG)) is True
        assert len(calls) == 1
        await cam.stop_stream(session)
        assert proc.terminated

    asyncio.run(go())


@needs_hap
def test_closing_the_tile_while_camera_wakes_starts_nothing(monkeypatch):
    calls = spawn_recorder(monkeypatch)

    async def go():
        caller = FakeCaller()
        caller.gate = asyncio.Event()
        cam, session = hap_camera(caller)
        start = asyncio.create_task(cam.start_stream(session, dict(CONFIG)))
        await asyncio.sleep(0)
        await cam.stop_stream(session)
        cam.sessions.pop("s1")
        caller.gate.set()
        assert await start is False
        assert calls == []
        assert "s1" in cam.sessions     # pyhap deletes it after a failed start

    asyncio.run(go())


def test_snapshot_never_starts_a_stream(tmp_path):
    (tmp_path / "c1.jpg").write_bytes(b"jpeg")
    # No snapshot_frame/ensure on the fake: calling either would raise.
    live = SimpleNamespace(external_hls=None, is_active=lambda cid: False)
    store = SimpleNamespace(media_dir=tmp_path, snapshot_rel=lambda cid: "c1.jpg")
    caller = hk._Call(None, SimpleNamespace(live=live, store=store))
    assert asyncio.run(caller._snapshot("c1")) == b"jpeg"


def test_cameras_are_added_after_existing_accessories(monkeypatch, tmp_path):
    """Accessory ids follow add order; cameras must not renumber the sensors."""
    added = []
    bridge_cls = lambda d, n: SimpleNamespace(add_accessory=added.append)  # noqa: E731
    driver = SimpleNamespace(add_accessory=lambda accessory: None, start=lambda: None,
                             stop=lambda: None)
    monkeypatch.setattr(hk, "HAP_AVAILABLE", True)
    monkeypatch.setattr(hk, "AccessoryDriver", lambda **kw: driver)
    monkeypatch.setattr(hk, "Bridge", bridge_cls)
    monkeypatch.setattr(hk, "_video_options", lambda w, f: {})
    monkeypatch.setattr(hk, "MotionAccessory", lambda d, n, cid: f"motion-{cid}", raising=False)
    monkeypatch.setattr(hk, "ArloHapCamera", lambda o, d, n, cid, c: f"camera-{cid}",
                        raising=False)
    monkeypatch.setattr(hk, "SecuritySystem",
                        lambda d, n, c: SimpleNamespace(set_mode=lambda m: None), raising=False)
    monkeypatch.setattr(hk.HomeKitBridge, "_local_ip", lambda self: "192.168.1.50")
    cams = [SimpleNamespace(id=i, name=i) for i in ("a", "b")]
    svc = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path, list_cameras=lambda: cams),
                          mode=SimpleNamespace(value="away"))
    hk.HomeKitBridge(HomeKitConfig(enabled=True), svc).start(loop=None)
    assert added[:2] == ["motion-a", "motion-b"]
    assert added[3:] == ["camera-a", "camera-b"]

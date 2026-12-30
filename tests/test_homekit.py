from types import SimpleNamespace

from arlomon import homekit as hk
from arlomon.config import HomeKitConfig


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

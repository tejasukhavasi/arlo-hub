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

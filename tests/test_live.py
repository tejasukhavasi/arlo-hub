"""Tests for the on-demand live-view manager: start, keepalive, idle reaping,
external-HLS passthrough. GStreamer is faked so no real pipeline runs."""
import asyncio

import pytest

from arlomon import live as livemod
from arlomon.live import LiveManager
from arlomon.sources.base import CameraSource


class StubSource(CameraSource):
    def __init__(self):
        super().__init__({}, None, None)
        self.started = []
        self.ended = []

    async def start(self): ...
    async def stream_url(self, cid):
        self.started.append(cid)
        return f"rtsp://10.0.0.1/live"
    async def end_stream(self, cid):
        self.ended.append(cid)


class FakeStream:
    """Stands in for asyncio.subprocess.Process and writes an HLS playlist."""
    def __init__(self, args):
        self.returncode = None
        self._args = args
        self.stderr = _Reader()
        # Find the output dir from the pipeline args and create a playable playlist.
        import pathlib
        pl = next(a.split("=", 1)[1] for a in args if a.startswith("playlist-location="))
        p = pathlib.Path(pl)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:1\nseg00000.ts\n")
        (p.parent / "seg00000.ts").write_bytes(b"\x47" * 188)

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    async def wait(self):
        self.returncode = self.returncode or 0
        return self.returncode


class _Reader:
    async def read(self, n=-1):
        return b""


@pytest.fixture
def fake_gst(monkeypatch):
    monkeypatch.setattr(livemod, "GST", "/usr/bin/gst-launch-1.0")

    async def fake_exec(*args, **kwargs):
        return FakeStream(list(args))

    monkeypatch.setattr(livemod.asyncio, "create_subprocess_exec", fake_exec)


def test_ensure_starts_stream_and_returns_hls(tmp_path, fake_gst):
    src = StubSource()
    mgr = LiveManager(src, tmp_path, start_timeout=3)

    async def go():
        info = await mgr.ensure("CAM")
        assert info["hls"] == "/live/CAM/index.m3u8"
        assert "CAM" in src.started
        assert (tmp_path / "CAM" / "index.m3u8").exists()
        # Second ensure reuses the running stream (no second launch).
        again = await mgr.ensure("CAM")
        assert again["hls"] == info["hls"]
        assert src.started.count("CAM") == 1
        await mgr.stop("CAM")
        assert "CAM" in src.ended
        assert "CAM" not in mgr.streams

    asyncio.run(go())


def test_reaper_stops_idle_streams(tmp_path, fake_gst):
    src = StubSource()
    mgr = LiveManager(src, tmp_path, idle_timeout=0.1, start_timeout=3)

    async def go():
        mgr.start()
        await mgr.ensure("CAM")
        assert "CAM" in mgr.streams
        await asyncio.sleep(6)   # reaper runs every 5s; idle_timeout is 0.1s
        assert "CAM" not in mgr.streams
        assert "CAM" in src.ended
        await mgr.shutdown()

    asyncio.run(go())


def test_external_hls_only_wakes_camera(tmp_path):
    src = StubSource()
    mgr = LiveManager(src, tmp_path, external_hls="http://pi:1984/stream.m3u8?src={id}")

    async def go():
        info = await mgr.ensure("CAM")
        assert info["external"] is True
        assert info["hls"] == "http://pi:1984/stream.m3u8?src=CAM"
        assert "CAM" in src.started   # camera still woken
        await mgr.shutdown()

    asyncio.run(go())


def test_unknown_stream_url_fails_cleanly(tmp_path, fake_gst):
    class NoUrl(StubSource):
        async def stream_url(self, cid):
            return None

    mgr = LiveManager(NoUrl(), tmp_path, start_timeout=2)
    assert asyncio.run(mgr.ensure("CAM")) is None

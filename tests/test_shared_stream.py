"""Recording and live view must share the camera's single RTSP connection."""
import asyncio
import shutil

import pytest

from arlomon import live as livemod
from arlomon import recorder
from arlomon import service as servicemod
from arlomon.config import Config
from arlomon.live import LiveManager
from arlomon.models import CameraEvent, EventKind
from arlomon.service import Monitor

from test_live import StubSource, fake_gst  # noqa: F401


def launches(src):
    return src.started.count("CAM")


def test_recording_joins_a_watched_stream_and_leaves_it_up(tmp_path, fake_gst):  # noqa: F811
    src = StubSource()
    mgr = LiveManager(src, tmp_path)

    async def go():
        await mgr.ensure("CAM")
        st = await mgr.acquire("CAM")
        assert launches(src) == 1
        await mgr.release(st)
        assert mgr.is_active("CAM")          # the viewer is still watching

    asyncio.run(go())


def test_viewer_can_join_and_leave_during_a_recording(tmp_path, fake_gst):  # noqa: F811
    src = StubSource()
    mgr = LiveManager(src, tmp_path)

    async def go():
        st = await mgr.acquire("CAM")
        assert await mgr.ensure("CAM")
        assert launches(src) == 1
        await mgr.stop("CAM")                # viewer closes; recording carries on
        assert mgr.is_active("CAM") and src.ended == []
        await mgr.release(st)
        assert not mgr.is_active("CAM") and src.ended == ["CAM"]

    asyncio.run(go())


def test_unwatched_recording_closes_the_stream(tmp_path, fake_gst):  # noqa: F811
    src = StubSource()
    mgr = LiveManager(src, tmp_path)

    async def go():
        await mgr.release(await mgr.acquire("CAM"))
        assert src.ended == ["CAM"] and "CAM" not in mgr.streams

    asyncio.run(go())


def test_no_launch_after_shutdown(tmp_path, fake_gst):  # noqa: F811
    mgr = LiveManager(StubSource(), tmp_path)

    async def go():
        await mgr.shutdown()
        assert await mgr.acquire("CAM") is None

    asyncio.run(go())


def test_monitor_records_single_client_cameras_through_live(tmp_path, fake_gst, monkeypatch):  # noqa: F811
    mon = Monitor(Config(data_dir=tmp_path, source={"type": "simulated", "interval": 0}),
                  notifiers=[])
    src = StubSource()
    src.single_client = True
    mon.source = mon.live.source = src
    seen = []

    async def fake_live(playlist, out, seconds, alive, keepalive=None):
        seen.append((playlist.parent.name, alive()))
        return out

    async def direct(*a, **k):
        raise AssertionError("opened a second connection to the camera")

    monkeypatch.setattr(servicemod, "record_live", fake_live)
    monkeypatch.setattr(servicemod, "record_clip", direct)
    assert asyncio.run(mon._record(CameraEvent("CAM", EventKind.MOTION)))
    assert seen == [("CAM", True)]
    assert src.ended == ["CAM"]


HLS = ["ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi", "-i",
       "testsrc=s=640x360:r=24", "-c:v", "libx264", "-preset", "ultrafast", "-g", "24",
       "-pix_fmt", "yuv420p", "-f", "hls", "-hls_time", "1", "-hls_list_size", "8",
       "-hls_flags", "delete_segments"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize("dies", [False, True])
def test_record_live_makes_a_playable_clip(tmp_path, dies):
    """Real ffmpeg: a full clip, and a shorter playable one if the stream dies."""
    async def go():
        playlist, out = tmp_path / "index.m3u8", tmp_path / "clip.mp4"
        cam = await asyncio.create_subprocess_exec(*HLS, str(playlist))
        try:
            for _ in range(100):
                if playlist.exists():
                    break
                await asyncio.sleep(0.1)
            if dies:
                asyncio.get_running_loop().call_later(3, cam.terminate)
            assert await recorder.record_live(playlist, out, 20 if dies else 4,
                                              lambda: cam.returncode is None) == out
            dur = await recorder._duration(out)
            assert (1 <= dur < 15) if dies else (3 <= dur <= 6)
        finally:
            if cam.returncode is None:
                cam.kill()
            await cam.wait()

    asyncio.run(go())

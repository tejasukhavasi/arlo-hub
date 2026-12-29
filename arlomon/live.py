"""On-demand live view.

Battery Arlo cameras do not stream continuously - that is by design and is why
the UI shows a grid of cameras you *trigger*, rather than a wall of always-on
feeds. When you tap "Live", the backend wakes the camera (UserStreamActive=1),
pulls its RTSP stream, and repackages it as HLS that any phone/browser can play
(Safari/iOS play HLS natively; other browsers use hls.js). A short idle timeout
tears the stream down again so the camera can go back to sleep and save battery.

HLS (not WebRTC) is used so there is nothing to install and it works through
Tailscale with no NAT traversal. Latency is a few seconds. For near-real-time
WebRTC, put go2rtc or MediaMTX in front and point `live.external_hls` at it;
this module then just does wake/keepalive/sleep. See the README.

Repackaging uses GStreamer because FFmpeg sends RTCP receiver reports too rarely
and Arlo cameras tear the stream down after ~6s (same reason recorder.py prefers
GStreamer).
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import time
from pathlib import Path

from .sources import CameraSource

log = logging.getLogger(__name__)

GST = shutil.which("gst-launch-1.0")
GST_INSPECT = shutil.which("gst-inspect-1.0")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
PLAYLIST = "index.m3u8"
MIN_FRAME_BYTES = 1000

PREROLL_SECONDS = 2.5      # give the camera's RTSP server time to come up after the wake
RETRY_WAIT = 1.0          # pause between connection attempts
ATTEMPT_TIMEOUT = 6.0     # how long to wait for a playlist on each attempt


def _have_element(name: str) -> bool:
    if not GST_INSPECT:
        return False
    try:
        return subprocess.run([GST_INSPECT, name], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


# hlssink2 splits segments on keyframe boundaries, so every segment starts with a
# keyframe and the player never paints black waiting for one. Fall back to the
# plain mpegtsmux+hlssink (time-based splits) only if hlssink2 isn't installed.
HLSSINK2 = _have_element("hlssink2")


def _hls_sink(out_dir: Path, seg: float, max_files: int) -> list[str]:
    common = [f"location={out_dir}/seg%05d.ts", f"playlist-location={out_dir}/{PLAYLIST}",
              f"target-duration={int(max(1, seg))}", f"max-files={max_files}",
              f"playlist-length={max_files}"]
    if HLSSINK2:
        return ["hlssink2", *common]                      # muxes internally, keyframe-aligned
    return ["mpegtsmux", "!", "hlssink", *common]


def _rtsp_pipeline(url: str, out_dir: Path, seg: float, max_files: int) -> list[str]:
    # Copy H.264 straight through into HLS - no transcode, low CPU.
    return [
        GST, "-q",
        "rtspsrc", f"location={url}", "protocols=tcp", "latency=200",
        "drop-on-latency=true", "!",
        "rtph264depay", "!", "h264parse", "!",
        *_hls_sink(out_dir, seg, max_files),
    ]


def _file_pipeline(url: str, out_dir: Path, seg: float, max_files: int) -> list[str]:
    # Fallback for non-RTSP sources (e.g. the simulator): decode + re-encode.
    return [
        GST, "-q",
        "uridecodebin", f"uri={url}", "!", "videoconvert", "!",
        "x264enc", "tune=zerolatency", "speed-preset=ultrafast", "key-int-max=30", "!",
        "h264parse", "!",
        *_hls_sink(out_dir, seg, max_files),
    ]


class LiveStream:
    def __init__(self, camera_id: str, out_dir: Path, proc: asyncio.subprocess.Process) -> None:
        self.camera_id = camera_id
        self.dir = out_dir
        self.proc = proc
        self.started = time.monotonic()
        self.last_used = self.started

    @property
    def playlist(self) -> Path:
        return self.dir / PLAYLIST

    def alive(self) -> bool:
        return self.proc.returncode is None


class LiveManager:
    """Starts/stops per-camera HLS repackaging and reaps idle streams."""

    def __init__(self, source: CameraSource, root: Path, *, segment_seconds: float = 1.0,
                 playlist_files: int = 8, idle_timeout: float = 45.0,
                 max_seconds: float = 300.0, start_timeout: float = 15.0,
                 external_hls: str | None = None) -> None:
        self.source = source
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.segment_seconds = segment_seconds
        self.playlist_files = playlist_files
        self.idle_timeout = idle_timeout
        self.max_seconds = max_seconds
        self.start_timeout = start_timeout
        # If set, "{id}" is replaced with the camera id to form an upstream HLS
        # URL served by go2rtc/MediaMTX; we only do wake/keepalive/sleep then.
        self.external_hls = external_hls
        self.streams: dict[str, LiveStream] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._reaper: asyncio.Task | None = None

    @property
    def available(self) -> bool:
        return bool(GST) or bool(self.external_hls)

    def start(self) -> None:
        if self._reaper is None:
            self._reaper = asyncio.create_task(self._reap_loop())

    async def shutdown(self) -> None:
        if self._reaper:
            self._reaper.cancel()
        for cid in list(self.streams):
            await self._stop(cid)

    def _lock(self, camera_id: str) -> asyncio.Lock:
        return self._locks.setdefault(camera_id, asyncio.Lock())

    async def ensure(self, camera_id: str) -> dict | None:
        """Start the stream if needed, mark it used, return playback info."""
        if self.external_hls:
            await self.source.stream_url(camera_id)  # just wake the camera
            st = self.streams.get(camera_id)
            if st:
                st.last_used = time.monotonic()
            else:
                self.streams[camera_id] = LiveStream(camera_id, self.root, _Dummy())
            return {"hls": self.external_hls.replace("{id}", camera_id),
                    "external": True, "expires_in": int(self.idle_timeout)}

        if not GST:
            log.error("live view needs gst-launch-1.0; not found on PATH")
            return None

        async with self._lock(camera_id):
            st = self.streams.get(camera_id)
            if st and st.alive():
                st.last_used = time.monotonic()
                return self._info(camera_id)
            if st:
                await self._stop(camera_id)
            ok = await self._launch(camera_id)
            return self._info(camera_id) if ok else None

    def _info(self, camera_id: str) -> dict:
        return {"hls": f"/live/{camera_id}/{PLAYLIST}", "external": False,
                "expires_in": int(self.idle_timeout)}

    async def snapshot_frame(self, camera_id: str) -> bytes | None:
        """Grab one JPEG for the camera tile, reusing the reliable live path.

        If a live stream is already running, pull a frame from its newest HLS
        segment (instant, no camera interaction, non-disruptive). Otherwise
        prime the camera with the same keep-stream-on retry logic as live view,
        grab a frame, then let it go back to sleep.
        """
        st = self.streams.get(camera_id)
        if st and st.alive():
            st.last_used = time.monotonic()
            data = await self._frame_from_hls(camera_id)
            if data:
                return data
        if self.external_hls or not GST:
            return None
        async with self._lock(camera_id):
            st = self.streams.get(camera_id)
            if st and st.alive():
                # A live stream is up; reuse it (can't open a 2nd RTSP client).
                return await self._frame_from_hls(camera_id)
            # Cold camera: prime it and grab one frame straight from RTSP - far
            # more reliable than spinning up the whole HLS pipeline for a frame.
            url = await self.source.stream_url(camera_id)
            if not url or not url.startswith("rtsp"):
                return None
            try:
                return await self._grab_rtsp_frame(url)
            finally:
                await self.source.end_stream(camera_id)

    async def _run_frame(self, args: list[str], cwd: Path | None = None) -> bytes | None:
        """Run an ffmpeg command that writes one JPEG to stdout; log on failure."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd) if cwd else None)
            data, err = await asyncio.wait_for(proc.communicate(), 12)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            log.warning("snapshot: ffmpeg timed out")
            return None
        except Exception as e:
            log.warning("snapshot: ffmpeg could not launch: %s", e)
            return None
        if proc.returncode == 0 and data and len(data) > MIN_FRAME_BYTES:
            return data
        log.warning("snapshot: ffmpeg rc=%s bytes=%d err=%s", proc.returncode,
                    len(data or b""), (err or b"")[-200:].decode(errors="replace").strip())
        return None

    async def _frame_from_hls(self, camera_id: str, wait_s: float = 5.0) -> bytes | None:
        """Decode one JPEG from the live HLS, via the playlist so a keyframe is
        always included (a single 1s segment may contain none)."""
        out_dir = self.root / camera_id
        playlist = out_dir / PLAYLIST
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if playlist.exists() and any(out_dir.glob("*.ts")):
                break
            await asyncio.sleep(0.3)
        if not playlist.exists():
            return None
        # Read across the complete segments in the playlist (cwd=out_dir so the
        # relative segment names resolve); ffmpeg finds a keyframe and emits one frame.
        data = await self._run_frame(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error",
             "-allowed_extensions", "ALL", "-i", PLAYLIST,
             "-frames:v", "1", "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
            cwd=out_dir)
        if data:
            return data
        # Fallback: the last COMPLETE segment named in the playlist (not the
        # newest file on disk, which may still be being written).
        seg = self._last_playlist_segment(out_dir)
        if not seg:
            return None
        return await self._run_frame(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error",
             "-i", str(seg), "-frames:v", "1", "-q:v", "3",
             "-f", "image2", "-c:v", "mjpeg", "pipe:1"])

    def _last_playlist_segment(self, out_dir: Path) -> Path | None:
        try:
            lines = (out_dir / PLAYLIST).read_text().splitlines()
        except OSError:
            return None
        segs = [ln.strip() for ln in lines if ln.strip().endswith(".ts")]
        if not segs:
            return None
        p = out_dir / segs[-1]
        return p if p.exists() else None

    async def _grab_rtsp_frame(self, url: str) -> bytes | None:
        """Grab a single JPEG straight from the camera's RTSP (cold path)."""
        await asyncio.sleep(PREROLL_SECONDS)
        for _ in range(3):
            data = await self._run_frame(
                [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error",
                 "-rtsp_transport", "tcp", "-i", url,
                 "-frames:v", "1", "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1"])
            if data:
                return data
            await asyncio.sleep(RETRY_WAIT)
        return None

    async def _launch(self, camera_id: str) -> bool:
        # Battery cameras take a moment to start serving RTSP after the wake, and
        # the first connection can fail ("Could not open resource"). Re-poke and
        # retry until the camera is streaming or the overall deadline passes.
        out_dir = self.root / camera_id
        # Start the camera stream ONCE (quality + UserStreamActive) and keep it on
        # across retries. Toggling it off between attempts prevents the camera's
        # RTSP server (which takes a couple seconds to come up) from ever stabilising.
        url = await self.source.stream_url(camera_id)
        if not url:
            return False
        is_rtsp = url.startswith("rtsp")
        if not is_rtsp and "://" not in url:
            url = Path(url).resolve().as_uri()
        if is_rtsp:
            await asyncio.sleep(PREROLL_SECONDS)
        overall_deadline = time.monotonic() + max(self.start_timeout, ATTEMPT_TIMEOUT + 3)
        attempt = 0
        last_err = ""
        while time.monotonic() < overall_deadline:
            attempt += 1
            shutil.rmtree(out_dir, ignore_errors=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            args = (_rtsp_pipeline(url, out_dir, self.segment_seconds, self.playlist_files)
                    if is_rtsp else _file_pipeline(url, out_dir, self.segment_seconds, self.playlist_files))
            log.info("live: starting HLS for %s (attempt %d)", camera_id, attempt)
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            st = LiveStream(camera_id, out_dir, proc)
            self.streams[camera_id] = st

            budget = min(ATTEMPT_TIMEOUT, overall_deadline - time.monotonic())
            deadline = time.monotonic() + max(0.0, budget)
            ready = False
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    try:
                        last_err = (await asyncio.wait_for(proc.stderr.read(), 1))[-400:].decode(errors="replace").strip()
                    except Exception:
                        last_err = f"exit {proc.returncode}"
                    break
                if st.playlist.exists() and st.playlist.stat().st_size > 0 and any(out_dir.glob("*.ts")):
                    ready = True
                    break
                await asyncio.sleep(0.3)
            if ready:
                log.info("live: %s ready (attempt %d)", camera_id, attempt)
                return True
            log.warning("live: %s attempt %d failed: %s", camera_id, attempt, last_err or "no playlist yet")
            # Kill just this attempt's pipeline; DO NOT end the camera stream.
            await self._kill_proc(camera_id)
            if is_rtsp:
                await self.source.wake(camera_id)   # keep UserStreamActive on
            await asyncio.sleep(RETRY_WAIT)
        log.error("live: %s did not start within %ss: %s", camera_id, self.start_timeout, last_err)
        await self.source.end_stream(camera_id)     # gave up -> let the camera sleep
        return False

    async def _kill_proc(self, camera_id: str) -> None:
        """Stop a failed attempt's pipeline without telling the camera to stop streaming."""
        st = self.streams.pop(camera_id, None)
        if st and st.alive():
            try:
                st.proc.terminate()
                try:
                    await asyncio.wait_for(st.proc.wait(), 3)
                except asyncio.TimeoutError:
                    st.proc.kill()
                    await st.proc.wait()
            except ProcessLookupError:
                pass
        if st:
            shutil.rmtree(st.dir, ignore_errors=True)

    async def stop(self, camera_id: str) -> None:
        async with self._lock(camera_id):
            await self._stop(camera_id)

    async def _stop(self, camera_id: str) -> None:
        st = self.streams.pop(camera_id, None)
        if st and st.alive():
            try:
                st.proc.terminate()
                try:
                    await asyncio.wait_for(st.proc.wait(), 5)
                except asyncio.TimeoutError:
                    st.proc.kill()
                    await st.proc.wait()
            except ProcessLookupError:
                pass
        if st:
            shutil.rmtree(st.dir, ignore_errors=True)
        try:
            await self.source.end_stream(camera_id)
        except Exception:
            log.debug("end_stream(%s) failed", camera_id, exc_info=True)
        log.info("live: stopped %s", camera_id)

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            now = time.monotonic()
            for cid, st in list(self.streams.items()):
                idle = now - st.last_used
                age = now - st.started
                if (not st.alive()) or idle > self.idle_timeout or age > self.max_seconds:
                    reason = ("exited" if not st.alive()
                              else "idle" if idle > self.idle_timeout else "max-duration")
                    log.info("live: reaping %s (%s)", cid, reason)
                    await self.stop(cid)


class _Dummy:
    """Stands in for a subprocess when an external HLS server does the work."""
    returncode = None

    def terminate(self): ...
    def kill(self): ...

    async def wait(self):
        return 0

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
import signal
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

# Gentle streaming. Battery cameras have a single, fragile RTSP server; the real
# hub sends ONE clean request and ONE clean teardown. Hammering it with rapid
# connect bursts and abrupt kills wedges its stream daemon (ACKs commands but
# never opens 554), recoverable only by a power cycle. So: at most a couple of
# patient attempts, a clean SIGINT teardown (RTSP TEARDOWN frees the session),
# and a cooldown so we never slam it right after a stop.
PREROLL_SECONDS = 3.0      # give the camera's RTSP server time to come up after the prime
RETRY_WAIT = 2.0           # pause before the one gentle retry
ATTEMPT_TIMEOUT = 8.0      # how long to wait for a playlist on each attempt
LAUNCH_ATTEMPTS = 2        # NEVER a burst - two patient tries, then give up cleanly
COOLDOWN_SECONDS = 3.0     # minimum gap between a teardown and the next start on a camera
TEARDOWN_GRACE = 4.0       # seconds to let gst-launch do a clean RTSP TEARDOWN on SIGINT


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
        self.holds = 0               # motion recordings reading this stream
        self.unwatched = False       # nobody is viewing: close once holds drop to 0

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
        self._last_stop: dict[str, float] = {}
        self._reaper: asyncio.Task | None = None
        self._closing = False

    @property
    def can_share(self) -> bool:
        """Whether recordings can go through this manager's own pipeline."""
        return bool(GST) and not self.external_hls

    @property
    def available(self) -> bool:
        return bool(GST) or bool(self.external_hls)

    def start(self) -> None:
        if self._reaper is None:
            self._reaper = asyncio.create_task(self._reap_loop())

    async def shutdown(self) -> None:
        self._closing = True         # a queued recording must not relaunch a camera
        if self._reaper:
            self._reaper.cancel()
        for cid in list(self.streams):
            await self._stop(cid)

    def _lock(self, camera_id: str) -> asyncio.Lock:
        return self._locks.setdefault(camera_id, asyncio.Lock())

    def camera_lock(self, camera_id: str) -> asyncio.Lock:
        """Per-camera lock, shared so other consumers (e.g. the motion recorder)
        can serialise their RTSP access with live view and snapshots - the camera
        serves only one RTSP client at a time."""
        return self._lock(camera_id)

    def is_active(self, camera_id: str) -> bool:
        st = self.streams.get(camera_id)
        return bool(st and st.alive())

    def touch(self, camera_id: str) -> bool:
        """Mark a running stream as still watched; False if it has ended."""
        st = self.streams.get(camera_id)
        if not (st and st.alive()):
            return False
        st.last_used = time.monotonic()
        return True

    async def _cooldown(self, camera_id: str) -> None:
        """Wait out the cooldown since this camera's last teardown, so we never
        slam its RTSP daemon right after a stop."""
        last = self._last_stop.get(camera_id)
        if last is None:
            return
        wait = COOLDOWN_SECONDS - (time.monotonic() - last)
        if wait > 0:
            await asyncio.sleep(wait)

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
                st.unwatched = False
                return self._info(camera_id)
            if st:
                await self._stop(camera_id)
            ok = await self._launch(camera_id)
            return self._info(camera_id) if ok else None

    async def acquire(self, camera_id: str) -> LiveStream | None:
        """Start or join the camera's one stream for a recording. The stream stays
        up until release(), even if the viewer leaves."""
        async with self._lock(camera_id):
            st = self.streams.get(camera_id)
            if not (st and st.alive()):
                if st:
                    await self._stop(camera_id)
                if not await self._launch(camera_id):
                    return None
                st = self.streams[camera_id]
                st.unwatched = True
            st.holds += 1
            return st

    async def release(self, st: LiveStream) -> None:
        async with self._lock(st.camera_id):
            st.holds -= 1
            if (self.streams.get(st.camera_id) is st and st.holds <= 0
                    and (st.unwatched or not st.alive())):
                await self._stop(st.camera_id)

    def _info(self, camera_id: str) -> dict:
        return {"hls": f"/live/{camera_id}/{PLAYLIST}", "external": False,
                "expires_in": int(self.idle_timeout)}

    async def snapshot_frame(self, camera_id: str) -> bytes | None:
        """Grab one JPEG for the camera tile, reusing the reliable live path.

        If a live stream is already running, pull a frame from its HLS (instant,
        no camera interaction). Otherwise bring the stream up with the gentle
        live pipeline, grab a frame from the playlist, then stop it cleanly.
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
            already = bool(st and st.alive())
            if not already:
                # Cold camera: bring the stream up with the full live pipeline
                # (its ~15s keep-primed retry reliably opens RTSP, unlike a quick
                # direct grab), then pull a frame from the playlist, then stop.
                if st:
                    await self._stop(camera_id)
                if not await self._launch(camera_id):
                    return None
            try:
                return await self._frame_from_hls(camera_id)
            finally:
                if not already:
                    await self._stop(camera_id)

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

    async def _launch(self, camera_id: str) -> bool:
        # Gentle: never a burst. One clean prime, then at most LAUNCH_ATTEMPTS
        # patient tries with a clean teardown between them. Hammering a camera's
        # single RTSP server wedges it (see module header), so if two patient
        # attempts don't open it, give up cleanly and let it be.
        await self._cooldown(camera_id)
        out_dir = self.root / camera_id
        url = await self.source.stream_url(camera_id)      # one prime (quality + UserStreamActive)
        if not url:
            return False
        is_rtsp = url.startswith("rtsp")
        if not is_rtsp and "://" not in url:
            url = Path(url).resolve().as_uri()
        last_err = ""
        for attempt in range(1, LAUNCH_ATTEMPTS + 1):
            if self._closing:
                break
            if is_rtsp:
                await asyncio.sleep(PREROLL_SECONDS)       # give RTSP time to come up
            shutil.rmtree(out_dir, ignore_errors=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            args = (_rtsp_pipeline(url, out_dir, self.segment_seconds, self.playlist_files)
                    if is_rtsp else _file_pipeline(url, out_dir, self.segment_seconds, self.playlist_files))
            log.info("live: starting HLS for %s (attempt %d/%d)", camera_id, attempt, LAUNCH_ATTEMPTS)
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            st = LiveStream(camera_id, out_dir, proc)
            self.streams[camera_id] = st

            deadline = time.monotonic() + ATTEMPT_TIMEOUT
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
            log.warning("live: %s attempt %d/%d failed: %s", camera_id, attempt,
                        LAUNCH_ATTEMPTS, last_err or "no playlist yet")
            await self._kill_proc(camera_id)               # clean teardown of this attempt
            if attempt < LAUNCH_ATTEMPTS and is_rtsp:
                await self.source.wake(camera_id)          # one gentle re-assert, not a burst
                await asyncio.sleep(RETRY_WAIT)
        log.error("live: %s did not start (RTSP never opened): %s", camera_id, last_err)
        await self.source.end_stream(camera_id)            # give up cleanly
        return False

    async def _kill_proc(self, camera_id: str) -> None:
        """Clean up a failed attempt's pipeline without telling the camera to stop
        streaming. Still a graceful SIGINT so any half-open RTSP is torn down."""
        st = self.streams.pop(camera_id, None)
        if st and st.alive():
            await self._graceful_kill(st.proc)
        if st:
            shutil.rmtree(st.dir, ignore_errors=True)
        self._last_stop[camera_id] = time.monotonic()

    async def stop(self, camera_id: str) -> None:
        async with self._lock(camera_id):
            st = self.streams.get(camera_id)
            if st and st.alive() and st.holds > 0:
                st.unwatched = True      # still recording; release() will stop it
                return
            await self._stop(camera_id)

    async def _graceful_kill(self, proc) -> None:
        """Stop gst-launch cleanly. SIGINT makes it send EOS + an RTSP TEARDOWN so
        the camera frees the session (abrupt SIGKILL leaves it dangling and wedges
        the camera); escalate only if it ignores us."""
        if proc.returncode is not None:
            return
        for sig, grace in ((signal.SIGINT, TEARDOWN_GRACE), (signal.SIGTERM, 2.0)):
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                return
            except AttributeError:
                # No signal support (e.g. a test double): fall back to terminate.
                try:
                    proc.terminate()
                except (ProcessLookupError, AttributeError):
                    return
            try:
                await asyncio.wait_for(proc.wait(), grace)
                return
            except asyncio.TimeoutError:
                continue
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass

    async def _stop(self, camera_id: str) -> None:
        st = self.streams.pop(camera_id, None)
        if st and st.alive():
            await self._graceful_kill(st.proc)
        if st:
            shutil.rmtree(st.dir, ignore_errors=True)
        self._last_stop[camera_id] = time.monotonic()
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
                if st.holds > 0:         # a recording is reading it; release() cleans up
                    continue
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

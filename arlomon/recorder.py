"""Clip recording and thumbnail extraction.

Arlo cameras expose RTSP once the (emulated) base station asks them to stream.
The arlo-cam-api projects found that FFmpeg sends RTCP receiver reports too
rarely, so these cameras tear the stream down after ~6 seconds. GStreamer does
not have that problem, so RTSP capture prefers GStreamer when it is installed
(gst-launch-1.0) and falls back to FFmpeg otherwise. File sources (e.g. the
simulator's generated clips) and thumbnail extraction always use FFmpeg, since
those read a local file and the RTCP issue does not apply.

To install GStreamer on Raspberry Pi OS:
    sudo apt install -y gstreamer1.0-tools gstreamer1.0-plugins-good \\
                        gstreamer1.0-plugins-bad
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import signal
from pathlib import Path

log = logging.getLogger(__name__)

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
GST = shutil.which("gst-launch-1.0")

PREROLL_SECONDS = 1.0          # let the camera's RTSP come up before connecting
RETRY_WAIT_SECONDS = 1.5       # wait before a second attempt if the first was short
KEEPALIVE_SECONDS = 5.0        # re-poke the camera so it keeps streaming mid-clip
MIN_BYTES = 2048


async def _keepalive_loop(cb, interval: float = KEEPALIVE_SECONDS) -> None:
    """Call `cb` every `interval`s to keep a battery camera streaming."""
    try:
        while True:
            await asyncio.sleep(interval)
            try:
                await cb()
            except Exception:
                log.debug("keepalive poke failed", exc_info=True)
    except asyncio.CancelledError:
        pass


async def _duration(path: Path) -> float:
    """Length of a recorded clip in seconds (0 if unknown)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            FFPROBE, "-v", "error", "-show_entries", "format=duration",
            "-of", "csv=p=0", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 10)
        return float(out.decode().strip() or 0)
    except Exception:
        return 0.0


async def _run(args: list[str], timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "timeout"
    return proc.returncode or 0, err.decode(errors="replace")[-2000:]


async def _record_gst(source: str, out: Path, seconds: int) -> tuple[int, str]:
    """Record an RTSP stream for `seconds`, then SIGINT so GStreamer emits EOS
    and finalizes a playable MP4 (the -e flag turns SIGINT into a clean EOS)."""
    args = [GST, "-e", "rtspsrc", f"location={source}", "protocols=tcp",
            "latency=200", "!", "rtph264depay", "!", "h264parse", "!",
            "mp4mux", "!", "filesink", f"location={out}"]
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        await asyncio.sleep(seconds)
    finally:
        try:
            proc.send_signal(signal.SIGINT)   # -> EOS -> moov atom written
        except ProcessLookupError:
            pass
    try:
        _, err = await asyncio.wait_for(proc.communicate(), 20)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "gst finalize timeout"
    return proc.returncode or 0, err.decode(errors="replace")[-2000:]


async def _record_ffmpeg(source: str, out: Path, seconds: int) -> tuple[int, str]:
    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    if source.startswith("rtsp"):
        args += ["-rtsp_transport", "tcp", "-timeout", "10000000"]
    args += ["-i", source, "-t", str(seconds), "-c", "copy", "-movflags", "+faststart", str(out)]
    return await _run(args, seconds + 30)


async def grab_frame(rtsp_url: str, wait: float = PREROLL_SECONDS, attempts: int = 2) -> bytes | None:
    """Pull a single JPEG frame from an RTSP stream (for on-demand snapshots).

    FFmpeg's RTCP issue doesn't matter here - it connects, grabs one frame and
    exits immediately. Pre-roll + retry handle the camera being slow to wake.
    """
    await asyncio.sleep(wait)
    for attempt in range(1, attempts + 1):
        try:
            proc = await asyncio.create_subprocess_exec(
                FFMPEG, "-nostdin", "-rtsp_transport", "tcp", "-i", rtsp_url,
                "-frames:v", "1", "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            data, err = await asyncio.wait_for(proc.communicate(), 12)
            if proc.returncode == 0 and data and len(data) > MIN_BYTES:
                return data
            log.warning("grab_frame from %s failed (attempt %d/%d): %s", rtsp_url, attempt,
                        attempts, err[-200:].decode(errors="replace").strip())
        except (asyncio.TimeoutError, Exception) as e:
            log.warning("grab_frame from %s errored (attempt %d/%d): %s", rtsp_url, attempt, attempts, e)
        if attempt < attempts:
            await asyncio.sleep(1.0)
    return None


async def _record_once(source: str, out: Path, seconds: int) -> tuple[bool, str]:
    """One capture attempt: GStreamer for RTSP, FFmpeg otherwise / as fallback."""
    if source.startswith("rtsp") and GST:
        code, err = await _record_gst(source, out, seconds)
        if code == 0 and out.exists() and out.stat().st_size > MIN_BYTES:
            return True, ""
        log.warning("GStreamer capture from %s failed (%s): %s; trying ffmpeg",
                    source, code, err.strip())
    code, err = await _record_ffmpeg(source, out, seconds)
    ok = code == 0 and out.exists() and out.stat().st_size > MIN_BYTES
    return ok, err


async def record_clip(source: str, out: Path, seconds: int, keepalive=None) -> Path | None:
    # Local files (the simulator): single shot, nothing to wait for.
    if not source.startswith("rtsp"):
        ok, err = await _record_once(source, out, seconds)
        if not ok:
            log.error("recording from %s failed: %s", source, err.strip())
            return None
        return out

    # RTSP (real cameras): the camera needs a moment to start serving after the
    # wake, and the first connection can grab only a short burst. Keep re-poking
    # it during the capture, and retry once if the clip is far shorter than asked.
    await asyncio.sleep(PREROLL_SECONDS)
    want = max(3.0, seconds * 0.6)
    best: Path | None = None
    for attempt in (1, 2):
        ka = asyncio.create_task(_keepalive_loop(keepalive)) if keepalive else None
        try:
            ok, err = await _record_once(source, out, seconds)
        finally:
            if ka:
                ka.cancel()
                await asyncio.gather(ka, return_exceptions=True)
        dur = await _duration(out) if ok else 0.0
        if ok:
            best = out
            if dur >= want:
                log.info("recorded %.1fs clip from %s (target %ss)", dur, source, seconds)
                return out
            log.warning("clip from %s only %.1fs of %ss (attempt %d/2)",
                        source, dur, seconds, attempt)
        else:
            log.error("recording from %s failed (attempt %d/2): %s", source, attempt, err.strip())
        if attempt == 1:
            await asyncio.sleep(RETRY_WAIT_SECONDS)   # let the camera fully wake
    return best


async def record_live(playlist: Path, out: Path, seconds: int, alive, keepalive=None) -> Path | None:
    """Save a clip from an already-running live stream's HLS, leaving the camera's
    single RTSP connection alone. `alive()` turning False ends the clip early."""
    # Start a few segments back: the footage just before we joined is useful.
    args = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-allowed_extensions", "ALL", "-live_start_index", "-3", "-i", str(playlist),
            "-t", str(seconds), "-map", "0:v:0", "-c", "copy", "-movflags", "+faststart", str(out)]
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    ka = asyncio.create_task(_keepalive_loop(keepalive)) if keepalive else None
    done = asyncio.create_task(proc.communicate())
    try:
        deadline = asyncio.get_running_loop().time() + seconds + 15
        while not done.done():
            await asyncio.wait({done}, timeout=0.5)
            if not done.done() and (not alive() or asyncio.get_running_loop().time() > deadline):
                proc.send_signal(signal.SIGINT)     # ffmpeg finalizes what it has
                await asyncio.wait({done}, timeout=10)
                break
    finally:
        if ka:
            ka.cancel()
            await asyncio.gather(ka, return_exceptions=True)
        if not done.done():
            proc.kill()
        _, err = await done
    dur = await _duration(out) if out.exists() and out.stat().st_size > MIN_BYTES else 0.0
    if dur <= 0:
        log.error("recording from live stream %s failed (%s): %s", playlist.parent.name,
                  proc.returncode, err.decode(errors="replace")[-300:].strip())
        out.unlink(missing_ok=True)      # an unplayable file must not look like a clip
        return None
    log.info("recorded %.1fs clip for %s (target %ss)", dur, playlist.parent.name, seconds)
    return out


async def extract_thumbnail(clip: Path, out: Path, at: float = 1.0) -> Path | None:
    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", str(at), "-i", str(clip),
            "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", str(out)]
    code, err = await _run(args, 30)
    if code != 0 or not out.exists():
        # very short clips: retry from the first frame
        args[args.index("-ss") + 1] = "0"
        code, err = await _run(args, 30)
    return out if out.exists() else None

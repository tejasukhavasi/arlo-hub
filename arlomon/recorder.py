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
GST = shutil.which("gst-launch-1.0")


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


async def record_clip(source: str, out: Path, seconds: int) -> Path | None:
    is_rtsp = source.startswith("rtsp")
    if is_rtsp and GST:
        code, err = await _record_gst(source, out, seconds)
        if code == 0 and out.exists() and out.stat().st_size > 0:
            return out
        log.warning("GStreamer capture from %s failed (%s): %s; trying ffmpeg",
                    source, code, err.strip())
    code, err = await _record_ffmpeg(source, out, seconds)
    if code != 0 or not out.exists() or out.stat().st_size == 0:
        log.error("recording from %s failed (%s): %s", source, code, err.strip())
        return None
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

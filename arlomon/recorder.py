"""Clip recording and thumbnail extraction with ffmpeg.

The Arlo cameras expose RTSP once the (emulated) base station asks them to
stream. ffmpeg copies the stream without re-encoding, so recording is cheap.
arlo-open-base-station reports FFmpeg RTCP timing problems with these cameras
for *live* viewing; if recording shows the same, swap in the GStreamer
command noted below.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

# GStreamer alternative (untested with Arlo yet):
# gst-launch-1.0 -e rtspsrc location=URL protocols=tcp ! rtph264depay ! h264parse \
#     ! mp4mux ! filesink location=OUT.mp4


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


async def record_clip(source: str, out: Path, seconds: int) -> Path | None:
    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    if source.startswith("rtsp"):
        args += ["-rtsp_transport", "tcp", "-timeout", "10000000"]
    args += ["-i", source, "-t", str(seconds), "-c", "copy", "-movflags", "+faststart", str(out)]
    code, err = await _run(args, seconds + 30)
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

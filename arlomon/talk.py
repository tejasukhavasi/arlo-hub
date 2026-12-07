"""Two-way audio ("Call").

Arlo Pro 3 cameras have a speaker and accept a backchannel audio stream. The
arlo-cam-api fork exposes this: enable the speaker (audiospeaker) and the mic
(audiomic), then send RTP audio to the camera at udp :5000 as
G.711 u-law (PCMU), 8 kHz, mono (format documented in the fork's README).

Flow:
    browser mic --(raw PCM over WebSocket)--> this server --(ffmpeg)--> RTP --> camera

The browser captures mic audio with an AudioWorklet and streams little-endian
16-bit PCM frames over a WebSocket. We hand those to ffmpeg, which resamples to
8 kHz mono u-law and emits RTP to the camera.

EXPERIMENTAL. The fork's README warns that sending audio while the camera is
*also* video-streaming tends to kill the audio, so a "Call" here is audio-first
and does not start live video by default (configurable). Enable with
`audio.talk_enabled: true`. Needs ffmpeg. Test against a real camera before
relying on it; see README "Two-way audio".
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil

from starlette.websockets import WebSocket, WebSocketDisconnect

from .sources import CameraSource

log = logging.getLogger(__name__)

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


class TalkSession:
    def __init__(self, source: CameraSource, camera_id: str, *, sample_rate: int = 48000,
                 payload_type: int = 0) -> None:
        self.source = source
        self.camera_id = camera_id
        self.sample_rate = sample_rate
        self.payload_type = payload_type
        self.proc: asyncio.subprocess.Process | None = None

    async def open(self) -> bool:
        target = self.source.audio_target(self.camera_id)
        if not target:
            log.error("talk: no audio target (IP) for %s", self.camera_id)
            return False
        await self.source.set_talk(self.camera_id, True)
        args = [
            FFMPEG, "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(self.sample_rate), "-ac", "1", "-i", "pipe:0",
            "-ar", "8000", "-ac", "1", "-c:a", "pcm_mulaw",
            "-payload_type", str(self.payload_type),
            "-f", "rtp", target,
        ]
        log.info("talk: opening backchannel to %s (%s)", self.camera_id, target)
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        return True

    async def feed(self, pcm: bytes) -> None:
        if self.proc and self.proc.stdin and not self.proc.stdin.is_closing():
            try:
                self.proc.stdin.write(pcm)
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass

    async def close(self) -> None:
        if self.proc:
            try:
                if self.proc.stdin and not self.proc.stdin.is_closing():
                    self.proc.stdin.close()
                self.proc.terminate()
                try:
                    await asyncio.wait_for(self.proc.wait(), 3)
                except asyncio.TimeoutError:
                    self.proc.kill()
                    await self.proc.wait()
            except ProcessLookupError:
                pass
            self.proc = None
        try:
            await self.source.set_talk(self.camera_id, False)
        except Exception:
            log.debug("talk: set_talk(off) failed for %s", self.camera_id, exc_info=True)
        log.info("talk: closed %s", self.camera_id)


def talk_endpoint(source: CameraSource, enabled: bool):
    """Build the WebSocket endpoint for /api/cameras/{id}/talk."""

    async def endpoint(ws: WebSocket) -> None:
        camera_id = ws.path_params["id"]
        await ws.accept()
        if not enabled:
            await ws.send_json({"type": "error", "error": "two-way audio is disabled"})
            await ws.close()
            return
        if shutil.which("ffmpeg") is None:
            await ws.send_json({"type": "error", "error": "ffmpeg not installed"})
            await ws.close()
            return

        session: TalkSession | None = None
        try:
            # First message configures the stream (sample rate from the browser).
            hello = await ws.receive_json()
            rate = int(hello.get("sample_rate", 48000))
            session = TalkSession(source, camera_id, sample_rate=rate)
            if not await session.open():
                await ws.send_json({"type": "error", "error": "could not reach camera"})
                await ws.close()
                return
            await ws.send_json({"type": "ready"})
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await session.feed(msg["bytes"])
                elif msg.get("text"):
                    data = json.loads(msg["text"])
                    if data.get("type") == "stop":
                        break
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("talk session for %s failed", camera_id)
        finally:
            if session:
                await session.close()
            try:
                await ws.close()
            except RuntimeError:
                pass

    return endpoint

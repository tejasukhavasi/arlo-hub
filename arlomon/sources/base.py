"""The camera interface. Everything camera-specific lives behind this class,
so the rest of the backend doesn't care whether events come from the
emulated base station, Arlo's cloud, or the simulator."""
from __future__ import annotations

import abc
from typing import Any, Awaitable, Callable

from starlette.routing import BaseRoute

from ..models import Camera, CameraEvent

EmitEvent = Callable[[CameraEvent], Awaitable[None]]
UpdateCamera = Callable[[Camera], Awaitable[None]]


class CameraSource(abc.ABC):
    # True if a camera accepts only one stream client at a time, so recording and
    # live view must share a single connection (see LiveManager.acquire).
    single_client = False

    def __init__(self, options: dict[str, Any], emit: EmitEvent, update: UpdateCamera) -> None:
        self.options = options
        self.emit = emit                 # call when something happens on a camera
        self.update_camera = update      # call when camera state (battery, ...) changes

    @abc.abstractmethod
    async def start(self) -> None: ...

    async def stop(self) -> None:
        return None

    @abc.abstractmethod
    async def stream_url(self, camera_id: str) -> str | None:
        """Something ffmpeg/gstreamer can read from (RTSP URL or file).

        May wake a battery camera and tell it to start streaming. Used both for
        event-triggered recording and for on-demand live view.
        """

    async def end_stream(self, camera_id: str) -> None:
        """Let a battery camera go back to sleep after streaming."""
        return None

    async def wake(self, camera_id: str) -> None:
        """Nudge a battery camera to keep streaming (called periodically while
        recording). Default is a no-op for sources that stream continuously."""
        return None

    # ---- optional capabilities (overridden where supported) ----------
    async def keepalive_poke(self, camera_id: str) -> bool | None:
        """Poke a battery camera to keep it awake/reachable; True if it answered,
        None if the source has no keep-alive mechanism."""
        return None

    async def reachable(self, camera_id: str) -> bool | None:
        """Whether the camera is reachable right now, or None if unknown."""
        return None

    async def camera_ip(self, camera_id: str) -> str | None:
        """The camera's current IP, if known (used for the audio backchannel)."""
        return None

    async def snapshot(self, camera_id: str) -> bytes | None:
        """A fresh still image as JPEG bytes, or None if unsupported/unavailable."""
        return None

    async def set_talk(self, camera_id: str, on: bool) -> None:
        """Enable/disable the two-way-audio path (camera speaker/mic)."""
        return None

    def audio_target(self, camera_id: str) -> str | None:
        """Where to send talk-back audio, e.g. 'rtp://<ip>:5000'."""
        return None

    def routes(self) -> list[BaseRoute]:
        """Extra HTTP routes (e.g. webhooks), mounted under /hooks/."""
        return []


def make_source(options: dict[str, Any], emit: EmitEvent, update: UpdateCamera) -> CameraSource:
    kind = options.get("type", "simulated")
    if kind == "simulated":
        from .simulated import SimulatedSource
        return SimulatedSource(options, emit, update)
    if kind == "arlo_local":
        from .arlo_local import ArloLocalSource
        return ArloLocalSource(options, emit, update)
    raise ValueError(f"unknown source type {kind!r}")

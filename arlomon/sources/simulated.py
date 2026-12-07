"""Fake cameras for developing the rest of the system before the real ones are wired up.

Every `interval` seconds a random camera fires a motion trigger. About a third
of triggers are "false" (a static scene, like a PIR firing on sunlight) so the
motion-confirmation step has something to reject. You can also trigger one by
hand:  curl -X POST localhost:8080/hooks/sim/trigger?camera=front_door
"""
from __future__ import annotations

import asyncio
import logging
import random
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..models import Camera, CameraEvent, EventKind
from .base import CameraSource

log = logging.getLogger(__name__)

DEFAULT_CAMERAS = {"front_door": "Front door", "backyard": "Backyard"}


def make_clip(path: Path, moving: bool, seconds: float = 4, fps: int = 10,
              size: tuple[int, int] = (640, 360), seed: int | None = None) -> Path:
    rng = np.random.default_rng(seed)
    w, h = size
    bg = np.zeros((h, w, 3), np.uint8)
    bg[:] = (60, 90, 60)
    cv2.rectangle(bg, (0, int(h * 0.65)), (w, h), (90, 90, 90), -1)        # driveway
    cv2.rectangle(bg, (int(w * .7), int(h * .2)), (int(w * .9), int(h * .65)), (40, 40, 120), -1)
    vw = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    n = int(seconds * fps)
    for i in range(n):
        f = bg.copy()
        if moving:  # a person-sized blob walking left to right
            x = int(w * 0.05 + (w * 0.8) * i / n)
            cv2.rectangle(f, (x, int(h * .35)), (x + 40, int(h * .85)), (200, 180, 160), -1)
            cv2.circle(f, (x + 20, int(h * .3)), 16, (200, 180, 160), -1)
        noise = rng.integers(0, 4, f.shape, dtype=np.uint8)
        vw.write(cv2.add(f, noise))
    vw.release()
    return path


class SimulatedSource(CameraSource):
    def __init__(self, options, emit, update) -> None:
        super().__init__(options, emit, update)
        self.interval = float(options.get("interval", 45))
        self.cams = {cid: Camera(cid, name, model="SIM", battery=random.randint(40, 100),
                                 signal=random.randint(2, 4), last_seen=time.time())
                     for cid, name in (options.get("cameras") or DEFAULT_CAMERAS).items()}
        self._tmp = Path(tempfile.mkdtemp(prefix="arlomon-sim-"))
        self._pending: dict[str, bool] = {}
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        for cam in self.cams.values():
            await self.update_camera(cam)
        if self.interval > 0:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval * random.uniform(0.6, 1.4))
            await self.trigger(random.choice(list(self.cams)), moving=random.random() > 0.33)

    async def trigger(self, camera_id: str, moving: bool = True) -> CameraEvent:
        cam = self.cams[camera_id]
        cam.last_seen = time.time()
        if random.random() < 0.3 and cam.battery:
            cam.battery = max(0, cam.battery - 1)
        await self.update_camera(cam)
        self._pending[camera_id] = moving
        ev = CameraEvent(camera_id, EventKind.MOTION, data={"simulated": True, "moving": moving})
        await self.emit(ev)
        return ev

    async def stream_url(self, camera_id: str) -> str | None:
        moving = self._pending.pop(camera_id, True)
        path = self._tmp / f"{camera_id}-{time.time_ns()}.mp4"
        await asyncio.to_thread(make_clip, path, moving)
        return str(path)

    async def end_stream(self, camera_id: str) -> None:
        for p in self._tmp.glob(f"{camera_id}-*.mp4"):
            p.unlink(missing_ok=True)

    async def camera_ip(self, camera_id: str) -> str | None:
        return "127.0.0.1" if camera_id in self.cams else None

    async def snapshot(self, camera_id: str) -> bytes | None:
        if camera_id not in self.cams:
            return None

        def render() -> bytes | None:
            w, h = 640, 360
            img = np.zeros((h, w, 3), np.uint8)
            img[:] = (60, 90, 60)
            cv2.rectangle(img, (0, int(h * 0.65)), (w, h), (90, 90, 90), -1)
            cv2.putText(img, time.strftime("%H:%M:%S"), (16, 32),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (230, 230, 230), 2)
            ok, buf = cv2.imencode(".jpg", img)
            return buf.tobytes() if ok else None

        return await asyncio.to_thread(render)

    def routes(self):
        async def trigger(request: Request):
            cid = request.query_params.get("camera") or random.choice(list(self.cams))
            if cid not in self.cams:
                return JSONResponse({"error": f"unknown camera {cid}"}, 404)
            moving = request.query_params.get("moving", "1") != "0"
            ev = await self.trigger(cid, moving)
            return JSONResponse({"event_id": ev.id, "camera": cid, "moving": moving})
        return [Route("/sim/trigger", trigger, methods=["POST"])]

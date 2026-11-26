"""Adapter for an emulated Arlo base station (arlo-cam-api and its forks).

STATUS: DRAFT - written before the cameras were on the network. The overall
flow follows what the arlo-cam-api projects describe (cameras register with
the emulated base station, it calls webhooks on motion/status/button, and
video is pulled from the camera over RTSP), but the exact REST paths,
webhook payload fields and RTSP URL must be checked against the
api.postman_collection.json, server.py and config.yaml of the arlo-cam-api
version we end up running. Every guess is kept in one of the dicts/templates
below so it can be corrected in config without code changes.

Point arlo-cam-api's webhook settings at this server, e.g.
    MotionRecordingWebHookUrl: http://<server>:8080/hooks/arlo/motion
    StatusUpdateWebHookUrl:    http://<server>:8080/hooks/arlo/status
    RegistrationWebHookUrl:    http://<server>:8080/hooks/arlo/registered
    ButtonPressWebHookUrl:     http://<server>:8080/hooks/arlo/button
    AudioRecordingWebHookUrl:  http://<server>:8080/hooks/arlo/audio
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.request
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..models import Camera, CameraEvent, EventKind
from .base import CameraSource

log = logging.getLogger(__name__)

# UNVERIFIED defaults; override under source.endpoints in config.yaml
DEFAULT_ENDPOINTS = {
    "list": "GET /camera",
    "start_stream": "POST /camera/{serial}/userstreamactive",
    "stop_stream": None,
    "status": "POST /camera/{serial}/statusrequest",
}
DEFAULT_RTSP = "rtsp://{ip}/live"

SERIAL_KEYS = ("serial_number", "SerialNumber", "serial", "id")


def _first(d: dict[str, Any], keys, default=None):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


class ArloLocalSource(CameraSource):
    def __init__(self, options, emit, update) -> None:
        super().__init__(options, emit, update)
        self.api = options.get("api_url", "http://127.0.0.1:5000").rstrip("/")
        self.endpoints = {**DEFAULT_ENDPOINTS, **(options.get("endpoints") or {})}
        self.rtsp_template = options.get("rtsp_url", DEFAULT_RTSP)
        self.poll_seconds = float(options.get("poll_seconds", 300))
        self.cams: dict[str, Camera] = {}
        self._task: asyncio.Task | None = None

    # ---- REST calls to the emulated base station ---------------------
    def _call_sync(self, name: str, **fmt) -> Any:
        spec = self.endpoints.get(name)
        if not spec:
            return None
        method, path = spec.split(" ", 1)
        req = urllib.request.Request(self.api + path.format(**fmt), method=method)
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read()
        return json.loads(body) if body else None

    async def _call(self, name: str, **fmt) -> Any:
        try:
            return await asyncio.to_thread(self._call_sync, name, **fmt)
        except Exception as e:  # network / format problems shouldn't kill the server
            log.warning("arlo-cam-api %s failed: %s", name, e)
            return None

    def _camera_from(self, d: dict[str, Any]) -> Camera | None:
        serial = _first(d, SERIAL_KEYS)
        if not serial:
            log.warning("payload without serial: %s", d)
            return None
        cam = self.cams.get(serial) or Camera(serial, _first(d, ("friendly_name", "name"), serial))
        cam.model = _first(d, ("model_number", "ModelNumber", "model"), cam.model) or ""
        bat = _first(d, ("BatPercent", "battery_percent", "battery"))
        cam.battery = int(bat) if bat is not None else cam.battery
        sig = _first(d, ("SignalStrengthIndicator", "signal_strength", "signal"))
        cam.signal = int(sig) if sig is not None else cam.signal
        ip = _first(d, ("ip", "IPAddr", "ip_address"))
        if ip:
            cam.extra["ip"] = ip
        cam.online, cam.last_seen = True, time.time()
        self.cams[serial] = cam
        return cam

    async def refresh(self) -> None:
        data = await self._call("list")
        items = data if isinstance(data, list) else (data or {}).get("cameras", [])
        for d in items or []:
            cam = self._camera_from(d)
            if cam:
                await self.update_camera(cam)

    async def start(self) -> None:
        await self.refresh()
        self._task = asyncio.create_task(self._poll())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(self.poll_seconds)
            await self.refresh()

    async def stream_url(self, camera_id: str) -> str | None:
        cam = self.cams.get(camera_id)
        ip = cam.extra.get("ip") if cam else None
        if not ip:
            await self.refresh()
            cam = self.cams.get(camera_id)
            ip = cam.extra.get("ip") if cam else None
        if not ip:
            log.error("no IP known for camera %s", camera_id)
            return None
        await self._call("start_stream", serial=camera_id)
        return self.rtsp_template.format(ip=ip, serial=camera_id)

    async def end_stream(self, camera_id: str) -> None:
        await self._call("stop_stream", serial=camera_id)

    # ---- webhooks from the emulated base station ---------------------
    def routes(self):
        async def handle(request: Request, kind: str):
            try:
                payload = await request.json()
            except Exception:
                payload = dict(request.query_params)
            log.debug("webhook %s: %s", kind, payload)
            cam = self._camera_from(payload if isinstance(payload, dict) else {})
            if not cam:
                return JSONResponse({"ok": False}, 400)
            await self.update_camera(cam)
            ev_kind = {"motion": EventKind.MOTION, "button": EventKind.BUTTON,
                       "audio": EventKind.AUDIO}.get(kind)
            if ev_kind:
                await self.emit(CameraEvent(cam.id, ev_kind, data={"raw": payload}))
            return JSONResponse({"ok": True})

        def make(kind):
            async def endpoint(request: Request):
                return await handle(request, kind)
            return endpoint

        return [Route(f"/arlo/{k}", make(k), methods=["POST", "GET"])
                for k in ("motion", "status", "registered", "button", "audio")]

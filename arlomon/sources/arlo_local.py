"""Adapter for an emulated Arlo base station (arlo-cam-api and its forks).

Verified against the brianschrameck/arlo-cam-api fork (the one we run on the
Pi). The REST API is served by Flask on port 5000 and is rooted at ``/device``
(NOT ``/camera`` - that path 404s). The cameras register with the emulated
base station over TCP 4000; the base station then calls the webhooks below on
motion/status/button, and video is pulled from the camera over RTSP.

Real endpoints used here (see api/api.py in the fork):
    GET  /device                      -> [{ip, hostname, serial_number, friendly_name}]
    GET  /device/<serial>             -> status dict (BatPercent, SignalStrengthIndicator, ...)
    POST /device/<serial>/statusrequest   (no body) -> ask the camera to refresh status
    POST /device/<serial>/registerset {SetValues...} -> set registers (we use UserStreamActive)
    POST /device/<serial>/snapshot    {"url": ...}   -> camera uploads a JPEG to that URL
    POST /device/<serial>/audiomic    {"enabled": bool}
    POST /device/<serial>/audiospeaker {"enabled": bool}
    GET  /snapshot/<id>               -> the uploaded JPEG (served once, then deleted)

Streaming: the camera serves RTSP at rtsp://<camera-ip>/live (port 554; 4K
models use 555). For battery cameras we first poke UserStreamActive=1 so the
camera wakes and starts its RTSP server, then release it with
UserStreamActive=0 so it can go back to sleep.

Point the fork's config.yaml webhooks at this server, e.g.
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
import urllib.error
import urllib.request
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..models import Camera, CameraEvent, EventKind
from .base import CameraSource

log = logging.getLogger(__name__)

# Endpoint templates, verified against brianschrameck/arlo-cam-api. Override any
# of them under source.endpoints in config.yaml if you run a different fork.
DEFAULT_ENDPOINTS = {
    "list": "GET /device",
    "device": "GET /device/{serial}",
    "status_request": "POST /device/{serial}/statusrequest",
    "register_set": "POST /device/{serial}/registerset",
    "quality": "POST /device/{serial}/quality",
    "snapshot": "POST /device/{serial}/snapshot",
    "snapshot_get": "GET /snapshot/{serial}",
    "mic": "POST /device/{serial}/audiomic",
    "speaker": "POST /device/{serial}/audiospeaker",
}
DEFAULT_RTSP = "rtsp://{ip}/live"
# Register written to start/stop a user-initiated (on-demand) stream. The fork
# left the dedicated endpoint a no-op, so we drive it through registerset.
STREAM_START = {"UserStreamActive": 1}
STREAM_STOP = {"UserStreamActive": 0}

SERIAL_KEYS = ("serial_number", "SerialNumber", "serial", "id")
NAME_KEYS = ("friendly_name", "FriendlyName", "name", "hostname")
IP_KEYS = ("ip", "IPAddr", "ip_address", "IPAddress")
MODEL_KEYS = ("model_number", "ModelNumber", "model", "SystemModelNumber")
BATTERY_KEYS = ("BatPercent", "battery_percent", "battery")
SIGNAL_KEYS = ("SignalStrengthIndicator", "signal_strength", "signal")
CHARGER_KEYS = ("ChargerTech", "charger_tech", "charger")
CHARGING_STATE_KEYS = ("ChargingState", "charging_state")
CAMERA_CMD_PORT = 4000   # the port the camera listens on for base->camera commands


def _first(d: dict[str, Any], keys, default=None):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


class ArloLocalSource(CameraSource):
    single_client = True

    def __init__(self, options, emit, update) -> None:
        super().__init__(options, emit, update)
        self.api = options.get("api_url", "http://127.0.0.1:5000").rstrip("/")
        # What the *camera* uses to reach the base station for snapshot uploads.
        # The camera is on the AP subnet, so it must use the Pi's gateway IP,
        # not 127.0.0.1. Defaults to the AP gateway from pi/arlo-dnsmasq.conf.
        self.camera_api = options.get("camera_api_base", "http://172.14.0.1:5000").rstrip("/")
        self.endpoints = {**DEFAULT_ENDPOINTS, **(options.get("endpoints") or {})}
        self.rtsp_template = options.get("rtsp_url", DEFAULT_RTSP)
        self.stream_start = options.get("stream_start", STREAM_START)
        self.stream_stop = options.get("stream_stop", STREAM_STOP)
        # Quality/RA_PARAMS to send before UserStreamActive; this is what actually
        # starts RTSP. low | medium | high | subscription | insane.
        self.stream_quality = options.get("stream_quality", "high")
        self.rtp_audio_port = int(options.get("rtp_audio_port", 5000))
        self.poll_seconds = float(options.get("poll_seconds", 300))
        self.snapshot_wait = float(options.get("snapshot_wait_seconds", 12))
        self.cams: dict[str, Camera] = {}
        self._task: asyncio.Task | None = None

    # ---- REST calls to the emulated base station ---------------------
    def _call_sync(self, name: str, body: dict | None = None, **fmt) -> Any:
        spec = self.endpoints.get(name)
        if not spec:
            return None
        method, path = spec.split(" ", 1)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.api + path.format(**fmt), data=data, method=method,
            headers={"Content-Type": "application/json"} if data is not None else {})
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    async def _call(self, name: str, body: dict | None = None, quiet: bool = False, **fmt) -> Any:
        try:
            return await asyncio.to_thread(self._call_sync, name, body, **fmt)
        except Exception as e:  # network / format problems shouldn't kill the server
            if not quiet:
                log.warning("arlo-cam-api %s failed: %s", name, e)
            return None

    # ---- camera bookkeeping ------------------------------------------
    def _camera_from(self, d: dict[str, Any]) -> Camera | None:
        serial = _first(d, SERIAL_KEYS)
        if not serial:
            log.warning("payload without serial: %s", d)
            return None
        cam = self.cams.get(serial) or Camera(serial, _first(d, NAME_KEYS, serial))
        name = _first(d, NAME_KEYS)
        if name:
            cam.name = name
        cam.model = _first(d, MODEL_KEYS, cam.model) or ""
        bat = _first(d, BATTERY_KEYS)
        if bat is not None:
            try:
                cam.battery = int(bat)
            except (TypeError, ValueError):
                pass
        sig = _first(d, SIGNAL_KEYS)
        if sig is not None:
            try:
                cam.signal = int(sig)
            except (TypeError, ValueError):
                pass
        charger = _first(d, CHARGER_KEYS)
        state = _first(d, CHARGING_STATE_KEYS)
        if charger is not None or state is not None:
            raw = charger if charger is not None else state
            cam.extra["charger"] = raw
            # "None"/"none"/0/"Off" => on battery; anything else => powered/charging.
            cam.extra["charging"] = str(raw).strip().lower() not in ("none", "", "0", "off", "false")
        ip = _first(d, IP_KEYS)
        if ip:
            cam.extra["ip"] = ip
        caps = d.get("Capabilities")
        if isinstance(caps, list):
            cam.extra["capabilities"] = caps
        cam.online, cam.last_seen = True, time.time()
        self.cams[serial] = cam
        return cam

    async def _ip(self, camera_id: str) -> str | None:
        cam = self.cams.get(camera_id)
        ip = cam.extra.get("ip") if cam else None
        if not ip:
            await self.refresh()
            cam = self.cams.get(camera_id)
            ip = cam.extra.get("ip") if cam else None
        return ip

    async def refresh(self) -> None:
        data = await self._call("list")
        items = data if isinstance(data, list) else (data or {}).get("cameras", [])
        for d in items or []:
            cam = self._camera_from(d)
            if not cam:
                continue
            # Merge in the richer per-device status (battery, signal, ...).
            status = await self._call("device", quiet=True, serial=cam.id)
            if isinstance(status, dict) and status:
                self._camera_from({**status, "serial_number": cam.id,
                                   "ip": cam.extra.get("ip")})
                cam = self.cams[cam.id]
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
            try:
                # Ask each camera to push a fresh status, then re-read the list.
                for cid in list(self.cams):
                    await self._call("status_request", quiet=True, serial=cid)
                await self.refresh()
            except Exception:
                log.exception("arlo-cam-api poll failed")

    # ---- capabilities used by recorder / live / talk ----------------
    async def camera_ip(self, camera_id: str) -> str | None:
        return await self._ip(camera_id)

    async def stream_url(self, camera_id: str) -> str | None:
        ip = await self._ip(camera_id)
        if not ip:
            log.error("no IP known for camera %s; is it registered?", camera_id)
            return None
        # Full stream-start sequence. The quality/RA_PARAMS message is what
        # actually configures and starts the camera's RTSP server; UserStreamActive
        # alone does NOT open the stream. NB: a battery camera that has deep-slept
        # is unreachable on port 4000 until PIR motion wakes it - these calls then
        # silently no-op and RTSP never opens (see keepalive.py / reachable()).
        await self._call("quality", body={"quality": self.stream_quality},
                         quiet=True, serial=camera_id)
        await self._call("register_set", body=dict(self.stream_start), serial=camera_id)
        return self.rtsp_template.format(ip=ip, serial=camera_id)

    async def end_stream(self, camera_id: str) -> None:
        await self._call("register_set", body=dict(self.stream_stop), quiet=True,
                         serial=camera_id)

    async def wake(self, camera_id: str) -> None:
        # Re-assert UserStreamActive so the camera keeps streaming during a clip.
        await self._call("register_set", body=dict(self.stream_start), quiet=True,
                         serial=camera_id)

    async def keepalive_poke(self, camera_id: str) -> bool:
        """Poke the camera to reset its idle timer; True if it answered.

        Uses statusRequest - a cheap base->camera message that both keeps the
        camera in connected-standby and tells us whether it is still reachable.
        """
        res = await self._call("status_request", quiet=True, serial=camera_id)
        return bool(res and (res.get("result") if isinstance(res, dict) else res))

    async def reachable(self, camera_id: str) -> bool | None:
        """Fast check (no base round-trip): can we open the camera's command port?

        None if we don't even know the camera's IP yet.
        """
        ip = await self._ip(camera_id)
        if not ip:
            return None
        try:
            fut = asyncio.open_connection(ip, CAMERA_CMD_PORT)
            _, writer = await asyncio.wait_for(fut, timeout=2.5)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except (asyncio.TimeoutError, OSError):
            return False

    async def snapshot(self, camera_id: str) -> bytes | None:
        """Ask the camera for a still and return the JPEG bytes."""
        dest = f"{self.camera_api}/snapshot/{camera_id}/"
        ok = await self._call("snapshot", body={"url": dest}, serial=camera_id)
        if ok is None:
            return None
        deadline = time.monotonic() + self.snapshot_wait
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            jpg = await asyncio.to_thread(self._get_snapshot_bytes, camera_id)
            if jpg:
                return jpg
        log.info("snapshot for %s did not arrive within %ss", camera_id, self.snapshot_wait)
        return None

    def _get_snapshot_bytes(self, camera_id: str) -> bytes | None:
        spec = self.endpoints.get("snapshot_get")
        if not spec:
            return None
        _, path = spec.split(" ", 1)
        try:
            with urllib.request.urlopen(self.api + path.format(serial=camera_id), timeout=10) as r:
                if r.status != 200:
                    return None
                data = r.read()
                return data or None
        except urllib.error.HTTPError:
            return None  # 400 = not uploaded yet
        except Exception:
            return None

    async def set_talk(self, camera_id: str, on: bool) -> None:
        """Enable/disable the camera speaker (and mic) for two-way audio."""
        await self._call("speaker", body={"enabled": bool(on)}, quiet=not on, serial=camera_id)
        await self._call("mic", body={"enabled": bool(on)}, quiet=not on, serial=camera_id)

    def audio_target(self, camera_id: str) -> str | None:
        cam = self.cams.get(camera_id)
        ip = cam.extra.get("ip") if cam else None
        return f"rtp://{ip}:{self.rtp_audio_port}" if ip else None

    # ---- webhooks from the emulated base station ---------------------
    @staticmethod
    def _parse_webhook(raw: bytes, request: Request) -> dict:
        """Accept whatever the base station sends: JSON body, urlencoded form,
        or query string. Different arlo-cam-api forks use different encodings."""
        from urllib.parse import parse_qsl
        payload: dict = {}
        if raw:
            txt = raw.decode("utf-8", "replace").strip()
            try:
                data = json.loads(txt)
                if isinstance(data, dict):
                    payload = data
            except Exception:
                payload = dict(parse_qsl(txt))
        if not _first(payload, SERIAL_KEYS):
            qp = dict(request.query_params)
            if _first(qp, SERIAL_KEYS):
                payload = qp
        return payload

    def routes(self):
        async def handle(request: Request, kind: str):
            raw = await request.body()
            payload = self._parse_webhook(raw, request)
            log.debug("webhook %s: %s", kind, payload)
            cam = self._camera_from(payload)
            if not cam:
                log.warning("webhook %s: no serial. content-type=%r raw=%r", kind,
                            request.headers.get("content-type"), raw[:400])
                return JSONResponse({"ok": False, "error": "no serial in payload"}, 400)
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

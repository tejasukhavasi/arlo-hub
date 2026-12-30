"""Optional HomeKit (Apple Home) bridge for arlomon.

Exposes each camera to Apple Home *locally* - no Arlo hub, no cloud, no
subscription - using HAP-python (the `pyhap` package, Apple's published HAP
protocol). It publishes, per camera:

  * a **motion sensor** driven by arlomon's own motion detection, and
  * a **camera accessory** (last still + live view) fed from arlomon's own live
    pipeline, so HomeKit never opens a second connection to the camera, and

optionally a single **security-system** accessory mapped to Home/Away/Disarmed.

Design notes:
  * `pyhap` is an optional dependency. If it isn't installed (or HomeKit is
    disabled in config) this module is inert and the core monitor is unaffected.
  * The HAP driver runs its own event loop in a background thread; calls back
    into arlomon's async world go through `run_coroutine_threadsafe` onto the
    main loop captured at start().
  * Every accessory is built under try/except so one camera's streaming trouble
    can't stop the motion sensors or arm/disarm from working.

Live streaming (the HAP IP-Camera profile) is the part most likely to need
tuning on real hardware; snapshots and motion/arm-disarm are robust.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

try:
    from pyhap.accessory import Accessory, Bridge
    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.camera import (
        VIDEO_CODEC_PARAM_LEVEL_TYPES,
        VIDEO_CODEC_PARAM_PROFILE_ID_TYPES,
        Camera as HapCamera,
    )
    from pyhap.const import CATEGORY_SENSOR, CATEGORY_ALARM_SYSTEM
    HAP_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    HAP_AVAILABLE = False
    Accessory = Bridge = AccessoryDriver = HapCamera = object  # type: ignore
    CATEGORY_SENSOR = CATEGORY_ALARM_SYSTEM = 0  # type: ignore

# HomeKit SecuritySystem states: 0 stay(Home), 1 away, 2 night, 3 disarmed, 4 triggered
HK_HOME, HK_AWAY, HK_NIGHT, HK_DISARM, HK_TRIGGERED = 0, 1, 2, 3, 4
MODE_TO_HK = {"home": HK_HOME, "away": HK_AWAY, "disarmed": HK_DISARM}
HK_TO_MODE = {HK_HOME: "home", HK_AWAY: "away", HK_NIGHT: "home", HK_DISARM: "disarmed"}


def _resolutions(max_width: int, max_fps: int) -> list[list[int]]:
    """Advertise a few 16:9 resolutions up to the cap (HomeKit picks one)."""
    cand = [[1920, 1080], [1280, 720], [1024, 576], [640, 360], [320, 180]]
    out: list[list[int]] = []
    for w, h in cand:
        if w <= max_width:
            for fps in (max_fps, 15):
                if [w, h, fps] not in out:
                    out.append([w, h, fps])
    return out or [[640, 360, 15]]


def _video_options(max_width: int, max_fps: int) -> dict[str, Any]:
    """Supported-video options. pyhap TLV-encodes profile/level, so they must be
    its single-byte constants - plain ints raise and the camera is never added."""
    return {
        "codec": {
            "profiles": list(VIDEO_CODEC_PARAM_PROFILE_ID_TYPES.values()),
            "levels": list(VIDEO_CODEC_PARAM_LEVEL_TYPES.values()),
        },
        "resolutions": _resolutions(max_width, max_fps),
    }


def _stream_cmd(input_url: str) -> str:
    """ffmpeg template: read the live HLS playlist, emit SRTP to HomeKit.

    The input is arlomon's own HLS, never the camera: LiveManager stays the only
    client of the camera's single RTSP slot. `{...}` placeholders are filled by
    pyhap from the negotiated session. Video only, which HomeKit accepts.
    """
    return (
        "ffmpeg -nostdin -hide_banner -loglevel error "
        "-re -allowed_extensions ALL -live_start_index -2 -i " + input_url + " "
        "-map 0:v:0 -an -sn -dn -c:v libx264 -pix_fmt yuv420p -profile:v high "
        "-preset ultrafast -tune zerolatency -r {fps} -vf scale={width}:{height} "
        "-force_key_frames expr:gte(t,n_forced*2) "
        "-b:v {v_max_bitrate}k -maxrate {v_max_bitrate}k -bufsize {v_max_bitrate}k "
        "-payload_type {v_payload_type} -ssrc {v_ssrc} -f rtp "
        "-srtp_out_suite AES_CM_128_HMAC_SHA1_80 -srtp_out_params {v_srtp_key} "
        "srtp://{address}:{v_port}?rtcpport={v_port}&pkt_size=1316"
    )


class _Call:
    """Thread-safe bridge from the HAP thread into arlomon's async methods."""

    def __init__(self, loop: asyncio.AbstractEventLoop, service: Any):
        self.loop = loop
        self.svc = service

    def run(self, coro, timeout: float = 20.0):
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
            return fut.result(timeout=timeout)
        except Exception as e:  # pragma: no cover - device-dependent
            log.warning("homekit: async call failed: %s", e)
            return None

    async def live_input(self, camera_id: str) -> Optional[str]:
        """Start (or join) the shared live stream; return what ffmpeg should read.
        Awaited on the HAP loop, runs on arlomon's."""
        fut = asyncio.run_coroutine_threadsafe(self._live_input(camera_id), self.loop)
        return await asyncio.wrap_future(fut)

    async def _live_input(self, camera_id: str) -> Optional[str]:
        live = self.svc.live
        # Don't hammer a camera that is in deep sleep (same guard as the web UI).
        if not live or await self.svc.source.reachable(camera_id) is False:
            return None
        info = await live.ensure(camera_id)
        if not info:
            return None
        if info.get("external"):
            return info["hls"]
        return str(live.streams[camera_id].playlist.resolve())

    def touch(self, camera_id: str) -> bool:
        return bool(self.svc.live and self.svc.live.touch(camera_id))

    def snapshot(self, camera_id: str) -> Optional[bytes]:
        # Under pyhap's 9s response timeout.
        return self.run(self._snapshot(camera_id), timeout=8.0)

    async def _snapshot(self, camera_id: str) -> Optional[bytes]:
        """A still that never wakes the camera. The Home app re-requests tiles
        every few seconds while open; starting a stream for each would churn the
        camera into the RTSP wedge."""
        live = self.svc.live
        if live and not live.external_hls and live.is_active(camera_id):
            data = await live._frame_from_hls(camera_id, wait_s=1.0)
            if data:
                return data
        rel = self.svc.store.snapshot_rel(camera_id)
        return (self.svc.store.media_dir / rel).read_bytes() if rel else None

    def set_mode(self, mode_str: str) -> None:
        from .models import Mode
        try:
            self.svc.set_mode(Mode(mode_str))
        except Exception as e:  # pragma: no cover
            log.warning("homekit: set_mode failed: %s", e)


if HAP_AVAILABLE:

    class MotionAccessory(Accessory):
        category = CATEGORY_SENSOR

        def __init__(self, driver, name, camera_id):
            super().__init__(driver, name)
            self.camera_id = camera_id
            serv = self.add_preload_service("MotionSensor")
            self._char = serv.configure_char("MotionDetected", value=False)

        def set_motion(self, active: bool) -> None:
            try:
                self._char.set_value(bool(active))
            except Exception:  # pragma: no cover
                pass

    class ArloHapCamera(HapCamera):
        """A HomeKit camera fed from arlomon's shared live stream.

        pyhap awaits the stream hooks on its own event loop, so they must be
        coroutines and must await super().
        """

        def __init__(self, options, driver, name, camera_id, caller: _Call):
            super().__init__(options, driver, name)
            self.camera_id = camera_id
            self.caller = caller

        def get_snapshot(self, image_size):  # noqa: D401 - pyhap hook
            # Falls back to pyhap's stock image if we have never taken a still.
            return self.caller.snapshot(self.camera_id) or super().get_snapshot(image_size)

        async def start_stream(self, session_info, stream_config):  # pyhap hook
            try:
                src = await self.caller.live_input(self.camera_id)
            except Exception:
                log.exception("homekit: live start failed for %s", self.camera_id)
                src = None
            if not src:
                log.warning("homekit: %s unavailable; cannot start HomeKit stream",
                            self.camera_id)
            if not src or session_info.get("stopped"):
                return self._abandon(session_info)
            config = dict(stream_config)
            pt = config.get("v_payload_type")
            if isinstance(pt, bytes):       # raw TLV byte; ffmpeg needs a number
                config["v_payload_type"] = pt[0]
            self.start_stream_cmd = _stream_cmd(src)
            if not await super().start_stream(session_info, config):
                return self._abandon(session_info)
            if session_info.get("stopped"):  # closed while ffmpeg was spawning
                await super().stop_stream(session_info)
                return self._abandon(session_info)
            session_info["watch"] = asyncio.create_task(self._watch(session_info["process"]))
            return True

        def _abandon(self, session_info) -> bool:
            # The user can close the tile while the camera is still waking, which
            # drops the session; pyhap deletes it again after a failed start.
            self.sessions.setdefault(session_info["id"], session_info)
            return False

        async def _watch(self, process) -> None:
            """Hold the live stream open while HomeKit is watching. Once we stop
            touching it, LiveManager's idle reaper does the clean teardown (and
            leaves it up if a browser is watching too)."""
            while process.returncode is None:
                if not self.caller.touch(self.camera_id):
                    log.info("homekit: live stream for %s ended", self.camera_id)
                    process.terminate()
                    return
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except asyncio.TimeoutError:
                    pass
            err = (await process.stderr.read())[-400:].decode(errors="replace").strip()
            log.warning("homekit: ffmpeg for %s exited rc=%s: %s",
                        self.camera_id, process.returncode, err)

        async def reconfigure_stream(self, session_info, stream_config):  # pyhap hook
            # pyhap's default starts a second ffmpeg and then reports failure.
            # Keep the running stream; HomeKit scales it.
            return True

        async def stop_stream(self, session_info):  # pyhap hook
            session_info["stopped"] = True
            watch = session_info.pop("watch", None)
            if watch:
                watch.cancel()
            await super().stop_stream(session_info)

    class SecuritySystem(Accessory):
        category = CATEGORY_ALARM_SYSTEM

        def __init__(self, driver, name, caller: _Call):
            super().__init__(driver, name)
            self.caller = caller
            serv = self.add_preload_service("SecuritySystem")
            self._cur = serv.configure_char("SecuritySystemCurrentState", value=HK_DISARM)
            self._tgt = serv.configure_char(
                "SecuritySystemTargetState", value=HK_DISARM, setter_callback=self._on_target)

        def _on_target(self, value):
            mode = HK_TO_MODE.get(int(value), "disarmed")
            log.info("homekit: security target -> %s (%s)", value, mode)
            self.caller.set_mode(mode)
            self._cur.set_value(int(value))

        def set_mode(self, mode_str: str) -> None:
            hk = MODE_TO_HK.get(mode_str, HK_DISARM)
            try:
                self._cur.set_value(hk)
                self._tgt.set_value(hk)
            except Exception:  # pragma: no cover
                pass


class HomeKitBridge:
    """Owns the HAP driver and routes arlomon events to HomeKit accessories."""

    def __init__(self, cfg, service):
        self.cfg = cfg
        self.svc = service
        self.driver = None
        self._thread: Optional[threading.Thread] = None
        self._motion: dict[str, Any] = {}
        self._security = None
        self._caller: Optional[_Call] = None

    @property
    def available(self) -> bool:
        return HAP_AVAILABLE and self.cfg.enabled

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if not self.cfg.enabled:
            return
        if not HAP_AVAILABLE:
            log.warning("homekit: enabled but 'pyhap' (HAP-python) is not installed; "
                        "add HAP-python to the venv and restart")
            return
        self._caller = _Call(loop, self.svc)
        state_file = str(self.svc.store.data_dir / "homekit.state")
        addr = self._local_ip()
        # Pass the pincode explicitly (else pyhap generates a random one and the
        # logged PIN won't pair), and advertise on the home-LAN address so a
        # multi-homed Pi (camera AP + LAN) is discoverable from the iPhone.
        # Note: the pincode is baked into homekit.state on first run; to change
        # it later, delete that file and re-pair.
        self.driver = AccessoryDriver(address=addr, port=self.cfg.port,
                                      persist_file=state_file,
                                      pincode=self.cfg.pin.encode())
        bridge = Bridge(self.driver, self.cfg.bridge_name)

        cams = self.svc.store.list_cameras()
        for cam in cams:
            name = cam.name or cam.id
            if self.cfg.motion_sensors:
                try:
                    acc = MotionAccessory(self.driver, f"{name} Motion", cam.id)
                    self._motion[cam.id] = acc
                    bridge.add_accessory(acc)
                except Exception:
                    log.exception("homekit: failed to add motion sensor for %s", cam.id)

        if self.cfg.security_system:
            try:
                self._security = SecuritySystem(self.driver, "Arlo Security", self._caller)
                self._security.set_mode(self.svc.mode.value)
                bridge.add_accessory(self._security)
            except Exception:
                log.exception("homekit: failed to add security-system accessory")

        # Cameras go last: pyhap numbers accessories in the order they are added,
        # and HomeKit identifies them by that number. Adding cameras must not
        # renumber the sensors of an already-paired home.
        if self.cfg.cameras:
            for cam in cams:
                try:
                    options = {
                        "video": _video_options(self.cfg.max_width, self.cfg.max_fps),
                        "audio": {"codecs": [{"type": "OPUS", "samplerate": 24}]},
                        "srtp": True,
                        "address": addr,
                    }
                    bridge.add_accessory(ArloHapCamera(
                        options, self.driver, cam.name or cam.id, cam.id, self._caller))
                except Exception:
                    log.exception("homekit: failed to add camera accessory for %s", cam.id)

        self.driver.add_accessory(accessory=bridge)
        self._thread = threading.Thread(target=self.driver.start, daemon=True, name="homekit")
        self._thread.start()
        log.info("homekit: bridge '%s' started on port %d; pair with code %s",
                 self.cfg.bridge_name, self.cfg.port, self.cfg.pin)

    def _local_ip(self) -> str:
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "0.0.0.0"

    # ---- called from arlomon (main loop) --------------------------------
    def on_motion(self, camera_id: str, active: bool) -> None:
        acc = self._motion.get(camera_id)
        if acc:
            acc.set_motion(active)

    def on_mode(self, mode_str: str) -> None:
        if self._security:
            self._security.set_mode(mode_str)

    def stop(self) -> None:
        if self.driver:
            try:
                self.driver.stop()
            except Exception:  # pragma: no cover
                pass

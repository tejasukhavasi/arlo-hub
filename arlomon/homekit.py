"""Optional HomeKit (Apple Home) bridge for arlomon.

Exposes each camera to Apple Home *locally* - no Arlo hub, no cloud, no
subscription - using HAP-python (the `pyhap` package, Apple's published HAP
protocol). It publishes, per camera:

  * a **motion sensor** driven by arlomon's own motion detection, and
  * a **camera accessory** (snapshot + live view) whose RTSP is primed through
    arlomon's base-station commands before streaming (our cameras don't serve
    RTSP until told to), and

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
    from pyhap.camera import Camera as HapCamera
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


def _stream_cmd(rtsp_url: str) -> str:
    """ffmpeg template: pull the (already-primed) camera RTSP, emit SRTP to HomeKit.

    `{...}` placeholders are filled by pyhap from the negotiated session. Audio
    is omitted for phase one (video-only), which HomeKit accepts.
    """
    return (
        "ffmpeg -nostdin -hide_banner -loglevel error "
        "-rtsp_transport tcp -i " + rtsp_url + " -an -sn -dn "
        "-map 0:v -c:v libx264 -pix_fmt yuv420p -profile:v high -preset ultrafast "
        "-tune zerolatency -r {fps} -vf scale={width}:{height} "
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

    def prime(self, camera_id: str) -> Optional[str]:
        return self.run(self.svc.source.stream_url(camera_id))

    def end_stream(self, camera_id: str) -> None:
        self.run(self.svc.source.end_stream(camera_id), timeout=8.0)

    def snapshot(self, camera_id: str) -> Optional[bytes]:
        if self.svc.live:
            return self.run(self.svc.live.snapshot_frame(camera_id), timeout=25.0)
        return None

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
        """A HomeKit camera that primes the Arlo camera before streaming."""

        def __init__(self, options, driver, name, camera_id, caller: _Call):
            super().__init__(options, driver, name)
            self.camera_id = camera_id
            self.caller = caller

        def get_snapshot(self, image_size):  # noqa: D401 - pyhap hook
            data = self.caller.snapshot(self.camera_id)
            if data:
                return data
            # 1x1 transparent JPEG fallback so the Home app doesn't error out.
            return bytes.fromhex(
                "ffd8ffe000104a46494600010100000100010000ffdb00430008060607"
                "06050807070809090a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20"
                "242e2720222c231c1c2837292c30313434341f27393d38323c2e33343"
                "2ffc0000b080001000101011100ffc4001f0000010501010101010100"
                "0000000000000000010203040506070809000affda0008010100003f00"
                "d2ffd9")

        def start_stream(self, session_info, stream_config):  # pyhap hook
            # Prime the camera (quality + UserStreamActive) so its RTSP comes up.
            rtsp = self.caller.prime(self.camera_id)
            if not rtsp:
                log.warning("homekit: %s unreachable; cannot start HomeKit stream",
                            self.camera_id)
                return False
            # Rebuild the ffmpeg command with this camera's (now live) RTSP URL.
            self.start_stream_cmd = _stream_cmd(rtsp)
            return super().start_stream(session_info, stream_config)

        def stop_stream(self, session_info):  # pyhap hook
            try:
                super().stop_stream(session_info)
            finally:
                self.caller.end_stream(self.camera_id)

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
            if self.cfg.cameras:
                try:
                    options = {
                        "video": {
                            "codec": {
                                "profiles": [0, 1, 2],   # baseline, main, high
                                "levels": [0, 1, 2],     # 3.1, 3.2, 4.0
                            },
                            "resolutions": _resolutions(self.cfg.max_width, self.cfg.max_fps),
                        },
                        "audio": {"codecs": [{"type": "OPUS", "samplerate": 24}]},
                        "srtp": True,
                        "address": addr,
                        "start_stream_cmd": _stream_cmd("rtsp://127.0.0.1/placeholder"),
                    }
                    acc = ArloHapCamera(options, self.driver, name, cam.id, self._caller)
                    bridge.add_accessory(acc)
                except Exception:
                    log.exception("homekit: failed to add camera accessory for %s", cam.id)

        if self.cfg.security_system:
            try:
                self._security = SecuritySystem(self.driver, "Arlo Security", self._caller)
                self._security.set_mode(self.svc.mode.value)
                bridge.add_accessory(self._security)
            except Exception:
                log.exception("homekit: failed to add security-system accessory")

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

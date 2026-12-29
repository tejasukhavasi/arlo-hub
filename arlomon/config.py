"""Configuration loading. Everything lives in one YAML file (see config.example.yaml)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .models import Mode


@dataclass
class CameraConfig:
    name: str | None = None
    # Modes in which this camera raises alerts. Perimeter cameras usually
    # get ["away", "home"]; indoor cameras just ["away"].
    arm_modes: list[str] = field(default_factory=lambda: ["away"])
    # Object labels that should raise an alert (needs object detection).
    alert_labels: list[str] = field(default_factory=lambda: ["person"])
    # Named polygons in normalized coordinates: {"porch": [[x, y], ...]}
    zones: dict[str, list[list[float]]] = field(default_factory=dict)
    # If set, only detections inside these zones raise alerts.
    alert_zones: list[str] = field(default_factory=list)


@dataclass
class DetectionConfig:
    sample_frames: int = 8
    motion_enabled: bool = True
    motion_min_area: float = 0.005          # fraction of frame
    objects_enabled: bool = False
    objects_model: str = "models/yolov8n.onnx"
    objects_min_confidence: float = 0.5
    objects_labels: list[str] = field(
        default_factory=lambda: ["person", "car", "truck", "bicycle", "motorcycle", "dog", "cat"])


@dataclass
class RulesConfig:
    cooldown_seconds: int = 60
    battery_low_percent: int = 20
    offline_after_minutes: int = 30
    quiet_hours: str | None = None          # e.g. "23:00-06:00": alerts become warnings


@dataclass
class LiveConfig:
    enabled: bool = True
    segment_seconds: float = 1.0            # HLS target segment length
    playlist_files: int = 8                 # segments kept in the sliding window
    idle_timeout: int = 45                  # stop the stream this long after last keepalive
    max_seconds: int = 300                  # hard cap per live session (battery protection)
    start_timeout: int = 15                 # give up if no playlist appears in this long
    external_hls: str | None = None         # e.g. http://pi:1984/api/stream.m3u8?src={id} (go2rtc)
    # Keep-alive: poke cameras so they stay reachable for on-demand live view.
    keepalive: str = "charging"             # off | charging | all
    keepalive_min_interval: int = 45        # floor (and probe interval while asleep)
    keepalive_max_interval: int = 300       # ceiling the tuner will grow toward
    keepalive_step: int = 30                # interval change per adjustment
    keepalive_grow_after: int = 5           # successes at an interval before growing it
    keepalive_tick: int = 5                 # how often the loop checks for due pokes


@dataclass
class AudioConfig:
    talk_enabled: bool = False              # two-way audio ("Call"); EXPERIMENTAL
    start_video: bool = False               # also open live video during a call (often breaks audio)


@dataclass
class NtfyConfig:
    url: str | None = None                  # e.g. http://127.0.0.1:2586
    topic: str = "arlo-monitor"
    token: str | None = None
    attach_snapshot: bool = True


@dataclass
class HomeKitConfig:
    enabled: bool = False                   # expose cameras to Apple Home via HAP
    pin: str = "031-45-154"                 # pairing code shown in the app (format NNN-NN-NNN)
    port: int = 51826                       # HAP TCP port
    bridge_name: str = "Arlo Hub"           # name of the bridge in the Home app
    cameras: bool = True                    # publish camera accessories (live view + snapshot)
    motion_sensors: bool = True             # publish a motion sensor per camera
    security_system: bool = True            # arm/disarm accessory mapped to Home/Away/Disarmed
    max_width: int = 1280                   # cap streamed resolution (camera RTSP is ~1080p)
    max_fps: int = 24


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8080
    public_url: str = "http://localhost:8080"   # used for links in notifications
    auth_token: str | None = None
    data_dir: Path = Path("data")
    retention_days: int = 30
    max_storage_gb: float = 100.0
    clip_seconds: int = 15
    source: dict[str, Any] = field(default_factory=lambda: {"type": "simulated"})
    initial_mode: Mode = Mode.AWAY
    detection: DetectionConfig = field(default_factory=DetectionConfig)
    rules: RulesConfig = field(default_factory=RulesConfig)
    ntfy: NtfyConfig = field(default_factory=NtfyConfig)
    live: LiveConfig = field(default_factory=LiveConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    homekit: HomeKitConfig = field(default_factory=HomeKitConfig)
    cameras: dict[str, CameraConfig] = field(default_factory=dict)

    def camera(self, camera_id: str) -> CameraConfig:
        return self.cameras.get(camera_id) or CameraConfig()


def _build(cls, data: dict[str, Any] | None):
    data = dict(data or {})
    known = cls.__dataclass_fields__
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"unknown {cls.__name__} keys: {sorted(unknown)}")
    return cls(**data)


def load_config(path: str | Path | None) -> Config:
    raw: dict[str, Any] = {}
    if path:
        p = Path(path)
        raw = yaml.safe_load(p.read_text()) or {}
    server = raw.get("server", {})
    storage = raw.get("storage", {})
    cfg = Config(
        host=server.get("host", "0.0.0.0"),
        port=int(server.get("port", 8080)),
        public_url=server.get("public_url", "http://localhost:8080").rstrip("/"),
        auth_token=server.get("auth_token"),
        data_dir=Path(storage.get("data_dir", "data")),
        retention_days=int(storage.get("retention_days", 30)),
        max_storage_gb=float(storage.get("max_storage_gb", 100)),
        clip_seconds=int(raw.get("recording", {}).get("clip_seconds", 15)),
        source=raw.get("source", {"type": "simulated"}),
        initial_mode=Mode(raw.get("mode", "away")),
        detection=_build(DetectionConfig, raw.get("detection")),
        rules=_build(RulesConfig, raw.get("rules")),
        ntfy=_build(NtfyConfig, raw.get("ntfy")),
        live=_build(LiveConfig, raw.get("live")),
        audio=_build(AudioConfig, raw.get("audio")),
        homekit=_build(HomeKitConfig, raw.get("homekit")),
        cameras={cid: _build(CameraConfig, c) for cid, c in (raw.get("cameras") or {}).items()},
    )
    return cfg

"""Core data types shared across the backend."""
from __future__ import annotations

import enum
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any


def new_id() -> str:
    return uuid.uuid4().hex[:16]


class EventKind(str, enum.Enum):
    MOTION = "motion"        # PIR / motion trigger from a camera
    BUTTON = "button"        # doorbell press
    AUDIO = "audio"          # audio trigger
    STATUS = "status"        # periodic status (battery, signal, ...)
    OFFLINE = "offline"      # produced by the health watchdog
    ONLINE = "online"


class Mode(str, enum.Enum):
    AWAY = "away"            # everything armed
    HOME = "home"            # only cameras armed for "home"
    DISARMED = "disarmed"    # record, but only health/doorbell alerts


class Severity(str, enum.Enum):
    INFO = "info"            # stored, shown in the timeline, no push
    WARNING = "warning"      # push, normal priority (battery, offline)
    ALERT = "alert"          # push, high priority (person while away)


@dataclass
class Camera:
    id: str
    name: str
    model: str = ""
    battery: int | None = None
    signal: int | None = None
    online: bool = True
    last_seen: float | None = None
    stream_url: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CameraEvent:
    camera_id: str
    kind: EventKind
    ts: float = field(default_factory=time.time)
    data: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=new_id)


@dataclass
class Detection:
    label: str
    confidence: float
    # normalized (x, y, w, h), origin top-left, values 0..1
    box: tuple[float, float, float, float]
    zone: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["box"] = list(self.box)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Detection":
        return cls(d["label"], float(d["confidence"]), tuple(d["box"]), d.get("zone"))


@dataclass
class Signal:
    camera_id: str
    severity: Severity
    title: str
    message: str
    event_id: str | None = None
    labels: list[str] = field(default_factory=list)
    ts: float = field(default_factory=time.time)
    id: str = field(default_factory=new_id)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["severity"] = self.severity.value
        return d

"""Adaptive keep-alive tuner for battery cameras.

Battery Arlo cameras deep-sleep when idle and then become unreachable on their
command port until PIR motion wakes them - so on-demand live view fails. The
real Arlo base avoids this with a proprietary low-power link; we approximate it
by periodically poking the camera (a cheap statusRequest) to reset its idle
timer so it stays in connected-standby and reachable.

The catch is the right interval: too short wastes battery (every poke briefly
wakes the SoC), too long lets the camera slip into deep sleep. Rather than
guess, this tuner finds it empirically, per camera:

  * while pokes keep succeeding, it GROWS the interval (fewer wakes) after a run
    of successes at the current interval;
  * when a poke fails (the camera slept despite being poked), the interval was
    too long, so it records that ceiling and BACKS OFF to the largest interval
    that had proven stable.

Over time each camera converges on the largest interval that still keeps it
awake - the optimum. A powered camera never drops, so it simply grows to the
max and pokes rarely; a battery camera settles at its own sleep threshold.

This module is pure (no I/O) so the convergence logic is unit-testable; the
async loop that actually pokes cameras lives in service.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class CamTuner:
    cam_id: str
    min_i: float
    max_i: float
    step: float
    grow_after: int
    interval: float = 0.0
    reachable: bool | None = None
    ok_streak: int = 0
    proven: float = 0.0               # largest interval that held for grow_after pokes
    last_drop_interval: float | None = None   # interval at which a drop was seen (ceiling)
    pokes: int = 0
    oks: int = 0
    drops: int = 0
    last_ok_ts: float | None = None
    last_poke_ts: float | None = None
    reachable_since: float | None = None
    next_due: float = 0.0

    def __post_init__(self) -> None:
        if self.interval <= 0:
            self.interval = self.min_i

    def record(self, ok: bool, now: float) -> None:
        """Feed one poke result in; updates the interval and schedules the next poke."""
        self.pokes += 1
        self.last_poke_ts = now
        if ok:
            self.oks += 1
            self.last_ok_ts = now
            if self.reachable is True:
                self.ok_streak += 1
            else:                       # was unknown/asleep -> just came back
                self.reachable = True
                self.reachable_since = now
                self.ok_streak = 1
            if self.ok_streak >= self.grow_after:
                # Current interval proved stable; remember it and try a longer one.
                self.proven = max(self.proven, self.interval)
                if self.interval < self.max_i:
                    self.interval = min(self.max_i, self.interval + self.step)
                self.ok_streak = 0
            self.next_due = now + self.interval
        else:
            self.drops += 1
            if self.reachable is True:  # awake -> unreachable: this interval was too long
                self.last_drop_interval = self.interval
                # Fall back to the largest proven-stable interval (or the floor).
                self.interval = max(self.min_i, self.proven or self.min_i)
            self.reachable = False
            self.reachable_since = None
            self.ok_streak = 0
            # Keep probing at the floor so we notice the next motion-wake quickly.
            self.next_due = now + self.min_i

    def optimal(self) -> float | None:
        """Best current estimate of the longest interval that keeps this camera awake."""
        if self.proven:
            return self.proven
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "interval": round(self.interval, 1),
            "reachable": self.reachable,
            "ok_streak": self.ok_streak,
            "proven_optimal": round(self.proven, 1) if self.proven else None,
            "drop_ceiling": round(self.last_drop_interval, 1) if self.last_drop_interval else None,
            "pokes": self.pokes,
            "oks": self.oks,
            "drops": self.drops,
            "last_ok_ts": self.last_ok_ts,
            "reachable_since": self.reachable_since,
            "next_due": self.next_due,
        }


@dataclass
class KeepAlive:
    """Owns per-camera tuners and the shared tuning parameters."""
    policy: str = "charging"            # off | charging | all
    min_interval: float = 45.0
    max_interval: float = 300.0
    step: float = 30.0
    grow_after: int = 5
    tuners: dict[str, CamTuner] = field(default_factory=dict)

    def tuner(self, cam_id: str) -> CamTuner:
        t = self.tuners.get(cam_id)
        if t is None:
            t = CamTuner(cam_id, self.min_interval, self.max_interval, self.step, self.grow_after)
            self.tuners[cam_id] = t
        return t

    def applies(self, charging: bool | None) -> bool:
        if self.policy == "off":
            return False
        if self.policy == "all":
            return True
        if self.policy == "charging":
            return bool(charging)
        return False

    def due(self, cam_id: str, now: float) -> bool:
        return now >= self.tuner(cam_id).next_due

    def record(self, cam_id: str, ok: bool, now: float) -> None:
        self.tuner(cam_id).record(ok, now)

    def set_params(self, **kw: Any) -> None:
        for key in ("policy", "min_interval", "max_interval", "step", "grow_after"):
            if kw.get(key) is not None:
                setattr(self, key, kw[key])
        # Push interval bounds down into existing tuners.
        for t in self.tuners.values():
            t.min_i, t.max_i, t.step, t.grow_after = (
                self.min_interval, self.max_interval, self.step, self.grow_after)
            t.interval = max(self.min_interval, min(self.max_interval, t.interval))

    def stats(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "min_interval": self.min_interval,
            "max_interval": self.max_interval,
            "step": self.step,
            "grow_after": self.grow_after,
            "cameras": {cid: t.to_dict() for cid, t in self.tuners.items()},
        }

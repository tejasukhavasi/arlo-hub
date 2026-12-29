"""SQLite storage for cameras, events, signals and settings, plus media retention."""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .models import Camera, CameraEvent, Detection, EventKind, Signal

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS cameras (
    id TEXT PRIMARY KEY, name TEXT, model TEXT, battery INTEGER, signal INTEGER,
    online INTEGER, last_seen REAL, stream_url TEXT, extra TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, camera_id TEXT, kind TEXT, ts REAL, data TEXT,
    clip TEXT, thumb TEXT, detections TEXT, labels TEXT, severity TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts DESC);
CREATE INDEX IF NOT EXISTS events_cam_ts ON events(camera_id, ts DESC);
CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY, ts REAL, camera_id TEXT, event_id TEXT, severity TEXT,
    title TEXT, message TEXT, labels TEXT
);
CREATE INDEX IF NOT EXISTS signals_ts ON signals(ts DESC);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""


class Store:
    """Thread-safe wrapper around one SQLite connection.

    Calls are quick, so the async code calls these directly; heavy work
    (video analysis) happens elsewhere.
    """

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.media_dir = self.data_dir / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.data_dir / "arlomon.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _exec(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            cur = self._db.execute(sql, args)
            rows = cur.fetchall()
            self._db.commit()
            return rows

    # ---- media paths -------------------------------------------------
    def media_path_for(self, camera_id: str, event_id: str, ts: float, suffix: str) -> Path:
        day = time.strftime("%Y/%m/%d", time.localtime(ts))
        p = self.media_dir / camera_id / day / f"{event_id}{suffix}"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def rel(self, p: Path | None) -> str | None:
        return str(Path(p).relative_to(self.media_dir)) if p else None

    # ---- cameras -----------------------------------------------------
    def upsert_camera(self, cam: Camera) -> None:
        self._exec(
            "INSERT INTO cameras VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "name=excluded.name, model=excluded.model, battery=excluded.battery, "
            "signal=excluded.signal, online=excluded.online, last_seen=excluded.last_seen, "
            "stream_url=excluded.stream_url, extra=excluded.extra",
            (cam.id, cam.name, cam.model, cam.battery, cam.signal, int(cam.online),
             cam.last_seen, cam.stream_url, json.dumps(cam.extra)),
        )

    def get_camera(self, camera_id: str) -> Camera | None:
        rows = self._exec("SELECT * FROM cameras WHERE id=?", (camera_id,))
        return self._apply_name(self._camera(rows[0])) if rows else None

    def list_cameras(self) -> list[Camera]:
        cams = [self._apply_name(self._camera(r))
                for r in self._exec("SELECT * FROM cameras ORDER BY name")]
        return sorted(cams, key=lambda c: c.name.lower())

    def _apply_name(self, cam: Camera) -> Camera:
        """Overlay a user-set display name (from the app) if one exists."""
        override = self.get_setting(f"name:{cam.id}")
        if override:
            cam.name = override
        return cam

    def camera_name_override(self, camera_id: str) -> str | None:
        return self.get_setting(f"name:{camera_id}")

    def set_camera_name(self, camera_id: str, name: str | None) -> None:
        key = f"name:{camera_id}"
        if name and name.strip():
            self.set_setting(key, name.strip())
        else:
            self._exec("DELETE FROM settings WHERE key=?", (key,))

    # ---- per-camera enable/disable (e.g. while charging) --------------
    def camera_disabled(self, camera_id: str) -> bool:
        return self.get_setting(f"disabled:{camera_id}") == "1"

    def set_camera_disabled(self, camera_id: str, disabled: bool) -> None:
        key = f"disabled:{camera_id}"
        if disabled:
            self.set_setting(key, "1")
        else:
            self._exec("DELETE FROM settings WHERE key=?", (key,))

    @staticmethod
    def _camera(r: sqlite3.Row) -> Camera:
        return Camera(r["id"], r["name"], r["model"] or "", r["battery"], r["signal"],
                      bool(r["online"]), r["last_seen"], r["stream_url"],
                      json.loads(r["extra"] or "{}"))

    # ---- events ------------------------------------------------------
    def add_event(self, ev: CameraEvent, clip: Path | None = None, thumb: Path | None = None,
                  detections: list[Detection] | None = None, severity: str | None = None) -> None:
        dets = detections or []
        labels = sorted({d.label for d in dets})
        self._exec(
            "INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ev.id, ev.camera_id, ev.kind.value, ev.ts, json.dumps(ev.data), self.rel(clip),
             self.rel(thumb), json.dumps([d.to_dict() for d in dets]), json.dumps(labels), severity),
        )

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        rows = self._exec("SELECT * FROM events WHERE id=?", (event_id,))
        return self._event(rows[0]) if rows else None

    def list_events(self, camera_id: str | None = None, before: float | None = None,
                    limit: int = 50, alerts_only: bool = False,
                    kinds: list[str] | None = None) -> list[dict[str, Any]]:
        where, args = [], []
        if camera_id:
            where.append("camera_id=?"); args.append(camera_id)
        if before:
            where.append("ts<?"); args.append(before)
        if alerts_only:
            where.append("severity IN ('alert','warning')")
        if kinds:
            where.append(f"kind IN ({','.join('?' * len(kinds))})"); args.extend(kinds)
        sql = "SELECT * FROM events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        return [self._event(r) for r in self._exec(sql, tuple(args))]

    @staticmethod
    def _event(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"], "camera_id": r["camera_id"], "kind": r["kind"], "ts": r["ts"],
            "data": json.loads(r["data"] or "{}"), "clip": r["clip"], "thumb": r["thumb"],
            "detections": json.loads(r["detections"] or "[]"),
            "labels": json.loads(r["labels"] or "[]"), "severity": r["severity"],
        }

    def latest_thumb(self, camera_id: str) -> str | None:
        rel, _ = self.latest_thumb_info(camera_id)
        return rel

    def latest_thumb_info(self, camera_id: str) -> tuple[str | None, float | None]:
        """The most recent motion-alert thumbnail for a camera, with its event time."""
        rows = self._exec("SELECT thumb, ts FROM events WHERE camera_id=? AND thumb IS NOT NULL "
                          "ORDER BY ts DESC LIMIT 1", (camera_id,))
        return (rows[0]["thumb"], rows[0]["ts"]) if rows else (None, None)

    # ---- on-demand snapshots (the camera tile image) -----------------
    def save_snapshot(self, camera_id: str, data: bytes) -> tuple[str, float]:
        """Store a still for a camera's tile; returns (media-relative path, timestamp).

        The timestamp is recorded and returned so every surface (the live bus
        broadcast and a later /api/cameras fetch) can use the SAME value for
        'newest wins' tile selection and for cache-busting the stable filename.
        """
        safe = "".join(c for c in camera_id if c.isalnum() or c in "-_") or "cam"
        p = self.media_dir / "snapshots" / f"{safe}.jpg"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        rel = self.rel(p)
        ts = time.time()
        self.set_setting(f"snap:{camera_id}", rel)
        self.set_setting(f"snapts:{camera_id}", str(ts))
        return rel, ts

    def snapshot_rel(self, camera_id: str) -> str | None:
        rel, _ = self.snapshot_info(camera_id)
        return rel

    def snapshot_info(self, camera_id: str) -> tuple[str | None, float | None]:
        """The on-demand snapshot for a camera, with the time it was taken."""
        rel = self.get_setting(f"snap:{camera_id}")
        if not (rel and (self.media_dir / rel).exists()):
            return None, None
        ts = self.get_setting(f"snapts:{camera_id}")
        return rel, (float(ts) if ts else None)

    # ---- signals -----------------------------------------------------
    def add_signal(self, s: Signal) -> None:
        self._exec("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?)",
                   (s.id, s.ts, s.camera_id, s.event_id, s.severity.value, s.title, s.message,
                    json.dumps(s.labels)))

    def list_signals(self, limit: int = 50, before: float | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM signals", []
        if before:
            sql += " WHERE ts<?"; args.append(before)
        sql += " ORDER BY ts DESC LIMIT ?"; args.append(max(1, min(limit, 500)))
        out = []
        for r in self._exec(sql, tuple(args)):
            d = dict(r); d["labels"] = json.loads(d["labels"] or "[]"); out.append(d)
        return out

    # ---- settings ----------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        rows = self._exec("SELECT value FROM settings WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def set_setting(self, key: str, value: str) -> None:
        self._exec("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, value))

    # ---- retention ---------------------------------------------------
    def media_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.media_dir.rglob("*") if p.is_file())

    def _delete_event_media(self, rows: list[sqlite3.Row]) -> int:
        n = 0
        for r in rows:
            for col in ("clip", "thumb"):
                if r[col]:
                    try:
                        (self.media_dir / r[col]).unlink(missing_ok=True)
                    except OSError as e:
                        log.warning("could not delete %s: %s", r[col], e)
            self._exec("DELETE FROM events WHERE id=?", (r["id"],))
            n += 1
        return n

    def enforce_retention(self, retention_days: int, max_bytes: int) -> int:
        """Delete events older than retention_days, then oldest-first until under max_bytes."""
        cutoff = time.time() - retention_days * 86400
        removed = self._delete_event_media(
            self._exec("SELECT id, clip, thumb FROM events WHERE ts<?", (cutoff,)))
        self._exec("DELETE FROM signals WHERE ts<?", (cutoff,))
        while self.media_bytes() > max_bytes:
            rows = self._exec("SELECT id, clip, thumb FROM events WHERE clip IS NOT NULL "
                              "ORDER BY ts ASC LIMIT 20")
            if not rows:
                break
            removed += self._delete_event_media(rows)
        # tidy empty day folders
        for d in sorted(self.media_dir.rglob("*"), reverse=True):
            if d.is_dir() and not any(d.iterdir()):
                shutil.rmtree(d, ignore_errors=True)
        return removed


__all__ = ["Store", "EventKind"]

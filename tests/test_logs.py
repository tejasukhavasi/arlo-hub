"""Tests for the in-memory log ring buffer and the /api/logs endpoint."""
import logging

from starlette.testclient import TestClient

from arlomon import logs
from arlomon.api import create_app
from arlomon.config import CameraConfig, Config
from arlomon.logs import RingBufferHandler
from arlomon.service import Monitor


def _rec(level, no, msg):
    return logging.makeLogRecord({"levelname": level, "levelno": no, "name": "arlomon.x", "msg": msg})


def test_ring_buffer_filters_by_level_and_caps():
    h = RingBufferHandler(capacity=3)
    h.emit(_rec("INFO", 20, "a"))
    h.emit(_rec("WARNING", 30, "b"))
    h.emit(_rec("ERROR", 40, "c"))
    assert len(h.records("INFO")) == 3
    assert [r["msg"] for r in h.records("WARNING")] == ["b", "c"]
    assert [r["msg"] for r in h.records("ERROR")] == ["c"]
    h.emit(_rec("INFO", 20, "d"))          # capacity 3 -> oldest ("a") drops
    assert [r["msg"] for r in h.records("INFO")] == ["b", "c", "d"]


def test_logs_endpoint_returns_recent(tmp_path):
    cfg = Config(data_dir=tmp_path, source={"type": "simulated", "interval": 0},
                 cameras={"front_door": CameraConfig(name="Front door")})
    logs.RING.emit(_rec("ERROR", 40, "kaboom-123"))
    with TestClient(create_app(cfg, Monitor(cfg))) as c:
        rows = c.get("/api/logs?level=WARNING&limit=50").json()
        assert any("kaboom-123" in r["msg"] for r in rows)
        assert all(r["levelno"] >= 30 for r in rows)

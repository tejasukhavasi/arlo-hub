"""Logging setup: console + a rotating file on disk + an in-memory ring buffer
the web app can read, so failures can be reviewed after the fact (e.g. why a
live stream went black) instead of being lost to the journal."""
from __future__ import annotations

import collections
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

FMT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class RingBufferHandler(logging.Handler):
    """Keeps the most recent log records in memory for /api/logs."""

    def __init__(self, capacity: int = 1000) -> None:
        super().__init__()
        self.buf: collections.deque = collections.deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buf.append({
                "ts": record.created,
                "level": record.levelname,
                "levelno": record.levelno,
                "name": record.name,
                "msg": record.getMessage(),
            })
        except Exception:
            pass

    def records(self, min_level: str = "INFO", limit: int = 200) -> list[dict]:
        threshold = logging.getLevelName((min_level or "INFO").upper())
        if not isinstance(threshold, int):
            threshold = logging.INFO
        out = [r for r in self.buf if r["levelno"] >= threshold]
        return out[-limit:]


# Module-level singleton so the API can read what the whole app logged.
RING = RingBufferHandler()


def setup_logging(data_dir: Path | str, level: str = "INFO") -> Path | None:
    """Configure root logging. Returns the log file path (or None if unwritable)."""
    root = logging.getLogger()
    root.setLevel((level or "INFO").upper())
    for h in list(root.handlers):      # replace any prior config (e.g. basicConfig)
        root.removeHandler(h)

    fmt = logging.Formatter(FMT)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)

    logfile: Path | None = None
    try:
        d = Path(data_dir)
        d.mkdir(parents=True, exist_ok=True)
        logfile = d / "arlomon.log"
        fh = RotatingFileHandler(logfile, maxBytes=2 * 1024 * 1024, backupCount=5)
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except Exception:
        logfile = None

    root.addHandler(RING)
    # Quiet the noisy per-request access log in the ring/file; keep real events.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    return logfile

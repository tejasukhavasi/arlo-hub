"""Push notifications. ntfy is the default; add others by implementing send()."""
from __future__ import annotations

import asyncio
import logging
import urllib.request
from pathlib import Path

from ..config import NtfyConfig
from ..models import Severity, Signal

log = logging.getLogger(__name__)

PRIORITY = {Severity.ALERT: "5", Severity.WARNING: "3"}
TAGS = {"person": "bust_in_silhouette", "car": "red_car", "doorbell": "bell",
        "battery": "battery", "offline": "warning", "motion": "eyes"}


class Notifier:
    async def send(self, signal: Signal, link: str | None, image: Path | None) -> None:
        raise NotImplementedError


class LogNotifier(Notifier):
    async def send(self, signal, link, image):
        log.info("NOTIFY [%s] %s - %s", signal.severity.value, signal.title, signal.message)


class NtfyNotifier(Notifier):
    """Publishes to an ntfy server. Self-host it on the same box (see README)."""

    def __init__(self, cfg: NtfyConfig) -> None:
        self.cfg = cfg

    def _send_sync(self, signal: Signal, link: str | None, image: Path | None) -> None:
        url = f"{self.cfg.url.rstrip('/')}/{self.cfg.topic}"
        headers = {
            "Title": signal.title,
            "Priority": PRIORITY.get(signal.severity, "3"),
            "Tags": ",".join(TAGS[l] for l in signal.labels if l in TAGS) or "eyes",
        }
        if link:
            headers["Click"] = link
        if self.cfg.token:
            headers["Authorization"] = f"Bearer {self.cfg.token}"
        if image and self.cfg.attach_snapshot and image.exists():
            headers["Message"] = signal.message or signal.title
            headers["Filename"] = "snapshot.jpg"
            req = urllib.request.Request(url, data=image.read_bytes(), method="PUT", headers=headers)
        else:
            req = urllib.request.Request(url, data=(signal.message or signal.title).encode(),
                                         method="POST", headers=headers)
        # header values must be latin-1; strip anything else
        req.headers = {k: v.encode("latin-1", "ignore").decode("latin-1") for k, v in req.headers.items()}
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()

    async def send(self, signal, link, image):
        try:
            await asyncio.to_thread(self._send_sync, signal, link, image)
        except Exception as e:
            log.error("ntfy publish failed: %s", e)


def make_notifiers(cfg: NtfyConfig) -> list[Notifier]:
    out: list[Notifier] = [LogNotifier()]
    if cfg.url:
        out.append(NtfyNotifier(cfg))
    return out

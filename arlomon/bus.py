"""Tiny asyncio pub/sub used to fan events out to the pipeline and to live web clients."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger(__name__)


class Bus:
    def __init__(self, maxsize: int = 256) -> None:
        self._subs: dict[str, set[asyncio.Queue]] = {}
        self._maxsize = maxsize

    def subscribe(self, topic: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(self._maxsize)
        self._subs.setdefault(topic, set()).add(q)
        return q

    def unsubscribe(self, topic: str, q: asyncio.Queue) -> None:
        self._subs.get(topic, set()).discard(q)

    def publish(self, topic: str, item: Any) -> None:
        for q in list(self._subs.get(topic, ())):
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                log.warning("subscriber on %s is full; dropping item", topic)

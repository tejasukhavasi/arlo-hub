"""Confirms that a sensor trigger actually contains visible motion.

Arlo cameras trigger on a PIR (heat) sensor, which fires on sun, wind-blown
warm air, etc. Comparing sampled frames weeds out a good share of those.
"""
from __future__ import annotations

import cv2
import numpy as np

from ..models import Detection


class MotionDetector:
    def __init__(self, min_area: float = 0.005, width: int = 320) -> None:
        self.min_area = min_area
        self.width = width

    def _prep(self, frame: np.ndarray) -> np.ndarray:
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (self.width, max(1, int(h * self.width / w))))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
        return cv2.GaussianBlur(gray, (7, 7), 0)

    def detect(self, frames: list[np.ndarray]) -> list[Detection]:
        if len(frames) < 2:
            return []
        prepped = [self._prep(f) for f in frames]
        h, w = prepped[0].shape
        acc = np.zeros((h, w), np.uint8)
        for a, b in zip(prepped, prepped[1:]):
            diff = cv2.absdiff(a, b)
            _, th = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)
            acc = cv2.bitwise_or(acc, th)
        acc = cv2.dilate(acc, None, iterations=2)
        contours, _ = cv2.findContours(acc, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        out = []
        for c in contours:
            x, y, bw, bh = cv2.boundingRect(c)
            area = (bw * bh) / (w * h)
            if area >= self.min_area:
                out.append(Detection("motion", min(1.0, area * 10), (x / w, y / h, bw / w, bh / h)))
        return out

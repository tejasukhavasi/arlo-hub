"""Runs the detectors over a recorded clip (or snapshot) and returns detections."""
from __future__ import annotations

import logging
from pathlib import Path

import cv2
import numpy as np

from ..config import CameraConfig, DetectionConfig
from ..models import Detection
from .motion import MotionDetector
from .zones import assign_zones

log = logging.getLogger(__name__)


def sample_frames(path: str | Path, n: int = 8) -> list[np.ndarray]:
    path = str(path)
    if path.lower().endswith((".jpg", ".jpeg", ".png")):
        img = cv2.imread(path)
        return [img] if img is not None else []
    cap = cv2.VideoCapture(path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    frames: list[np.ndarray] = []
    if total > 0:
        for i in np.linspace(0, total - 1, num=min(n, total)).astype(int):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(i))
            ok, f = cap.read()
            if ok:
                frames.append(f)
    else:  # stream without a frame count: read sequentially, keep every k-th
        all_frames = []
        while len(all_frames) < 600:
            ok, f = cap.read()
            if not ok:
                break
            all_frames.append(f)
        if all_frames:
            idx = np.linspace(0, len(all_frames) - 1, num=min(n, len(all_frames))).astype(int)
            frames = [all_frames[i] for i in idx]
    cap.release()
    return frames


class Analyzer:
    def __init__(self, cfg: DetectionConfig) -> None:
        self.cfg = cfg
        self.motion = MotionDetector(cfg.motion_min_area) if cfg.motion_enabled else None
        self.objects = None
        if cfg.objects_enabled:
            if Path(cfg.objects_model).exists():
                from .objects import ObjectDetector
                self.objects = ObjectDetector(cfg.objects_model, cfg.objects_min_confidence,
                                              cfg.objects_labels)
            else:
                log.warning("object detection enabled but model %s not found; skipping",
                            cfg.objects_model)

    def analyze(self, media: str | Path, cam_cfg: CameraConfig) -> list[Detection]:
        frames = sample_frames(media, self.cfg.sample_frames)
        if not frames:
            log.warning("no frames decoded from %s", media)
            return []
        dets: list[Detection] = []
        if self.motion:
            motion = self.motion.detect(frames)
            if motion:  # one box covering the whole area where something moved
                x0 = min(d.box[0] for d in motion); y0 = min(d.box[1] for d in motion)
                x1 = max(d.box[0] + d.box[2] for d in motion)
                y1 = max(d.box[1] + d.box[3] for d in motion)
                dets.append(Detection("motion", max(d.confidence for d in motion),
                                      (x0, y0, x1 - x0, y1 - y0)))
        if self.objects:
            dets.extend(self.objects.detect(frames))
        return assign_zones(dets, cam_cfg.zones)

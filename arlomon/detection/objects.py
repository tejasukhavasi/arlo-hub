"""Object detection with a YOLOv8/YOLO11-style ONNX model (COCO classes).

Export a model once on any machine with ultralytics installed:
    yolo export model=yolov8n.pt format=onnx imgsz=640
and put the .onnx file at the path in config (detection.objects_model).

onnxruntime picks the best available backend; on an Intel mini PC you can
install onnxruntime-openvino for GPU acceleration.
"""
from __future__ import annotations

import logging
from pathlib import Path

import cv2
import numpy as np

from ..models import Detection

log = logging.getLogger(__name__)

COCO = ("person bicycle car motorcycle airplane bus train truck boat traffic_light fire_hydrant "
        "stop_sign parking_meter bench bird cat dog horse sheep cow elephant bear zebra giraffe "
        "backpack umbrella handbag tie suitcase frisbee skis snowboard sports_ball kite "
        "baseball_bat baseball_glove skateboard surfboard tennis_racket bottle wine_glass cup fork "
        "knife spoon bowl banana apple sandwich orange broccoli carrot hot_dog pizza donut cake "
        "chair couch potted_plant bed dining_table toilet tv laptop mouse remote keyboard "
        "cell_phone microwave oven toaster sink refrigerator book clock vase scissors teddy_bear "
        "hair_drier toothbrush").split()


def letterbox(img: np.ndarray, size: int = 640) -> tuple[np.ndarray, float, tuple[int, int]]:
    h, w = img.shape[:2]
    r = min(size / h, size / w)
    nh, nw = int(round(h * r)), int(round(w * r))
    resized = cv2.resize(img, (nw, nh))
    top, left = (size - nh) // 2, (size - nw) // 2
    canvas = np.full((size, size, 3), 114, np.uint8)
    canvas[top:top + nh, left:left + nw] = resized
    return canvas, r, (left, top)


def postprocess(output: np.ndarray, scale: float, pad: tuple[int, int], orig_wh: tuple[int, int],
                min_conf: float, keep: set[str], iou: float = 0.45) -> list[Detection]:
    """output: (1, 4+num_classes, N) as produced by ultralytics ONNX export."""
    pred = output[0].T                       # (N, 4+C)
    scores = pred[:, 4:]
    cls = scores.argmax(1)
    conf = scores[np.arange(len(cls)), cls]
    mask = conf >= min_conf
    pred, cls, conf = pred[mask], cls[mask], conf[mask]
    if not len(pred):
        return []
    W, H = orig_wh
    boxes = []
    for cx, cy, bw, bh in pred[:, :4]:
        x = (cx - bw / 2 - pad[0]) / scale
        y = (cy - bh / 2 - pad[1]) / scale
        boxes.append([float(x), float(y), float(bw / scale), float(bh / scale)])
    idx = cv2.dnn.NMSBoxes(boxes, conf.astype(float).tolist(), min_conf, iou)
    out = []
    for i in np.array(idx).flatten():
        label = COCO[cls[i]] if cls[i] < len(COCO) else str(cls[i])
        if keep and label not in keep:
            continue
        x, y, bw, bh = boxes[i]
        x0, y0 = max(0.0, x / W), max(0.0, y / H)
        out.append(Detection(label, float(conf[i]),
                             (x0, y0, min(1 - x0, bw / W), min(1 - y0, bh / H))))
    return out


class ObjectDetector:
    def __init__(self, model_path: str | Path, min_conf: float = 0.5,
                 labels: list[str] | None = None, size: int = 640) -> None:
        import onnxruntime as ort  # imported lazily: optional dependency
        self.session = ort.InferenceSession(str(model_path), providers=ort.get_available_providers())
        self.input_name = self.session.get_inputs()[0].name
        self.min_conf, self.size = min_conf, size
        self.keep = set(labels or [])
        log.info("object detector loaded %s (%s)", model_path, self.session.get_providers()[0])

    def detect_frame(self, frame: np.ndarray) -> list[Detection]:
        img, r, pad = letterbox(frame, self.size)
        blob = img[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        out = self.session.run(None, {self.input_name: blob})[0]
        h, w = frame.shape[:2]
        return postprocess(out, r, pad, (w, h), self.min_conf, self.keep)

    def detect(self, frames: list[np.ndarray]) -> list[Detection]:
        """Run on each frame; keep the best detection per label (enough for alerting)."""
        best: dict[str, Detection] = {}
        for f in frames:
            for d in self.detect_frame(f):
                if d.label not in best or d.confidence > best[d.label].confidence:
                    best[d.label] = d
        return list(best.values())

"""YOLO26 detection + ByteTrack tracking (Ultralytics), running the exported ONNX model."""

from __future__ import annotations

import logging
import time

import cv2
import numpy as np

from .events import Detection

log = logging.getLogger(__name__)


class Detector:
    def __init__(self, model_path: str, imgsz: int = 640) -> None:
        from ultralytics import YOLO

        self.imgsz = imgsz
        self.model = YOLO(model_path, task="detect")
        # Warm up once so the ONNX session is created and class names are loaded from metadata.
        self.model.predict(np.zeros((imgsz, imgsz, 3), np.uint8), imgsz=imgsz, verbose=False)
        names = self.model.names
        self.names: dict[int, str] = dict(names) if isinstance(names, dict) else dict(enumerate(names))
        self._ids = {v: k for k, v in self.names.items()}
        self.last_infer_ms = 0.0
        log.info("Loaded %s (%d classes)", model_path, len(self.names))

    @property
    def available_classes(self) -> list[str]:
        return [self.names[i] for i in sorted(self.names)]

    def track(self, frame: np.ndarray, classes: list[str], conf: float) -> list[Detection]:
        ids = [self._ids[c] for c in classes if c in self._ids]
        if not ids:
            return []
        t0 = time.perf_counter()
        results = self.model.track(
            frame,
            imgsz=self.imgsz,
            conf=conf,
            classes=ids,
            persist=True,
            tracker="bytetrack.yaml",
            verbose=False,
        )
        self.last_infer_ms = (time.perf_counter() - t0) * 1000
        boxes = results[0].boxes
        if boxes is None or len(boxes) == 0:
            return []
        xyxy = boxes.xyxy.cpu().numpy()
        confs = boxes.conf.cpu().numpy()
        cls_ids = boxes.cls.cpu().numpy().astype(int)
        track_ids = boxes.id.cpu().numpy().astype(int) if boxes.id is not None else [None] * len(boxes)
        return [
            Detection(
                cls=self.names[int(c)],
                conf=float(p),
                bbox=(float(b[0]), float(b[1]), float(b[2]), float(b[3])),
                track_id=None if t is None else int(t),
            )
            for b, p, c, t in zip(xyxy, confs, cls_ids, track_ids, strict=True)
        ]


def annotate(
    frame: np.ndarray,
    detections: list[Detection],
    *,
    capture_ts: float | None = None,
    status: str = "",
) -> np.ndarray:
    """Draw boxes, labels, the capture timestamp (for latency measurement) and a status line."""
    out = frame.copy()
    for d in detections:
        x1, y1, x2, y2 = (int(v) for v in d.bbox)
        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 255), 2)
        label = f"{d.cls} {d.conf:.2f}" + (f" #{d.track_id}" if d.track_id is not None else "")
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        cv2.rectangle(out, (x1, max(0, y1 - th - 6)), (x1 + tw + 4, y1), (0, 0, 255), -1)
        cv2.putText(out, label, (x1 + 2, y1 - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
    lines = []
    if capture_ts is not None:
        ms = int((capture_ts % 1) * 1000)
        lines.append(time.strftime("%H:%M:%S", time.localtime(capture_ts)) + f".{ms:03d}")
    if status:
        lines.append(status)
    for i, text in enumerate(lines):
        y = 22 + i * 22
        cv2.putText(out, text, (8, y), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 3)
        cv2.putText(out, text, (8, y), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 1)
    return out

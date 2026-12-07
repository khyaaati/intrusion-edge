"""Benchmark detection + tracking speed of exported YOLO models on this Pi.

Usage: python scripts/bench_model.py IMAGE [MODEL ...]   (env ROTATION, default 180)
Prints median/p95 latency per frame and the detections found, using the same Detector class the
service uses (YOLO .track with ByteTrack), on the image rotated like the live camera.
"""

from __future__ import annotations

import os
import statistics
import sys
import time
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from edge.camera import rotate  # noqa: E402
from edge.detector import Detector, annotate  # noqa: E402


def main() -> None:
    image = sys.argv[1]
    models = sys.argv[2:] or [f"models/yolo26n_{s}{ext}" for ext in (".onnx", "_ncnn_model") for s in (320, 416, 640)]
    frame = cv2.imread(image)
    frame = cv2.resize(frame, (640, 480))
    frame = rotate(frame, int(os.environ.get("ROTATION", "180")))
    for model in models:
        size = int(next((t for t in Path(model).stem.split("_") if t.isdigit()), 640))
        det = Detector(model, size)
        times = []
        for _ in range(30):
            t0 = time.perf_counter()
            dets = det.track(frame, ["person"], 0.25)
            times.append((time.perf_counter() - t0) * 1000)
        times = sorted(times[5:])  # drop warm-up
        p95 = times[int(len(times) * 0.95) - 1]
        print(
            f"{model}: median {statistics.median(times):.1f} ms, p95 {p95:.1f} ms, "
            f"~{1000 / statistics.median(times):.1f} FPS, detections: "
            f"{[(d.cls, round(d.conf, 2), d.track_id) for d in dets]}"
        )
        out = Path(image).with_name(Path(model).stem + "_annotated.jpg")
        cv2.imwrite(str(out), annotate(frame, dets, capture_ts=time.time(), status="bench"))


if __name__ == "__main__":
    main()

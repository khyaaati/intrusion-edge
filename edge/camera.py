"""Frame sources: the Pi CSI camera via Picamera2, or any V4L2/USB webcam via OpenCV."""

from __future__ import annotations

import logging
import time

import cv2
import numpy as np

from .config import CameraSettings

log = logging.getLogger(__name__)

_ROTATE = {
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}


def rotate(frame: np.ndarray, degrees: int) -> np.ndarray:
    code = _ROTATE.get(degrees % 360)
    return frame if code is None else cv2.rotate(frame, code)


class FrameSource:
    def start(self) -> None: ...

    def read(self) -> tuple[float, np.ndarray]:
        """Return ``(capture_ts_epoch_seconds, BGR frame)``."""
        raise NotImplementedError

    def stop(self) -> None: ...


class Picamera2Source(FrameSource):
    def __init__(self, cfg: CameraSettings) -> None:
        from picamera2 import Picamera2  # imported lazily: only exists on the Pi

        self._cam = Picamera2(cfg.index)
        frame_us = int(1_000_000 / cfg.fps)
        # libcamera "RGB888" is laid out B,G,R in memory, i.e. what OpenCV calls BGR.
        self._config = self._cam.create_video_configuration(
            main={"size": (cfg.width, cfg.height), "format": "RGB888"},
            controls={"FrameDurationLimits": (frame_us, frame_us)},
            buffer_count=4,
        )

    def start(self) -> None:
        self._cam.configure(self._config)
        self._cam.start()
        log.info("Picamera2 started: %s", self._config["main"])

    def read(self) -> tuple[float, np.ndarray]:
        frame = self._cam.capture_array("main")
        return time.time(), frame

    def stop(self) -> None:
        self._cam.stop()
        self._cam.close()


class OpenCVSource(FrameSource):
    def __init__(self, cfg: CameraSettings) -> None:
        self._cfg = cfg
        self._cap: cv2.VideoCapture | None = None

    def start(self) -> None:
        cap = cv2.VideoCapture(self._cfg.index, cv2.CAP_V4L2)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._cfg.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._cfg.height)
        cap.set(cv2.CAP_PROP_FPS, self._cfg.fps)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        if not cap.isOpened():
            raise RuntimeError(f"Cannot open /dev/video{self._cfg.index}")
        self._cap = cap
        log.info("OpenCV camera /dev/video%d started", self._cfg.index)

    def read(self) -> tuple[float, np.ndarray]:
        assert self._cap is not None
        ok, frame = self._cap.read()
        if not ok:
            raise RuntimeError("Camera read failed")
        return time.time(), frame

    def stop(self) -> None:
        if self._cap is not None:
            self._cap.release()


def open_source(cfg: CameraSettings) -> FrameSource:
    if cfg.source == "picamera2":
        return Picamera2Source(cfg)
    if cfg.source == "opencv":
        return OpenCVSource(cfg)
    raise ValueError(f"Unknown camera source {cfg.source!r}")

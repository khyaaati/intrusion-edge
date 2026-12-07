"""Frame sources: the Pi CSI camera via rpicam-vid or Picamera2, or any V4L2/USB webcam via OpenCV."""

from __future__ import annotations

import logging
import shutil
import subprocess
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


class RpicamSource(FrameSource):
    """Reads raw I420 frames from ``rpicam-vid`` (Raspberry Pi's own camera app) over a pipe.

    Needs nothing beyond rpicam-apps/libcamera, which makes it the most robust choice on Ubuntu, where
    Picamera2's DRM preview dependency (pykms) is not packaged for every Python version.
    """

    def __init__(self, cfg: CameraSettings) -> None:
        self._cfg = cfg
        self._proc: subprocess.Popen | None = None
        self._frame_bytes = cfg.width * cfg.height * 3 // 2

    def start(self) -> None:
        exe = shutil.which("rpicam-vid")
        if exe is None:
            raise RuntimeError("rpicam-vid not found (build rpicam-apps)")
        cmd = [
            exe, "--camera", str(self._cfg.index), "-t", "0", "-n", "--codec", "yuv420",
            "--width", str(self._cfg.width), "--height", str(self._cfg.height),
            "--framerate", str(self._cfg.fps), "--flush", "-o", "-",
        ]  # fmt: skip
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=self._frame_bytes)
        log.info("rpicam-vid started: %dx%d @ %d fps", self._cfg.width, self._cfg.height, self._cfg.fps)

    def read(self) -> tuple[float, np.ndarray]:
        assert self._proc is not None and self._proc.stdout is not None
        buf = bytearray(self._frame_bytes)
        view, got = memoryview(buf), 0
        while got < self._frame_bytes:
            n = self._proc.stdout.readinto(view[got:])
            if not n:
                raise RuntimeError(f"rpicam-vid exited (code {self._proc.poll()})")
            got += n
        ts = time.time()
        yuv = np.frombuffer(buf, np.uint8).reshape(self._cfg.height * 3 // 2, self._cfg.width)
        return ts, cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()


def open_source(cfg: CameraSettings) -> FrameSource:
    if cfg.source == "rpicam":
        return RpicamSource(cfg)
    if cfg.source == "picamera2":
        return Picamera2Source(cfg)
    if cfg.source == "opencv":
        return OpenCVSource(cfg)
    raise ValueError(f"Unknown camera source {cfg.source!r}")

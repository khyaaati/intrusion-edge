"""Live video channel (separate from the detection/event channel).

Two interchangeable sinks are implemented so their latency can be benchmarked:

* ``WebSocketStreamer`` - annotated frames as JPEG over a WebSocket to the FastAPI backend, which
  fans them out to browsers. Binary message = 8-byte big-endian capture time (ms since epoch) + JPEG.
* ``RtspStreamer``      - annotated frames piped into ffmpeg (libx264 ultrafast/zerolatency) and
  pushed over RTSP/TCP to a MediaMTX server, which serves WebRTC (WHEP) to browsers.

Both keep only the newest frame (``LatestFrame``): when the uplink is slow, old frames are
dropped instead of queueing, so latency and memory stay bounded.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import struct
import subprocess
import threading
import time

import cv2
import numpy as np

log = logging.getLogger(__name__)

try:
    import simplejpeg
except ImportError:  # pragma: no cover - optional speed-up
    simplejpeg = None


def encode_jpeg(frame: np.ndarray, quality: int) -> bytes:
    if simplejpeg is not None:
        return simplejpeg.encode_jpeg(np.ascontiguousarray(frame), quality=quality, colorspace="BGR")
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("JPEG encode failed")
    return buf.tobytes()


class LatestFrame:
    """Single-slot mailbox: writers overwrite, readers wait for something newer."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._frame: np.ndarray | None = None
        self._ts = 0.0
        self._seq = 0

    def put(self, ts: float, frame: np.ndarray) -> None:
        with self._cond:
            self._frame, self._ts = frame, ts
            self._seq += 1
            self._cond.notify_all()

    def wait_newer(self, seq: int, timeout: float = 1.0) -> tuple[int, float, np.ndarray | None]:
        with self._cond:
            self._cond.wait_for(lambda: self._seq != seq, timeout=timeout)
            return self._seq, self._ts, self._frame


class StreamStats:
    def __init__(self) -> None:
        self.frames_sent = 0
        self.bytes_sent = 0
        self.connected = False
        self.viewers = 0
        self._t0 = time.monotonic()

    def snapshot(self) -> dict[str, float | int | bool]:
        dt = max(1e-6, time.monotonic() - self._t0)
        out = {
            "connected": self.connected,
            "viewers": self.viewers,
            "fps": round(self.frames_sent / dt, 1),
            "kbps": round(self.bytes_sent * 8 / dt / 1000, 1),
        }
        self.frames_sent = self.bytes_sent = 0
        self._t0 = time.monotonic()
        return out


class WebSocketStreamer(threading.Thread):
    def __init__(self, url: str, token: str, frames: LatestFrame, get_cfg) -> None:
        super().__init__(name="ws-stream", daemon=True)
        self.url, self.token, self.frames, self.get_cfg = url, token, frames, get_cfg
        self.stats = StreamStats()
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        asyncio.run(self._main())

    async def _main(self) -> None:
        from websockets.asyncio.client import connect

        backoff = 1.0
        while not self._stop.is_set():
            cfg = self.get_cfg()
            if not cfg.stream_enabled or cfg.stream_transport != "ws":
                self.stats.connected = False
                await asyncio.sleep(1.0)
                continue
            try:
                async with connect(
                    self.url,
                    additional_headers={"Authorization": f"Bearer {self.token}"},
                    max_size=2**20,
                    ping_interval=20,
                    open_timeout=10,
                ) as ws:
                    log.info("Stream WebSocket connected: %s", self.url)
                    self.stats.connected, backoff = True, 1.0
                    await asyncio.gather(self._sender(ws), self._receiver(ws))
            except Exception as exc:  # noqa: BLE001 - reconnect on any failure
                log.warning("Stream WebSocket error: %s (retry in %.0fs)", exc, backoff)
            self.stats.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _receiver(self, ws) -> None:
        # The backend tells us how many browsers are watching, so we can idle when nobody is.
        async for msg in ws:
            if isinstance(msg, str):
                try:
                    self.stats.viewers = int(json.loads(msg).get("viewers", 0))
                except ValueError, AttributeError:
                    pass

    async def _sender(self, ws) -> None:
        seq, last_sent = 0, 0.0
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            cfg = self.get_cfg()
            if not cfg.stream_enabled or cfg.stream_transport != "ws":
                await ws.close()
                return
            if self.stats.viewers == 0:
                await asyncio.sleep(0.2)
                continue
            # Rate-limit BEFORE taking a frame, so the frame we send is the freshest one available
            # (sleeping after taking it would add up to 1/fps of staleness to every frame).
            wait = 1.0 / cfg.stream_fps - (time.monotonic() - last_sent)
            if wait > 0:
                await asyncio.sleep(wait)
            seq, ts, frame = await loop.run_in_executor(None, self.frames.wait_newer, seq, 1.0)
            if frame is None:
                continue
            jpeg = await loop.run_in_executor(None, encode_jpeg, frame, cfg.stream_quality)
            await ws.send(struct.pack(">Q", int(ts * 1000)) + jpeg)
            last_sent = time.monotonic()
            self.stats.frames_sent += 1
            self.stats.bytes_sent += len(jpeg) + 8


class RtspStreamer(threading.Thread):
    """Pipes BGR frames to ffmpeg, which encodes H.264 and publishes to MediaMTX over RTSP/TCP."""

    def __init__(self, url: str, frames: LatestFrame, get_cfg) -> None:
        super().__init__(name="rtsp-stream", daemon=True)
        self.url, self.frames, self.get_cfg = url, frames, get_cfg
        self.stats = StreamStats()
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._size: tuple[int, int] | None = None
        self._fps = 0.0

    def stop(self) -> None:
        self._stop.set()
        self._kill()

    def _kill(self) -> None:
        if self._proc is not None:
            try:
                self._proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass
            self._proc.terminate()
            self._proc = None
        self.stats.connected = False

    def _spawn(self, w: int, h: int, fps: float) -> None:
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg not installed")
        gop = max(1, int(fps))  # one keyframe per second: fast join, small bursts
        cmd = [
            "ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p", "-g", str(gop), "-bf", "0", "-b:v", "1500k",
            "-f", "rtsp", "-rtsp_transport", "tcp", self.url,
        ]  # fmt: skip
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        self._size, self._fps = (w, h), fps
        self.stats.connected = True
        log.info("ffmpeg -> %s started (%dx%d @ %.0f fps)", re.sub(r"//[^@/]*@", "//***@", self.url), w, h, fps)

    def run(self) -> None:
        seq, last_sent = 0, 0.0
        while not self._stop.is_set():
            cfg = self.get_cfg()
            if not cfg.stream_enabled or cfg.stream_transport != "rtsp" or not self.url:
                self._kill()
                time.sleep(1.0)
                continue
            wait = 1.0 / cfg.stream_fps - (time.monotonic() - last_sent)
            if wait > 0:  # rate-limit before taking the frame so it is the freshest one
                time.sleep(wait)
            seq, _ts, frame = self.frames.wait_newer(seq, 1.0)
            if frame is None:
                continue
            h, w = frame.shape[:2]
            dead = self._proc is None or self._proc.poll() is not None
            if dead or self._size != (w, h) or self._fps != cfg.stream_fps:
                self._kill()
                try:
                    self._spawn(w, h, cfg.stream_fps)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Cannot start ffmpeg: %s", exc)
                    time.sleep(5)
                    continue
            try:
                data = np.ascontiguousarray(frame).tobytes()
                self._proc.stdin.write(data)
                self.stats.frames_sent += 1
                self.stats.bytes_sent += len(data) // 50  # rough H.264 size estimate (~50:1)
            except (BrokenPipeError, OSError) as exc:
                log.warning("ffmpeg pipe closed: %s", exc)
                self._kill()
                time.sleep(2)
            last_sent = time.monotonic()

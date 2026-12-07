"""Edge service main loop.

One capture and one inference per frame, fanned out to two independent channels:

    camera -> rotate -> YOLO26 (+ByteTrack) -> EventManager -> MQTT/IoT Core   (detection channel)
                                   \\-> annotate -> LatestFrame -> WS or RTSP     (video channel)

The Device Shadow listener updates the RuntimeConfig at any time (classes, thresholds, stream...).
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
import time
from typing import Any

from . import timecode
from .camera import open_source, rotate
from .config import RuntimeConfigStore, Settings, load_settings
from .detector import Detector, annotate
from .events import EventManager
from .snapshot import SnapshotUploader
from .stream import LatestFrame, RtspStreamer, WebSocketStreamer

log = logging.getLogger("edge")

STATS_INTERVAL_S = 30.0


def _cpu_temp_c() -> float | None:
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read()) / 1000, 1)
    except OSError:
        return None


def _rss_mb() -> float | None:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return None


class EdgeApp:
    def __init__(self, settings: Settings, *, use_iot: bool = True) -> None:
        self.settings = settings
        self.store = RuntimeConfigStore()
        self.detector = Detector(settings.model_path, settings.imgsz)
        self.store.available_classes = self.detector.available_classes
        self.events = EventManager(settings.device_id)
        self.frames = LatestFrame()
        self.snapshots = SnapshotUploader(settings.backend_url, settings.device_id, settings.device_token)
        self._stop = threading.Event()
        self._sent_available = False
        self._last_rejected: dict[str, str] = {}

        self.iot = None
        if use_iot and settings.iot_endpoint:
            from .iot import IoTClient

            self.iot = IoTClient(settings, on_desired=self._on_desired)

        self.ws = (
            WebSocketStreamer(settings.ws_ingest_url, settings.device_token, self.frames, self.store.get)
            if settings.backend_url
            else None
        )
        self.rtsp = RtspStreamer(settings.rtsp_url, self.frames, self.store.get) if settings.rtsp_url else None

    # -- remote configuration -----------------------------------------------------------------

    def _on_desired(self, patch: dict[str, Any]) -> None:
        accepted, rejected = self.store.apply(patch)
        if accepted:
            log.info("Applied remote config: %s", accepted)
        if rejected:
            log.warning("Rejected remote config: %s", rejected)
        self._report_config(rejected)

    def _report_config(self, rejected: dict[str, str] | None = None) -> None:
        if self.iot is None:
            return
        reported: dict[str, Any] = self.store.as_dict()
        # null deletes the key from the shadow, so errors disappear once fixed
        reported["config_errors"] = rejected or None
        if not self._sent_available:
            reported["available_classes"] = self.detector.available_classes
            self._sent_available = True
        self.iot.report(reported)

    # -- main loop ----------------------------------------------------------------------------

    def stop(self, *_: Any) -> None:
        self._stop.set()

    def run(self, max_frames: int | None = None) -> None:
        if self.iot is not None:
            self.iot.connect()
            self._report_config()
        for t in (self.ws, self.rtsp):
            if t is not None:
                t.start()

        source = open_source(self.settings.camera)
        source.start()
        frames, t_stats = 0, time.monotonic()
        infer_ms_sum, armed_prev = 0.0, True
        try:
            while not self._stop.is_set():
                ts, frame = source.read()
                cfg = self.store.get()
                frame = rotate(frame, cfg.rotation)

                detections = []
                if cfg.enabled:
                    detections = self.detector.track(frame, cfg.classes, cfg.conf_threshold)
                    infer_ms_sum += self.detector.last_infer_ms
                    messages = self.events.process(
                        ts, detections, cfg.classes, cfg.conf_threshold,
                        cfg.event_timeout_s, cfg.update_interval_s,
                    )  # fmt: skip
                elif armed_prev:
                    messages = self.events.close_all(ts)  # just disarmed
                else:
                    messages = []
                armed_prev = cfg.enabled

                needs_annotation = cfg.stream_enabled or any(m["type"] == "event_start" for m in messages)
                annotated = None
                if needs_annotation:
                    status = ("ARMED " + ",".join(cfg.classes)) if cfg.enabled else "DISARMED"
                    annotated = annotate(
                        frame, detections,
                        capture_ts=ts if cfg.overlay_timestamp else None, status=status,
                    )  # fmt: skip
                    if cfg.overlay_timecode:
                        timecode.draw(annotated, ts)

                for msg in messages:
                    if msg["type"] == "event_start" and annotated is not None:
                        self.snapshots.submit(msg["event_id"], annotated)
                    self._publish(msg)

                if cfg.stream_enabled and annotated is not None:
                    self.frames.put(ts, annotated)

                frames += 1
                if max_frames is not None and frames >= max_frames:
                    break
                now = time.monotonic()
                if now - t_stats >= STATS_INTERVAL_S:
                    self._report_stats(frames, now - t_stats, infer_ms_sum)
                    frames, t_stats, infer_ms_sum = 0, now, 0.0
        finally:
            for msg in self.events.close_all(time.time()):
                self._publish(msg)
            source.stop()
            for t in (self.ws, self.rtsp):
                if t is not None:
                    t.stop()
            self.snapshots.shutdown()
            if self.iot is not None:
                time.sleep(1)  # let the final QoS1 publishes flush
                self.iot.disconnect()

    def _publish(self, msg: dict[str, Any]) -> None:
        if self.iot is not None:
            self.iot.publish_event(msg)
        else:
            log.info("(offline) %s", msg)

    def _report_stats(self, frames: int, dt: float, infer_ms_sum: float) -> None:
        stream = None
        cfg = self.store.get()
        if cfg.stream_transport == "ws" and self.ws is not None:
            stream = self.ws.stats.snapshot()
        elif cfg.stream_transport == "rtsp" and self.rtsp is not None:
            stream = self.rtsp.stats.snapshot()
        stats = {
            "loop_fps": round(frames / dt, 1),
            "infer_ms": round(infer_ms_sum / frames, 1) if frames else None,
            "cpu_temp_c": _cpu_temp_c(),
            "rss_mb": _rss_mb(),
            "load1": round(os.getloadavg()[0], 2),
            "open_events": self.events.open_classes,
            "stream": stream,
            "ts": int(time.time()),
        }
        log.info("stats %s", stats)
        if self.iot is not None:
            self.iot.report({"stats": stats})


def main() -> None:
    parser = argparse.ArgumentParser(description="Raspberry Pi intrusion detection edge service")
    parser.add_argument("--config", help="settings JSON (default: config.local.json or $EDGE_CONFIG)")
    parser.add_argument("--no-iot", action="store_true", help="run without AWS IoT (log events locally)")
    parser.add_argument("--frames", type=int, help="stop after N frames (testing)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = EdgeApp(load_settings(args.config), use_iot=not args.no_iot)
    signal.signal(signal.SIGTERM, app.stop)
    signal.signal(signal.SIGINT, app.stop)
    app.run(max_frames=args.frames)


if __name__ == "__main__":
    main()

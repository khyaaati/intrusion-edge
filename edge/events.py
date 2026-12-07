"""Turns per-frame tracked detections into intrusion *events*.

A person standing in front of the camera for a minute produces ~900 frame-level detections. The
cloud must see that as ONE intrusion (one database row, one email), so this module groups
detections into events per watched class:

* ``event_start``  - first frame a watched class is seen (no open event for that class)
* ``event_update`` - throttled heartbeat while the class keeps being seen (no email)
* ``event_end``    - the class has not been seen for ``event_timeout_s``

Grouping by class (not by tracker ID) means tracker ID switches, brief occlusions and a person
stepping out and back in within the timeout all stay in the same event. Distinct track IDs are
still counted so the UI can show "2 people".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Detection:
    cls: str
    conf: float
    bbox: tuple[float, float, float, float]  # x1, y1, x2, y2 in pixels
    track_id: int | None = None


@dataclass
class _OpenEvent:
    event_id: str
    cls: str
    first_seen: float
    last_seen: float
    max_conf: float
    best_bbox: tuple[float, float, float, float]
    frames: int = 0
    track_ids: set[int] = field(default_factory=set)
    current_count: int = 0
    last_update_sent: float = 0.0


def make_event_id(device_id: str, cls: str, first_seen: float) -> str:
    """Time-first ID (13-digit epoch ms) so events sort chronologically within a device.

    The device is the DynamoDB partition key, so the ID only needs to be unique per device.
    """
    return f"{int(first_seen * 1000):013d}-{cls.replace(' ', '_')}"


def snapshot_key(device_id: str, event_id: str) -> str:
    """S3 key used for an event's snapshot (the backend uses the same convention)."""
    return f"snapshots/{device_id}/{event_id}.jpg"


class EventManager:
    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self._open: dict[str, _OpenEvent] = {}

    @property
    def open_classes(self) -> list[str]:
        return sorted(self._open)

    def process(
        self,
        ts: float,
        detections: list[Detection],
        watched: list[str] | set[str],
        conf_threshold: float,
        event_timeout_s: float,
        update_interval_s: float,
    ) -> list[dict[str, Any]]:
        """Feed one frame's detections; returns the messages to publish (possibly empty)."""
        watched = set(watched)
        messages: list[dict[str, Any]] = []

        by_class: dict[str, list[Detection]] = {}
        for det in detections:
            if det.cls in watched and det.conf >= conf_threshold:
                by_class.setdefault(det.cls, []).append(det)

        for cls, dets in by_class.items():
            best = max(dets, key=lambda d: d.conf)
            ev = self._open.get(cls)
            if ev is None:
                ev = _OpenEvent(
                    event_id=make_event_id(self.device_id, cls, ts),
                    cls=cls,
                    first_seen=ts,
                    last_seen=ts,
                    max_conf=best.conf,
                    best_bbox=best.bbox,
                    last_update_sent=ts,
                )
                self._open[cls] = ev
                self._absorb(ev, ts, dets, best)
                messages.append(self._message("event_start", ev, ts, best))
                continue
            self._absorb(ev, ts, dets, best)
            if ts - ev.last_update_sent >= update_interval_s:
                ev.last_update_sent = ts
                messages.append(self._message("event_update", ev, ts, best))

        # Close events whose class was not seen for the timeout, or is no longer watched.
        for cls in list(self._open):
            ev = self._open[cls]
            if cls not in by_class:
                ev.current_count = 0
            if cls not in watched or ts - ev.last_seen >= event_timeout_s:
                messages.append(self._message("event_end", ev, ts, None))
                del self._open[cls]
        return messages

    def close_all(self, ts: float) -> list[dict[str, Any]]:
        """End every open event (e.g. the device was disarmed or is shutting down)."""
        messages = [self._message("event_end", ev, ts, None) for ev in self._open.values()]
        self._open.clear()
        return messages

    @staticmethod
    def _absorb(ev: _OpenEvent, ts: float, dets: list[Detection], best: Detection) -> None:
        ev.last_seen = ts
        ev.frames += 1
        ev.current_count = len(dets)
        ev.track_ids.update(d.track_id for d in dets if d.track_id is not None)
        if best.conf > ev.max_conf:
            ev.max_conf = best.conf
            ev.best_bbox = best.bbox

    def _message(self, kind: str, ev: _OpenEvent, ts: float, best: Detection | None) -> dict[str, Any]:
        msg: dict[str, Any] = {
            "type": kind,
            "event_id": ev.event_id,
            "device_id": self.device_id,
            "class": ev.cls,
            "ts": round(ts, 3),
            "first_seen": round(ev.first_seen, 3),
            "last_seen": round(ev.last_seen, 3),
            "max_conf": round(ev.max_conf, 3),
            "frames": ev.frames,
            "distinct_tracks": len(ev.track_ids),
            "current_count": ev.current_count,
        }
        if best is not None:
            msg["confidence"] = round(best.conf, 3)
            msg["bbox"] = [round(v, 1) for v in best.bbox]
        if kind == "event_start":
            msg["snapshot_key"] = snapshot_key(self.device_id, ev.event_id)
        if kind == "event_end":
            msg["duration_s"] = round(ev.last_seen - ev.first_seen, 3)
        return msg

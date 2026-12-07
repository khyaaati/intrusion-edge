"""Configuration for the edge service.

Two kinds of configuration:

* ``Settings``: static, per-device values loaded once at start-up from a JSON file and/or
  environment variables (IoT endpoint, certificate paths, backend URL, camera hardware).
* ``RuntimeConfig``: values that are controlled remotely from the web application through the
  AWS IoT Device Shadow (``desired`` state) and can change while the service runs.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------------------------
# Static settings
# --------------------------------------------------------------------------------------------


@dataclass
class CameraSettings:
    source: str = "rpicam"  # "rpicam" (CSI camera via rpicam-vid), "picamera2", or "opencv" (USB webcam)
    index: int = 0  # camera index (picamera2 camera number or /dev/videoN for opencv)
    width: int = 640
    height: int = 480
    fps: int = 15


@dataclass
class Settings:
    device_id: str = "rpi5-cam-01"  # also the AWS IoT thing name
    iot_endpoint: str = ""  # xxxxxxxx-ats.iot.<region>.amazonaws.com
    cert_path: str = "certs/device.pem.crt"
    key_path: str = "certs/private.pem.key"
    ca_path: str = "certs/AmazonRootCA1.pem"
    backend_url: str = ""  # https://<backend ECS Express URL>
    device_token: str = ""  # shared secret for /ws/ingest and snapshot presign
    model_path: str = "models/yolo26n_416.onnx"
    imgsz: int = 416
    rtsp_url: str = ""  # rtsp://<mediamtx-host>:8554/<device_id> (benchmark candidate)
    events_topic: str = ""  # defaults to intrusion/<device_id>/events
    camera: CameraSettings = field(default_factory=CameraSettings)

    def __post_init__(self) -> None:
        if not self.events_topic:
            self.events_topic = f"intrusion/{self.device_id}/events"

    @property
    def ws_ingest_url(self) -> str:
        base = self.backend_url.rstrip("/")
        if base.startswith("https://"):
            base = "wss://" + base[len("https://") :]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://") :]
        return f"{base}/ws/ingest/{self.device_id}"


_ENV_MAP = {
    "EDGE_DEVICE_ID": "device_id",
    "EDGE_IOT_ENDPOINT": "iot_endpoint",
    "EDGE_CERT_PATH": "cert_path",
    "EDGE_KEY_PATH": "key_path",
    "EDGE_CA_PATH": "ca_path",
    "EDGE_BACKEND_URL": "backend_url",
    "EDGE_DEVICE_TOKEN": "device_token",
    "EDGE_MODEL_PATH": "model_path",
    "EDGE_RTSP_URL": "rtsp_url",
}


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    """Load settings from a JSON file (optional) and override with EDGE_* environment variables."""
    data: dict[str, Any] = {}
    path = path or os.environ.get("EDGE_CONFIG", "config.local.json")
    if path and Path(path).is_file():
        data = json.loads(Path(path).read_text())
    camera = CameraSettings(**data.pop("camera", {}))
    known = {f.name for f in fields(Settings)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Unknown settings keys: {sorted(unknown)}")
    for env, key in _ENV_MAP.items():
        if os.environ.get(env):
            data[key] = os.environ[env]
    return Settings(camera=camera, **data)


# --------------------------------------------------------------------------------------------
# Remote (shadow-controlled) runtime configuration
# --------------------------------------------------------------------------------------------


@dataclass
class RuntimeConfig:
    enabled: bool = True  # armed / disarmed
    classes: list[str] = field(default_factory=lambda: ["person"])
    conf_threshold: float = 0.5
    event_timeout_s: float = 10.0  # object gone this long -> event_end
    update_interval_s: float = 10.0  # throttle for event_update messages
    cooldown_s: float = 60.0  # email cooldown (enforced in the cloud, reported here)
    stream_enabled: bool = True
    stream_transport: str = "ws"  # "ws" (WebSocket JPEG) or "rtsp" (ffmpeg -> MediaMTX)
    stream_fps: float = 10.0
    stream_quality: int = 70  # JPEG quality for the WebSocket stream
    rotation: int = 180  # 0/90/180/270 degrees clockwise (camera is mounted upside down)
    overlay_timestamp: bool = True  # burn capture time into frames (latency measurement)
    overlay_timecode: bool = False  # machine-readable capture time (stream latency benchmark)


_LIMITS = {
    "conf_threshold": (0.05, 0.95),
    "event_timeout_s": (1.0, 600.0),
    "update_interval_s": (1.0, 600.0),
    "cooldown_s": (0.0, 86400.0),
    "stream_fps": (1.0, 30.0),
    "stream_quality": (10, 95),
}


def validate_patch(
    patch: dict[str, Any], available_classes: list[str] | None = None
) -> tuple[dict[str, Any], dict[str, str]]:
    """Validate a (partial) desired-state patch.

    Returns ``(accepted, rejected)``; ``rejected`` maps key -> reason. Invalid keys are dropped so a
    single bad value from the web UI never stops the device from applying the rest.
    """
    accepted: dict[str, Any] = {}
    rejected: dict[str, str] = {}
    types = {f.name: f.type for f in fields(RuntimeConfig)}
    for key, value in patch.items():
        if key not in types:
            rejected[key] = "unknown key"
            continue
        try:
            if key == "classes":
                if isinstance(value, str):
                    value = [value]
                if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
                    raise ValueError("must be a list of class names")
                # Keep the requested order (only drop blanks/duplicates): the Shadow compares arrays
                # element by element, so a reordered `reported` list would leave a permanent delta.
                value = list(dict.fromkeys(c.strip() for c in value if c.strip()))
                if available_classes is not None:
                    bad = [c for c in value if c not in available_classes]
                    if bad:
                        raise ValueError(f"unknown classes {bad}")
            elif key in ("enabled", "stream_enabled", "overlay_timestamp", "overlay_timecode"):
                if not isinstance(value, bool):
                    raise ValueError("must be true/false")
            elif key == "stream_transport":
                if value not in ("ws", "rtsp"):
                    raise ValueError("must be 'ws' or 'rtsp'")
            elif key == "rotation":
                value = int(value)
                if value not in (0, 90, 180, 270):
                    raise ValueError("must be 0, 90, 180 or 270")
            else:
                lo, hi = _LIMITS[key]
                value = int(value) if key == "stream_quality" else float(value)
                if not lo <= value <= hi:
                    raise ValueError(f"must be between {lo} and {hi}")
        except (TypeError, ValueError) as exc:
            rejected[key] = str(exc)
            continue
        accepted[key] = value
    return accepted, rejected


class RuntimeConfigStore:
    """Thread-safe holder for the current RuntimeConfig."""

    def __init__(self, initial: RuntimeConfig | None = None) -> None:
        self._lock = threading.Lock()
        self._cfg = initial or RuntimeConfig()
        self.available_classes: list[str] | None = None

    def get(self) -> RuntimeConfig:
        with self._lock:
            return RuntimeConfig(**asdict(self._cfg))

    def apply(self, patch: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        accepted, rejected = validate_patch(patch, self.available_classes)
        if accepted:
            with self._lock:
                merged = asdict(self._cfg) | accepted
                self._cfg = RuntimeConfig(**merged)
        return accepted, rejected

    def as_dict(self) -> dict[str, Any]:
        return asdict(self.get())

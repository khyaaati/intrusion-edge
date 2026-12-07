# intrusion-edge

Edge service for a camera-based intrusion detection system on a **Raspberry Pi 5** (IFT final project).
The cloud side (backend, dashboard, infrastructure, CI/CD) is in [intrusion-cloud](https://github.com/khyaaati/intrusion-cloud).

The service captures video from the Pi camera and runs **Ultralytics YOLO26n (ONNX) with ByteTrack**. It turns detections
into intrusion *events*, not alerts for every frame, and publishes them to **AWS IoT Core over MQTT with mutual TLS**. Its
settings follow the **AWS IoT Device Shadow**, so the dashboard reconfigures the device remotely. Annotated live video is
streamed to the cloud on a **separate WebSocket channel**.

## How it works

```mermaid
flowchart LR
  cam["OV5647 camera<br/>rpicam-vid, 640x480"] --> rot["rotate 180°"] --> det["YOLO26n ONNX 416 px<br/>+ ByteTrack"]
  det --> ev["EventManager<br/>start / update / end"]
  ev -- "MQTT QoS 1, mTLS" --> iot["AWS IoT Core"]
  ev -- "presigned PUT" --> s3["S3 snapshot"]
  det --> ann["annotate"] --> slot["newest-frame slot"] -- "WebSocket JPEG" --> be["backend relay"]
  shadow["Device Shadow<br/>desired"] -- "delta" --> cfg["RuntimeConfig"] -.-> det
  cfg -- "reported + stats" --> shadow
```

- **Detection channel:** one MQTT message per event transition, not per frame. A person who stays in view for a minute
  produces one `event_start` (with one snapshot), an `event_update` at most every 10 s, and one `event_end`.
  If the same class reappears within `event_timeout_s`, the open event is reused, which absorbs tracker ID switches.
  The cloud adds idempotent writes and a per-class email cooldown on top.
- **Video channel:** kept apart from detections. It holds only the newest frame, so a slow uplink drops frames instead
  of building up delay. It pauses when nobody is watching.
- **Remote config:** the dashboard writes the Shadow's `desired` state. The Pi validates and applies each key live, then
  writes `reported`, plus `config_errors` for rejected values and `available_classes` (the 80 COCO names) for the class
  picker. Changes made while the Pi is offline are applied when it reconnects.

### Settings controlled from the cloud (Device Shadow)

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Armed or disarmed |
| `classes` | `["person"]` | Watched classes, any of the 80 COCO names. No extra inference cost (YOLO class filter) |
| `conf_threshold` | `0.5` | Minimum detection confidence |
| `event_timeout_s` | `10` | Seconds unseen before `event_end`; a reappearance within it reuses the event |
| `update_interval_s` | `10` | Throttle for `event_update` |
| `cooldown_s` | `60` | Email cooldown per class (enforced in the cloud) |
| `stream_enabled`, `stream_transport` | `true`, `ws` | Live stream on/off; `ws` (WebSocket JPEG) or `rtsp` (MediaMTX benchmark) |
| `stream_fps`, `stream_quality` | `10`, `70` | Stream rate and JPEG quality |
| `rotation` | `180` | The camera is mounted upside down |
| `overlay_timestamp`, `overlay_timecode` | `true`, `false` | Burned-in capture time; machine-readable timecode for latency tests |

## Setup on the Pi (Ubuntu 24.04, Python 3.14)

The camera needs the Raspberry Pi fork of libcamera and rpicam-apps, built from source, because Ubuntu's libcamera 0.2
has no Pi 5 support. The boot configuration also needs `camera_auto_detect=0` and `dtoverlay=ov5647,cam0`.

```bash
python3.14 -m venv ~/venvs/edge
~/venvs/edge/bin/pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
~/venvs/edge/bin/pip install -r requirements.txt -r requirements-dev.txt
scripts/export_model.sh                    # YOLO26n -> models/yolo26n_{320,416,640}.onnx (+ NCNN)
scripts/provision_iot.sh rpi5-cam-01       # IoT thing, X.509 cert, least-privilege policy -> certs/
# config.local.json: run intrusion-cloud/infra/write_edge_config.sh, or copy config.example.json and fill it in
LD_LIBRARY_PATH=/usr/local/lib/aarch64-linux-gnu ~/venvs/edge/bin/python -m edge --config config.local.json
```

Options: `--no-iot` logs events locally, `--frames N` stops after N frames, and `-v` turns on debug logging.
The default camera source is `rpicam`, which reads I420 frames from `rpicam-vid` over a pipe. Picamera2 imports `pykms`,
which has no Python 3.14 build on Ubuntu. `scripts/build_libcamera_py.sh` builds the libcamera Python bindings in case you
want the `picamera2` source anyway. The `opencv` source works with a USB webcam.

Run as a service:
`sudo cp systemd/intrusion-edge.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now intrusion-edge`.

Certificates (`certs/`), models and `config.local.json` are git-ignored.

## Measured results (deployed system, 2026-12-06)

| Measure | Result |
|---|---|
| Camera capture (rpicam-vid) | 16.4 fps at 640×480 |
| Detection loop with tracking and streaming | 7–8.6 fps, 110–145 ms per inference, about 470 MB memory, CPU 76–79 °C |
| Capture → backend ingest (MQTT, IoT Core, rule, HTTPS) | median 0.26 s, max 0.69 s (8 events) |
| Remote config: save → device reported | median 0.33 s, max 0.53 s (10 trials) |
| Real intrusions → emails | 8 events → 6 emails; 2 inside the 60 s cooldown were recorded only. A republished event created no duplicate |

Model benchmark on the Pi 5 CPU (`scripts/bench_model.py`, rotation 180):

| Input | ONNX | NCNN | Person confidence (ONNX) |
|---|---|---|---|
| 320 px | 66 ms | 30 ms | 0.64 |
| **416 px (default)** | **117 ms** | 71 ms | **0.87** |
| 640 px | 287 ms | — | 0.73 |

Live-stream protocols: **WebSocket JPEG median 230 ms** against MediaMTX/WebRTC at 280 ms, with the same Pi CPU. The method
and full table are in [docs/streaming-benchmark.md](docs/streaming-benchmark.md), and the receiver is `scripts/bench_stream.py`.

## Layout

| Path | Purpose |
|---|---|
| `edge/app.py` | Main loop and CLI |
| `edge/config.py` | Static settings plus Shadow-controlled runtime config with validation |
| `edge/camera.py` | rpicam-vid, Picamera2 and OpenCV sources; rotation |
| `edge/detector.py` | YOLO26n + ByteTrack, annotation |
| `edge/events.py` | Intrusion event manager |
| `edge/iot.py` | AWS IoT Core MQTT and Device Shadow client |
| `edge/stream.py` | Newest-frame slot, WebSocket and RTSP streamers |
| `edge/snapshot.py` | Presigned S3 snapshot upload |
| `edge/timecode.py` | Machine-readable timecode for latency tests |
| `scripts/` | IoT provisioning, model export and benchmarks, libcamera bindings build |
| `tests/` | pytest (events, config, timecode), run in CI |

## Development

Branching: `feature/*` → PR into `develop` → release PR `develop` → `main`. Direct pushes to `main` and `develop` are blocked,
and PRs need the `lint-test` check (ruff and pytest on Python 3.14).

```bash
~/venvs/edge/bin/ruff check . && ~/venvs/edge/bin/ruff format --check . && ~/venvs/edge/bin/pytest -q
```

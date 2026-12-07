# intrusion-edge

Edge service for a Raspberry Pi 5 camera-based intrusion detection system (IFT final project).

Captures frames (Picamera2 / OV5647, or a USB webcam via OpenCV), runs Ultralytics YOLO26n (ONNX) with ByteTrack,
publishes intrusion events to AWS IoT Core over MQTT, follows remote configuration from the IoT Device Shadow,
and streams annotated video to the cloud web app on a separate channel.

Branching: `feature/*` → PR into `develop` → release PR `develop` → `main`. Direct pushes to `main`/`develop` are blocked.

## Architecture

```
camera (Picamera2/OV5647 or USB) ─► rotate ─► YOLO26n ONNX + ByteTrack ─► EventManager ─► MQTT QoS1 ─► AWS IoT Core
                                                      │                      (event_start / update / end)
                                                      └─► annotate ─► latest-frame slot ─► WebSocket JPEG ─► backend
                                                                                        └► ffmpeg H.264 ─► MediaMTX (RTSP)
AWS IoT Device Shadow (desired) ─► RuntimeConfig: classes, conf_threshold, enabled, stream_*, rotation, timeouts
```

* **Detection channel**: one MQTT message per event transition, not per frame. A person in view for a minute is
  one `event_start`, a few throttled `event_update`s and one `event_end` (see `edge/events.py`).
* **Video channel**: separate from detections, newest-frame-only so a slow uplink drops frames instead of building latency.
* **Remote config**: the web app writes the shadow's `desired` state; the Pi applies valid keys live and writes
  `reported` (plus `config_errors` for rejected values and `available_classes` for the class picker).

## Setup on the Pi (Ubuntu 24.04, Python 3.14)

```bash
python3.14 -m venv ~/venvs/edge
~/venvs/edge/bin/pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
~/venvs/edge/bin/pip install -r requirements.txt -r requirements-dev.txt
scripts/build_libcamera_py.sh          # libcamera Python bindings for 3.14 (needs python3.14-dev)
scripts/export_model.sh                # YOLO26n -> models/yolo26n_{320,416,640}.onnx (+ NCNN)
scripts/provision_iot.sh rpi5-cam-01   # IoT thing, X.509 cert, least-privilege policy -> certs/
cp config.example.json config.local.json   # fill in endpoint, backend URL, device token
~/venvs/edge/bin/python -m edge        # or: --no-iot to log events locally
```

Run as a service: `sudo cp systemd/intrusion-edge.service /etc/systemd/system/ && sudo systemctl enable --now intrusion-edge`.

## Model benchmark (Pi 5 CPU, YOLO26n, detection + ByteTrack, per frame)

`python scripts/bench_model.py <image>` (results recorded in the project report).

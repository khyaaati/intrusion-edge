# intrusion-edge

Edge service for a Raspberry Pi 5 camera-based intrusion detection system (IFT final project).

Captures frames (Picamera2 / OV5647, or a USB webcam via OpenCV), runs Ultralytics YOLO26n (ONNX) with ByteTrack,
publishes intrusion events to AWS IoT Core over MQTT, follows remote configuration from the IoT Device Shadow,
and streams annotated video to the cloud web app on a separate channel.

Branching: `feature/*` → PR into `develop` → release PR `develop` → `main`. Direct pushes to `main`/`develop` are blocked.

# Live-stream protocol benchmark (2026-12-06)

**Question:** relay the Pi's annotated video through a WebSocket (JPEG frames) or through MediaMTX
(H.264 over RTSP in, WebRTC/WHEP out)?

## Method
- The Pi burns a machine-readable timecode (`edge/timecode.py`, 40 blocks: 32-bit capture ms + checksum)
  into every streamed frame (`overlay_timecode` in the Device Shadow).
- `scripts/bench_stream.py` runs **on the Pi itself**, so capture and receive share one clock.
  Latency = capture → encode → upload to us-east-1 → relay → download → decode. Same scene, same
  detector load (YOLO26n 416 ONNX running), 640×480, `stream_fps` = 10, 30 s per run.
- The Pi connects over home Wi-Fi in Arizona to AWS us-east-1.
- WebSocket relay: the FastAPI backend on ECS Express Mode (Fargate ARM64, behind its HTTPS ALB).
- MediaMTX: latest release on EC2 t3.small in us-east-1 (public IP, WebRTC on UDP 8189). The Pi runs ffmpeg
  libx264 `ultrafast` / `zerolatency`, GOP = 1 s, RTSP over TCP. The receiver is aiortc (WHEP).
- Uplink measured from the NIC's `tx_bytes`, and CPU from `/proc/<pid>/stat`, both over 15 s.

## Results

| | WebSocket JPEG (q70) via ECS | MediaMTX: RTSP in, WebRTC out |
|---|---|---|
| Frames with readable timecode | 216/216, 222/222 | 230/230 |
| Delivered FPS | 7.2–7.4 | 7.7 |
| **Median latency** | **230 / 233 ms** | 280 ms |
| **p95 latency** | 346 / 319 ms | 341 ms |
| Max | 472 / 392 ms | 478 ms |
| Pi uplink | 1.08 Mbit/s | 1.39 Mbit/s |
| Pi CPU: edge process | 331 % | 342 % |
| Pi CPU: ffmpeg | — | 6 % |
| Detector loop / inference | 7.0 FPS / 138 ms | 7.6 FPS / 127 ms |
| Extra cloud infrastructure | none (same backend container, HTTPS 443) | an EC2 instance (or ECS + NLB), UDP/TCP ports, its own auth |

The earlier run without timecode, measuring the 8-byte capture header instead, gave a median of 225 ms and a p95 of 300 ms for the WebSocket.

## Decision: WebSocket JPEG relay
- Lowest median latency (about 50 ms better), with an equal p95. The FPS limit is set by the detector, not by the transport.
- Same Pi CPU. At this frame rate and size, libx264 `ultrafast` costs about 6 % of one core, so it isn't the bottleneck.
  Its uncapped bitrate was actually higher than JPEG q70.
- No extra service. It runs in the existing backend behind the ECS Express HTTPS load balancer, uses the same
  device and admin tokens, and works through any firewall or proxy because it's port 443 only. WebRTC media needs
  UDP or a raw TCP port, which ECS Express's ALB can't carry, so it would need a separate EC2 instance or an NLB.
- Separate channels: video goes over the WebSocket, while detections go over MQTT (QoS 1) to IoT Core. So a congested
  stream can never delay or drop an alert.

MediaMTX/WebRTC would be the better choice for many simultaneous viewers, or for higher resolution
where H.264's bitrate advantage over JPEG grows. Neither applies to this single-camera system.

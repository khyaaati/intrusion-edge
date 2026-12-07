"""Measure live-stream latency from the frames' burned-in timecode (enable Shadow overlay_timecode=true).

    python scripts/bench_stream.py ws   'wss://<backend>/ws/view/<device>?token=<admin>'   [seconds]
    python scripts/bench_stream.py whep 'http://<mediamtx>:8889/<device>/whep'             [seconds]

Run it on the Pi itself (same clock as capture), so latency = capture -> encode -> cloud relay -> back -> decode,
measured identically for both transports. Prints one JSON line with fps / median / p95 / max.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time

import cv2
import httpx
import numpy as np

from edge import timecode


def summary(transport: str, lat: list[float], frames: int, bad: int, secs: float, nbytes: int) -> dict:
    q = sorted(lat)
    return {
        "transport": transport,
        "frames": frames,
        "decoded_timecodes": len(lat),
        "unreadable": bad,
        "fps": round(frames / secs, 1),
        "kbps": round(nbytes * 8 / secs / 1000) if nbytes else None,
        "median_ms": round(statistics.median(q)) if q else None,
        "p95_ms": round(q[int(len(q) * 0.95)]) if q else None,
        "max_ms": round(q[-1]) if q else None,
    }


async def bench_ws(url: str, secs: float) -> dict:
    from websockets.asyncio.client import connect

    lat, frames, bad, nbytes = [], 0, 0, 0
    async with connect(url, max_size=None) as ws:
        await asyncio.wait_for(ws.recv(), 15)  # the device starts sending when the first viewer joins
        t0 = time.time()
        while time.time() - t0 < secs:
            m = await ws.recv()
            if isinstance(m, str):
                continue
            img = cv2.imdecode(np.frombuffer(m[8:], np.uint8), cv2.IMREAD_COLOR)
            ms = timecode.latency_ms(img, time.time())
            frames += 1
            nbytes += len(m)
            if ms is None:
                bad += 1
            else:
                lat.append(ms)
    return summary("ws-jpeg", lat, frames, bad, secs, nbytes)


async def bench_whep(url: str, secs: float) -> dict:
    from aiortc import RTCPeerConnection, RTCSessionDescription

    pc = RTCPeerConnection()
    pc.addTransceiver("video", direction="recvonly")
    track_ready: asyncio.Future = asyncio.get_running_loop().create_future()
    pc.on("track", lambda t: track_ready.done() or track_ready.set_result(t))
    await pc.setLocalDescription(await pc.createOffer())
    while pc.iceGatheringState != "complete":
        await asyncio.sleep(0.05)
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(url, content=pc.localDescription.sdp, headers={"Content-Type": "application/sdp"})
        r.raise_for_status()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=r.text, type="answer"))
    track = await asyncio.wait_for(track_ready, 15)
    for _ in range(15):  # let the jitter buffer and decoder settle (first keyframe)
        await track.recv()
    lat, frames, bad = [], 0, 0
    t0 = time.time()
    while time.time() - t0 < secs:
        f = await track.recv()
        ms = timecode.latency_ms(f.to_ndarray(format="bgr24"), time.time())
        frames += 1
        if ms is None:
            bad += 1
        else:
            lat.append(ms)
    await pc.close()
    return summary("mediamtx-webrtc", lat, frames, bad, secs, 0)


def main() -> int:
    mode, url = sys.argv[1], sys.argv[2]
    secs = float(sys.argv[3]) if len(sys.argv) > 3 else 30
    fn = {"ws": bench_ws, "whep": bench_whep}[mode]
    print(json.dumps(asyncio.run(fn(url, secs))))
    return 0


if __name__ == "__main__":
    sys.exit(main())

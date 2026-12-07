"""Machine-readable capture timestamp burned into frames, for transport-independent latency tests.

A row of 40 black/white blocks (8x12 px each) in the bottom-right corner: 32 bits of the capture time in
milliseconds (mod 2**32) followed by an 8-bit checksum. Blocks this size survive JPEG and H.264
compression, so the same decoder measures the WebSocket-JPEG and MediaMTX/WebRTC paths identically.
"""

from __future__ import annotations

import numpy as np

BW, BH, NBITS = 8, 12, 40


def _bits(ms: int) -> list[int]:
    v = ms & 0xFFFFFFFF
    data = v.to_bytes(4, "big")
    word = (v << 8) | (sum(data) & 0xFF)
    return [(word >> (NBITS - 1 - i)) & 1 for i in range(NBITS)]


def draw(frame: np.ndarray, ts: float) -> None:
    h, w = frame.shape[:2]
    x0, y0 = w - NBITS * BW, h - BH
    for i, b in enumerate(_bits(int(ts * 1000))):
        frame[y0 : y0 + BH, x0 + i * BW : x0 + (i + 1) * BW] = 255 if b else 0


def read(frame: np.ndarray) -> int | None:
    """Return the encoded capture time in ms (mod 2**32), or None if the checksum fails."""
    gray = frame if frame.ndim == 2 else frame.mean(axis=2)
    h, w = gray.shape
    x0, yc = w - NBITS * BW, h - BH // 2
    word = 0
    for i in range(NBITS):
        cx = x0 + i * BW + BW // 2
        word = (word << 1) | int(gray[yc - 2 : yc + 3, cx - 2 : cx + 2].mean() > 127)
    v, chk = word >> 8, word & 0xFF
    return v if sum(v.to_bytes(4, "big")) & 0xFF == chk else None


def latency_ms(frame: np.ndarray, now: float) -> float | None:
    v = read(frame)
    if v is None:
        return None
    return ((int(now * 1000) & 0xFFFFFFFF) - v) % 2**32

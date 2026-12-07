import cv2
import numpy as np

from edge import timecode


def test_roundtrip_survives_jpeg():
    frame = np.full((480, 640, 3), 90, np.uint8)
    ts = 1796623731.456
    timecode.draw(frame, ts)
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 50])
    decoded = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    assert timecode.read(decoded) == int(ts * 1000) & 0xFFFFFFFF
    assert abs(timecode.latency_ms(decoded, ts + 0.25) - 250) <= 1


def test_corrupt_code_is_rejected():
    frame = np.full((480, 640, 3), 90, np.uint8)
    timecode.draw(frame, 1796623731.456)
    frame[-12:, -8:] = 255 - frame[-12:, -8:]  # flip the last checksum bit
    assert timecode.read(frame) is None

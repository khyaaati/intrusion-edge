"""Uploads one JPEG snapshot per intrusion event to S3 using a presigned URL from the backend.

The device never holds AWS credentials for S3: it asks the backend (authenticated with the device
token) for a short-lived presigned PUT URL for ``snapshots/<device>/<event_id>.jpg``.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

import httpx
import numpy as np

from .stream import encode_jpeg

log = logging.getLogger(__name__)


class SnapshotUploader:
    def __init__(self, backend_url: str, device_id: str, token: str) -> None:
        self.backend_url = backend_url.rstrip("/")
        self.device_id = device_id
        self.token = token
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="snapshot")

    @property
    def enabled(self) -> bool:
        return bool(self.backend_url and self.token)

    def submit(self, event_id: str, frame: np.ndarray) -> None:
        if not self.enabled:
            return
        jpeg = encode_jpeg(frame, 85)  # encode now: the frame buffer is reused by the caller
        self._pool.submit(self._upload, event_id, jpeg)

    def _upload(self, event_id: str, jpeg: bytes) -> None:
        try:
            with httpx.Client(timeout=15) as client:
                r = client.post(
                    f"{self.backend_url}/api/snapshots/presign",
                    json={"device_id": self.device_id, "event_id": event_id},
                    headers={"Authorization": f"Bearer {self.token}"},
                )
                r.raise_for_status()
                url = r.json()["url"]
                put = client.put(url, content=jpeg, headers={"Content-Type": "image/jpeg"})
                put.raise_for_status()
            log.info("Snapshot uploaded for %s (%d KB)", event_id, len(jpeg) // 1024)
        except Exception as exc:  # noqa: BLE001 - a lost snapshot must not affect detection
            log.warning("Snapshot upload failed for %s: %s", event_id, exc)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=False)

"""AWS IoT Core client: MQTT (mutual TLS, X.509) for intrusion events + Device Shadow for remote config.

Device Shadow is the AWS equivalent of an Azure IoT Hub *device twin*:

* the web app writes ``state.desired`` (e.g. ``{"classes": ["person", "dog"], "conf_threshold": 0.6}``)
* AWS IoT computes ``delta`` = desired keys that differ from ``reported`` and pushes it to the device,
  also on (re)connect, so changes made while the Pi was offline are applied when it comes back
* the device applies the valid keys and writes them back to ``state.reported``; invalid keys are
  reported in ``config_errors`` so the UI can show why a change was not applied.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from awscrt import mqtt
from awsiot import iotshadow, mqtt_connection_builder

from .config import Settings

log = logging.getLogger(__name__)

QOS1 = mqtt.QoS.AT_LEAST_ONCE


class IoTClient:
    def __init__(
        self,
        settings: Settings,
        on_desired: Callable[[dict[str, Any]], None],
    ) -> None:
        self.settings = settings
        self.thing = settings.device_id
        self._on_desired = on_desired
        self.connected = threading.Event()
        self.conn = mqtt_connection_builder.mtls_from_path(
            endpoint=settings.iot_endpoint,
            cert_filepath=settings.cert_path,
            pri_key_filepath=settings.key_path,
            ca_filepath=settings.ca_path,
            client_id=self.thing,
            clean_session=False,  # persistent session: QoS1 messages survive short outages
            keep_alive_secs=30,
            on_connection_interrupted=self._on_interrupted,
            on_connection_resumed=self._on_resumed,
        )
        self.shadow = iotshadow.IotShadowClient(self.conn)

    # -- connection ---------------------------------------------------------------------------

    def connect(self, timeout: float = 30.0) -> None:
        log.info("Connecting to AWS IoT Core %s as %s", self.settings.iot_endpoint, self.thing)
        self.conn.connect().result(timeout)
        self.connected.set()
        self._subscribe_shadow()
        self.request_shadow()

    def disconnect(self) -> None:
        try:
            self.conn.disconnect().result(5)
        except Exception:  # noqa: BLE001
            pass

    def _on_interrupted(self, connection, error, **kwargs) -> None:
        self.connected.clear()
        log.warning("IoT connection interrupted: %s", error)

    def _on_resumed(self, connection, return_code, session_present, **kwargs) -> None:
        log.info("IoT connection resumed (session_present=%s)", session_present)
        self.connected.set()
        if not session_present:
            threading.Thread(target=self._resubscribe, daemon=True).start()
        else:
            self.request_shadow()

    def _resubscribe(self) -> None:
        self._subscribe_shadow()
        self.request_shadow()

    # -- events -------------------------------------------------------------------------------

    def publish_event(self, message: dict[str, Any]) -> None:
        """Publish with QoS1; the CRT client queues the message while the connection is down."""
        payload = json.dumps(message, separators=(",", ":"))
        self.conn.publish(topic=self.settings.events_topic, payload=payload, qos=QOS1)
        log.info("-> %s %s %s", message["type"], message["class"], message["event_id"])

    # -- shadow -------------------------------------------------------------------------------

    def _subscribe_shadow(self) -> None:
        futures = [
            self.shadow.subscribe_to_shadow_delta_updated_events(
                request=iotshadow.ShadowDeltaUpdatedSubscriptionRequest(thing_name=self.thing),
                qos=QOS1,
                callback=self._on_delta,
            )[0],
            self.shadow.subscribe_to_get_shadow_accepted(
                request=iotshadow.GetShadowSubscriptionRequest(thing_name=self.thing),
                qos=QOS1,
                callback=self._on_get_accepted,
            )[0],
            self.shadow.subscribe_to_get_shadow_rejected(
                request=iotshadow.GetShadowSubscriptionRequest(thing_name=self.thing),
                qos=QOS1,
                callback=self._on_get_rejected,
            )[0],
            self.shadow.subscribe_to_update_shadow_rejected(
                request=iotshadow.UpdateShadowSubscriptionRequest(thing_name=self.thing),
                qos=QOS1,
                callback=lambda err: log.warning("Shadow update rejected: %s %s", err.code, err.message),
            )[0],
        ]
        for f in futures:
            f.result(10)

    def request_shadow(self) -> None:
        self.shadow.publish_get_shadow(
            request=iotshadow.GetShadowRequest(thing_name=self.thing, client_token=str(uuid.uuid4())),
            qos=QOS1,
        )

    def _on_get_accepted(self, response: iotshadow.GetShadowResponse) -> None:
        desired = (response.state.desired if response.state else None) or {}
        log.info("Shadow desired state: %s", desired)
        self._on_desired(dict(desired))

    def _on_get_rejected(self, err: iotshadow.ErrorResponse) -> None:
        if err.code == 404:  # no shadow yet: the first report will create it
            log.info("No shadow yet; publishing defaults")
            self._on_desired({})
        else:
            log.warning("Get shadow rejected: %s %s", err.code, err.message)

    def _on_delta(self, event: iotshadow.ShadowDeltaUpdatedEvent) -> None:
        log.info("Shadow delta: %s", event.state)
        self._on_desired(dict(event.state or {}))

    def report(self, reported: dict[str, Any]) -> None:
        self.shadow.publish_update_shadow(
            request=iotshadow.UpdateShadowRequest(
                thing_name=self.thing,
                state=iotshadow.ShadowState(reported=reported),
                client_token=str(uuid.uuid4()),
            ),
            qos=QOS1,
        )


def heartbeat_payload(stats: dict[str, Any]) -> dict[str, Any]:
    return {"stats": stats | {"ts": int(time.time())}}

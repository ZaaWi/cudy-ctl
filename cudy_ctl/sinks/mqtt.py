"""MQTT delivery and encoding for the cudy telemetry, state, and event topics."""

import json
import logging
import threading
from typing import Any

from ..models import MetricSample, RouterEvent, StateSnapshot

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None

LOG = logging.getLogger(__name__)


class PublishError(RuntimeError):
    """A message could not be sent within the configured constraints."""


def encode_payload(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()


class MqttSink:
    def __init__(
        self, host: str, port: int = 1883, username: str = "", password: str = "",
        prefix: str = "cudy", qos: int = 1, client_id: str = "cudy-ctl",
        max_payload_bytes: int = 0, tls: bool = False, ca_file: str | None = None,
        publish_timeout: float = 5.0,
    ) -> None:
        prefix = prefix.strip("/")
        if not host or not 1 <= port <= 65535:
            raise ValueError("MQTT requires a host and a port between 1 and 65535")
        if any(char in prefix for char in "+#\0") or qos not in {0, 1, 2}:
            raise ValueError("MQTT requires a concrete topic prefix and QoS 0, 1, or 2")
        if max_payload_bytes < 0:
            raise ValueError("MQTT payload limit must be nonnegative")
        if password and not username:
            raise ValueError("MQTT password requires a username")
        if not client_id:
            raise ValueError("MQTT client ID must be nonempty")
        if ca_file and not tls:
            raise ValueError("MQTT CA file requires TLS")
        if mqtt is None:
            raise RuntimeError("the MQTT sink requires cudy-ctl[mqtt]")
        self._host = host
        self._port = port
        self.qos = qos
        self.prefix = prefix
        self.max_payload_bytes = max_payload_bytes
        self.publish_timeout = publish_timeout
        self._connected = threading.Event()
        self._stopped = threading.Event()
        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv311,
        )
        if username:
            self._client.username_pw_set(username, password or None)
        if tls:
            self._client.tls_set(ca_certs=ca_file)
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client.max_queued_messages_set(256)
        self._client.max_inflight_messages_set(20)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code == 0:
            LOG.info("MQTT connected")
            self._connected.set()
        else:
            self._connected.clear()
            LOG.error("MQTT connect failed: %s", reason_code)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        self._connected.clear()
        if not self._stopped.is_set():
            LOG.warning("MQTT disconnected: %s; reconnecting", reason_code)

    def connect(self) -> None:
        self._stopped.clear()
        self._client.connect_async(self._host, self._port, keepalive=30)
        self._client.loop_start()

    def healthy(self) -> bool:
        return self._connected.is_set() and self._client.is_connected()

    def close(self) -> None:
        self._stopped.set()
        try:
            self._client.disconnect()
        except OSError:
            pass
        finally:
            self._client.loop_stop()
            self._connected.clear()

    def emit_sample(self, sample: MetricSample) -> None:
        self._publish(f"telemetry/{sample.metric}", sample.payload())

    def emit_state(self, snapshot: StateSnapshot) -> None:
        self._publish(f"state/{snapshot.area}", snapshot.payload(), retain=True)

    def emit_event(self, event: RouterEvent) -> None:
        self._publish(f"events/{event.kind}", event.payload())

    def _bounded_payload(self, payload: dict[str, Any], topic: str) -> bytes:
        body = encode_payload(payload)
        if not self.max_payload_bytes or len(body) <= self.max_payload_bytes:
            return body
        # Keep the original record available to other sinks and report the full counts.
        lists = {key: list(values) for key, values in payload.items() if isinstance(values, list)}
        payload = {**payload, **lists}
        while len(body) > self.max_payload_bytes:
            key = max(
                (key for key, values in lists.items() if values),
                key=lambda key: len(encode_payload({key: lists[key]})),
                default=None,
            )
            if key is None:
                raise PublishError(f"payload exceeds {self.max_payload_bytes} bytes: {topic}")
            payload.setdefault(f"total_{key}", len(lists[key]))
            payload["truncated"] = True
            lists[key].pop()
            body = encode_payload(payload)
        return body

    def _publish(self, topic: str, payload: dict[str, Any], *, retain: bool = False) -> None:
        if self._stopped.is_set() or not self.healthy():
            raise PublishError("MQTT disconnected")
        full = f"{self.prefix}/{topic}" if self.prefix else topic
        body = self._bounded_payload(payload, full)
        info = self._client.publish(full, body, qos=self.qos, retain=retain)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise PublishError(f"MQTT publish failed rc={info.rc}: {full}")
        try:
            info.wait_for_publish(timeout=self.publish_timeout)
        except (RuntimeError, ValueError) as exc:
            raise PublishError(f"MQTT publish failed: {full}") from exc
        if not info.is_published():
            raise PublishError(f"MQTT acknowledgement timed out: {full}")

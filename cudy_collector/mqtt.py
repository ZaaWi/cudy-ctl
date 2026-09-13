"""MQTT publisher for the cudy/# topic tree.

The collector is a pure producer: it only publishes. It never subscribes for
control, and never talks to anything but the broker. Topic contract:

    cudy/telemetry/<metric>       JSON {ts, value, unit}        (fast, not retained)
    cudy/state/<area>             JSON {ts, ...fields}          (retained, latest-wins)
    cudy/events/<kind>            JSON {ts, ...fields}          (fired once)

Paho owns reconnection. Publishes are bounded and wait for broker acknowledgement;
failures propagate to poll health. Queues are in RAM, not durable storage.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, Dict

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None

LOG = logging.getLogger("cudy.mqtt")


class PublishError(RuntimeError):
    """A message could not be acknowledged within the delivery deadline."""


def encode_payload(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()


class BaseEmitter:
    def connect(self) -> None: ...
    def disconnect(self) -> None: ...
    def publish(self, topic: str, payload: Dict[str, Any], *, retain: bool = False) -> None: ...

    def connected(self) -> bool:
        return False


class ConsoleEmitter(BaseEmitter):
    """Log-only emitter used for dry-run / offline runs."""

    def connect(self) -> None:
        LOG.info("console emitter (dry-run): mqtt disabled")

    def disconnect(self) -> None:
        pass

    def publish(self, topic: str, payload: Dict[str, Any], *, retain: bool = False) -> None:
        tag = "RETAIN" if retain else ""
        LOG.info("%s %s %s", tag, topic, json.dumps(payload, default=str, separators=(",", ":")))

    def connected(self) -> bool:
        return True


class PahoEmitter(BaseEmitter):
    def __init__(self, host: str, port: int, username: str, password: str,
                 prefix: str, qos: int = 1, client_id: str = "cudy-collector",
                 max_payload_bytes: int = 4096, publish_timeout: float = 5.0) -> None:
        if mqtt is None:
            raise RuntimeError("paho-mqtt is not installed")
        self._host = host
        self._port = port
        self.qos = qos
        self.prefix = prefix.strip("/")
        self.max_payload_bytes = max_payload_bytes
        self.publish_timeout = publish_timeout
        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv311,
        )
        if username:
            self._client.username_pw_set(username, password)
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client.max_queued_messages_set(256)
        self._client.max_inflight_messages_set(20)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._connected = threading.Event()
        self._stopped = threading.Event()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code == 0:
            LOG.info("mqtt connected")
            self._connected.set()
        else:
            LOG.error("mqtt connect failed: %s", reason_code)
            self._connected.clear()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        self._connected.clear()
        if not self._stopped.is_set():
            LOG.warning("mqtt disconnected: %s; reconnecting", reason_code)

    def connect(self) -> None:
        self._client.connect_async(self._host, self._port, keepalive=30)
        self._client.loop_start()

    def disconnect(self) -> None:
        self._stopped.set()
        try:
            self._client.disconnect()
        except OSError:
            pass
        self._client.loop_stop()
        self._connected.clear()

    def publish(self, topic: str, payload: Dict[str, Any], *, retain: bool = False) -> None:
        if self._stopped.is_set() or not self.connected():
            raise PublishError("MQTT disconnected; poll delivery failed")
        full = f"{self.prefix}/{topic}" if self.prefix else topic
        body = encode_payload(payload)
        if len(body) > self.max_payload_bytes:
            raise PublishError(f"payload exceeds {self.max_payload_bytes} bytes: {full}")
        msg_info = self._client.publish(full, body, qos=self.qos, retain=retain)
        if msg_info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise PublishError(f"MQTT publish failed rc={msg_info.rc}: {full}")
        msg_info.wait_for_publish(timeout=self.publish_timeout)
        if not msg_info.is_published():
            raise PublishError(f"MQTT acknowledgement timed out: {full}")

    def connected(self) -> bool:
        return self._connected.is_set() and self._client.is_connected()


def make_emitter(config) -> BaseEmitter:
    if config.dry_run:
        return ConsoleEmitter()
    if mqtt is None:
        raise RuntimeError("paho-mqtt is required unless DRY_RUN=1")
    return PahoEmitter(
        host=config.mqtt_host,
        port=config.mqtt_port,
        username=config.mqtt_user,
        password=config.mqtt_password,
        prefix=config.topic_prefix,
        qos=config.qos,
        max_payload_bytes=config.max_payload_bytes,
    )

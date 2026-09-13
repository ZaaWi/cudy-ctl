"""Collector configuration and in-memory transition state."""
import math
import os
import threading
from dataclasses import dataclass
from typing import Any, Dict
from urllib.parse import urlsplit

VERSION = "0.1.0"


@dataclass
class Config:
    base_url: str = "http://192.168.10.1"
    user: str = "admin"
    password: str = ""
    mqtt_host: str = "mosquitto"
    mqtt_port: int = 1883
    mqtt_user: str = ""
    mqtt_password: str = ""
    topic_prefix: str = "cudy"
    qos: int = 1
    fast_seconds: float = 60.0
    slow_seconds: float = 300.0
    dry_run: bool = False
    health_port: int = 8080
    max_payload_bytes: int = 4096
    log_level: str = "info"

    def validate(self) -> None:
        url = urlsplit(self.base_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.query or url.fragment:
            raise ValueError("CUDY_BASE_URL must be an HTTP(S) URL without credentials, query or fragment")
        if not self.password:
            raise ValueError("CUDY_PASSWORD is required")
        if not self.dry_run and not all((self.mqtt_host, self.mqtt_user, self.mqtt_password)):
            raise ValueError("MQTT_HOST, MQTT_USERNAME and MQTT_PASSWORD are required")
        if self.topic_prefix != "cudy":
            raise ValueError("MQTT_TOPIC_PREFIX must be cudy to match the broker and ingestor contract")
        if self.qos != 1:
            raise ValueError("MQTT_QOS must be 1 for acknowledged delivery")
        if any(not math.isfinite(v) or v < 1 for v in (self.fast_seconds, self.slow_seconds)):
            raise ValueError("Poll intervals must be finite and at least one second")
        if not 256 <= self.max_payload_bytes <= 4096:
            raise ValueError("MAX_PAYLOAD_BYTES must be between 256 and 4096")
        if not all(1 <= p <= 65535 for p in (self.mqtt_port, self.health_port)):
            raise ValueError("Ports must be between 1 and 65535")

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ.get
        def _b(v: str) -> bool:
            return v.lower() in {"1", "true", "yes", "on"}
        return cls(
            base_url=env("CUDY_BASE_URL", "http://192.168.10.1"),
            user=env("CUDY_USER", "admin"),
            password=env("CUDY_PASSWORD", ""),
            mqtt_host=env("MQTT_HOST", "mosquitto"),
            mqtt_port=int(env("MQTT_PORT", "1883")),
            mqtt_user=env("MQTT_USERNAME", ""),
            mqtt_password=env("MQTT_PASSWORD", ""),
            topic_prefix=env("MQTT_TOPIC_PREFIX", "cudy").strip("/"),
            qos=int(env("MQTT_QOS", "1")),
            fast_seconds=float(env("POLL_FAST_SECONDS", "60")),
            slow_seconds=float(env("POLL_SLOW_SECONDS", "300")),
            dry_run=_b(env("DRY_RUN", "false")),
            health_port=int(env("HEALTH_PORT", "8080")),
            max_payload_bytes=int(env("MAX_PAYLOAD_BYTES", "4096")),
            log_level=env("LOG_LEVEL", "info").lower(),
        )


class StateStore:
    def __init__(self) -> None:
        self._prev: Dict[str, Any] = {}
        self._lock = threading.Lock()

    def previous(self, key: str) -> Any:
        with self._lock:
            return self._prev.get(key)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._prev[key] = value

    def compare_and_set(self, key: str, old: Any, new: Any) -> bool:
        with self._lock:
            cur = self._prev.get(key)
            if cur == old:
                self._prev[key] = new
                return True
            return False

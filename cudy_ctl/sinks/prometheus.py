"""Prometheus exposition and health checks served over HTTP."""

from __future__ import annotations

import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

from ..models import MetricSample, RouterEvent, StateSnapshot


class _IPv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def listen_address(value: str) -> tuple[str, int]:
    try:
        address = urlsplit(f"//{value}")
        port = address.port
        if (port is None or address.path or address.query or address.fragment
                or address.username is not None):
            raise ValueError
    except ValueError as exc:
        raise ValueError("listen address must be HOST:PORT or :PORT") from exc
    return address.hostname or "0.0.0.0", port


class PrometheusSink:
    def __init__(
        self, listen: str = ":8080", status: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.address = listen_address(listen)
        self.status = status or self._status
        self._metrics: dict[str, int | float] = {}
        self._lock = threading.Lock()
        self._received = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._server.server_port if self._server else self.address[1]

    def connect(self) -> None:
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                code, content_type, body = sink._response(urlsplit(self.path).path)
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server_cls = _IPv6Server if ":" in self.address[0] else ThreadingHTTPServer
        self._server = server_cls(self.address, Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="cudy-http", daemon=True)
        self._thread.start()

    def healthy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join()
            self._thread = self._server = None

    def emit_sample(self, sample: MetricSample) -> None:
        name = "cudy_" + re.sub(r"[^A-Za-z0-9_]", "_", sample.metric)
        with self._lock:
            self._metrics[name] = sample.value
        self._received.set()

    def emit_state(self, snapshot: StateSnapshot) -> None:
        self._received.set()

    def emit_event(self, event: RouterEvent) -> None:
        pass

    def _status(self) -> dict[str, bool]:
        return {"alive": self.healthy(), "ready": self.healthy() and self._received.is_set()}

    def _response(self, path: str) -> tuple[int, str, bytes]:
        if path == "/metrics":
            with self._lock:
                metrics = sorted(self._metrics.items())
            body = "".join(f"# TYPE {name} gauge\n{name} {value}\n" for name, value in metrics)
            return 200, "text/plain; version=0.0.4; charset=utf-8", body.encode()
        if path in {"/healthz", "/readyz", "/health", "/ready"}:
            status = self.status()
            key = "alive" if path.startswith("/health") else "ready"
            return (200 if status[key] else 503), "application/json", json.dumps(status).encode()
        return 404, "application/json", b'{"status":"not found"}'

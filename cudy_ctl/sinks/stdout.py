"""Human-readable and JSON Lines console output."""

import json
import sys
import threading
from typing import Any, TextIO

from ..models import MetricSample, RouterEvent, StateSnapshot


class StdoutSink:
    def __init__(self, format: str = "jsonl", stream: TextIO | None = None) -> None:
        if format not in {"jsonl", "table"}:
            raise ValueError("stdout format must be jsonl or table")
        self.format = format
        self.stream = stream if stream is not None else sys.stdout
        self._lock = threading.Lock()

    def connect(self) -> None:
        pass

    def healthy(self) -> bool:
        return not self.stream.closed

    def close(self) -> None:
        self.stream.flush()

    def _write(self, category: str, name: str, body: dict[str, Any]) -> None:
        if self.format == "jsonl":
            line = json.dumps({"type": category, "name": name, **body}, allow_nan=False)
        elif category == "telemetry":
            line = f"{body['ts']}  {'metric':<8}  {name:<26}  {body['value']} {body['unit']}".rstrip()
        else:
            fields = "  ".join(
                f"{k}={json.dumps(v, ensure_ascii=False, allow_nan=False)}"
                for k, v in body.items() if k not in {"ts", "kind", "id"}
            )
            line = f"{body['ts']}  {category:<8}  {name:<26}  {fields}".rstrip()
        with self._lock:
            print(line, file=self.stream, flush=True)

    def emit_sample(self, sample: MetricSample) -> None:
        self._write("telemetry", sample.metric, sample.payload())

    def emit_state(self, snapshot: StateSnapshot) -> None:
        self._write("state", snapshot.area, snapshot.payload())

    def emit_event(self, event: RouterEvent) -> None:
        self._write("event", event.kind, event.payload())

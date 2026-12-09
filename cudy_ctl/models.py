"""Records shared by collectors and sinks."""

from dataclasses import dataclass
from typing import Any, Mapping
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class DeviceProfile:
    """LuCI interface names and privacy settings for one router."""

    cellular_iface: str = "4g"
    wan_iface: str = "wan"
    wifi_ifaces: tuple[str, ...] = ("wlan00", "wlan10")
    redact_pii: bool = True


@dataclass(frozen=True, slots=True)
class MetricSample:
    metric: str
    ts: int
    value: int | float
    unit: str = ""

    def payload(self) -> dict[str, Any]:
        return {"ts": self.ts, "value": self.value, "unit": self.unit}


@dataclass(frozen=True, slots=True)
class StateSnapshot:
    area: str
    ts: int
    fields: Mapping[str, Any]

    def payload(self) -> dict[str, Any]:
        return {"ts": self.ts, **{k: v for k, v in self.fields.items() if v is not None and k != "ts"}}


@dataclass(frozen=True, slots=True)
class RouterEvent:
    kind: str
    ts: int
    fields: Mapping[str, Any]
    id: str

    @classmethod
    def create(cls, kind: str, ts: int, fields: Mapping[str, Any]) -> "RouterEvent":
        return cls(kind, ts, fields, uuid4().hex)

    def payload(self) -> dict[str, Any]:
        reserved = {"id", "ts", "kind"}
        return {
            "id": self.id, "ts": self.ts, "kind": self.kind,
            **{k: v for k, v in self.fields.items() if k not in reserved},
        }

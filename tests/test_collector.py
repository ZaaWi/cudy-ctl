"""End-to-end smoke test: replay saved probe captures through the Collector
with a stub router client and a capturing console-level emitter.
"""
import json
from collections import defaultdict

from tests import fixture

from cudy_collector import Config
from cudy_collector.collector import Collector, _path, ALLOWED_PATHS, FAST_ENDPOINTS, SLOW_ENDPOINTS
from cudy_collector.mqtt import BaseEmitter


class CapturingEmitter(BaseEmitter):
    def __init__(self) -> None:
        self.published: list[tuple[str, dict, bool]] = []
        self._connected = True

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def publish(self, topic, payload, *, retain=False):
        self.published.append((topic, payload, retain))

    def connected(self) -> bool:
        return self._connected


class StubRouter:
    def __init__(self) -> None:
        self.allowed_paths = {
            "admin/network/gcom/status",
            "admin/network/gcom/statistics",
            "admin/system/status/ifstat",
            "admin/network/devices/devlist",
            "admin/network/mesh/status",
            "admin/network/mesh/clients",
            "admin/network/lan/status",
            "admin/network/wan/status",
            "admin/network/wireless/status",
            "admin/system/status",
            "admin/system/status/arp",
            "admin/system/status/ip4routes",
            "admin/network/gcom/config/data",
        }
        self.fast = {
            "admin/network/gcom/status": fixture("cellular.html"),
            "admin/network/gcom/statistics": fixture("statistics.html"),
            "admin/system/status/ifstat": fixture("ifstat.html"),
        }
        self.slow = {
            "admin/network/devices/devlist": fixture("devlist.html"),
            "admin/network/mesh/status": fixture("mesh_status.html"),
            "admin/network/mesh/clients": fixture("mesh_clients.json"),
            "admin/network/lan/status": fixture("lan.html"),
            "admin/network/wan/status": fixture("wan.html"),
            "admin/network/wireless/status": fixture("wireless.html"),
            "admin/system/status": fixture("system.html"),
            "admin/system/status/arp": fixture("arp.html"),
            "admin/system/status/ip4routes": fixture("routes.html"),
            "admin/network/gcom/config/data": fixture("config_data.html"),
        }
        self.calls: list[str] = []

    def get(self, path: str, retries=2, backoff=2.0) -> str:
        self.calls.append(path)
        base = path.split("?", 1)[0]
        pool = self.fast if base in self.fast else self.slow
        if base not in pool:
            raise AssertionError(f"fixture missing for {path}")
        return pool[base]


def _collector():
    cfg = Config(dry_run=True)
    emitter = CapturingEmitter()
    return Collector(cfg, emitter, client=StubRouter()), emitter


def _by_area(emitter):
    topics = defaultdict(list)
    for topic, payload, retain in emitter.published:
        topics[topic].append(payload)
    return topics


def test_telemetry_topics_published():
    col, emitter = _collector()
    col._run_batch(FAST_ENDPOINTS, "fast")
    topics = {t for t, _, _ in emitter.published}
    for expected in (
        "telemetry/rssi", "telemetry/rsrp", "telemetry/rsrq", "telemetry/sinr",
        "telemetry/band", "telemetry/connected", "telemetry/session_traffic_bytes",
        "telemetry/current_bytes", "telemetry/monthly_bytes", "telemetry/total_bytes",
    ):
        assert expected in topics, f"missing {expected}"

    by = _by_area(emitter)
    rsrp = by["telemetry/rsrp"][0]
    assert rsrp["value"] == -74
    assert rsrp["unit"] == "dBm"


def test_telemetry_not_retained_state_is_retained():
    col, emitter = _collector()
    col._run_batch(FAST_ENDPOINTS, "fast")
    for topic, _, retain in emitter.published:
        if topic.startswith("telemetry/"):
            assert retain is False, topic
        if topic.startswith("state/"):
            assert retain is True, topic


def test_state_blobs_undersize():
    col, emitter = _collector()
    col._run_batch(FAST_ENDPOINTS, "fast")
    col._run_batch(SLOW_ENDPOINTS, "slow")
    for topic, payload, _ in emitter.published:
        size = len(json.dumps(payload).encode())
        assert size < col.config.max_payload_bytes, (topic, size)


def test_slow_devices_emit_join_events_on_first_seen():
    col, emitter = _collector()
    col._run_batch(SLOW_ENDPOINTS, "slow")
    kinds = {t for t, _, _ in emitter.published if t.startswith("events/")}
    assert "events/client_join" in kinds

    by = _by_area(emitter)
    state = by["state/clients"][0]
    assert state["count"] == 4
    assert state["clients"][0]["mac"] == "D8:C4:97:F3:D3:CB"


def test_all_paths_allowed_or_guard_ok():
    col, emitter = _collector()
    for endpoint in list(FAST_ENDPOINTS) + list(SLOW_ENDPOINTS):
        path, _ = endpoint
        assert path in col.client.allowed_paths
        col.client.get(_path(path, endpoint[1]))


def test_query_string_maps_to_allowlisted_base():
    col, _ = _collector()
    html = col.client.get("admin/network/gcom/status?detail=1&iface=4g")
    assert html
    assert col.client.calls == ["admin/network/gcom/status?detail=1&iface=4g"]


def test_nonallowlisted_path_rejected():
    from cudy_collector.session import RouterClient, SafetyViolation
    rc = RouterClient("http://x", "u", "p", ALLOWED_PATHS)
    try:
        rc.get("admin/system/reboot")
        assert False, "expected SafetyViolation"
    except SafetyViolation:
        pass
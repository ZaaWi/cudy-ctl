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
    for metric, expected in {
        "current_bytes": 136_560_000,
        "monthly_bytes": 307_190_000_000,
        "total_bytes": 4_383_000_000_000,
        "cellular_rx_bytes": 102_834_441,
        "cellular_tx_bytes": 77_887_348,
    }.items():
        payload, = by[f"telemetry/{metric}"]
        assert type(payload["value"]) is int
        assert payload["value"] == expected
        assert payload["unit"] == "B"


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


def test_devices_seed_without_join_flood_on_first_poll():
    col, emitter = _collector()
    col._poll_devices(fixture("devlist.html"))

    kinds = {t for t, _, _ in emitter.published if t.startswith("events/")}
    assert kinds == set(), "first poll must seed clients.map without replaying joins"
    assert len(col.state.previous("clients.map")) == 4

    by = _by_area(emitter)
    state = by["state/clients"][0]
    assert state["count"] == 4
    assert state["clients"][0]["mac"] == "D8:C4:97:F3:D3:CB"

    # A second identical poll is a no-op for the event timeline.
    col._poll_devices(fixture("devlist.html"))
    kinds = {t for t, _, _ in emitter.published if t.startswith("events/")}
    assert kinds == set()


def test_devices_emit_join_after_seed_and_leave_with_identity():
    col, emitter = _collector()
    col._poll_devices(fixture("devlist.html"))

    # Forget the baseline: the next poll reports every connected device as new.
    col.state.set("clients.map", {})
    col._poll_devices(fixture("devlist.html"))
    joins = [p for t, p, _ in emitter.published if t == "events/client_join"]
    assert len(joins) == 4
    assert {j["mac"] for j in joins} == {
        "D8:C4:97:F3:D3:CB", "8A:D5:69:17:26:CF", "88:A2:9E:3E:2B:71", "2C:81:58:FF:D2:C2"
    }

    col._poll_devices("<html></html>")
    leaves = {p["mac"]: p for t, p, _ in emitter.published if t == "events/client_leave"}
    assert len(leaves) == 4
    assert leaves["D8:C4:97:F3:D3:CB"]["hostname"] == "archawi"
    assert leaves["D8:C4:97:F3:D3:CB"]["ip"] == "192.168.10.132"


def test_sub_minute_reconnect_detected_by_counter_regression():
    col, emitter = _collector()
    html = fixture("cellular.html")
    col._poll_cellular(html)
    # Same connected boolean, but the modem's connected timer restarted: a PDP
    # drop + re-attach happened between the two 60s polls.
    reset = html.replace("02:05:46", "00:00:10")
    assert reset != html
    col._poll_cellular(reset)

    events = [p for t, p, _ in emitter.published if t == "events/connectivity"]
    assert len(events) == 1
    assert events[0]["state"] == "up"
    assert events[0]["previous"] == "down"
    assert events[0]["reason"] == "counter_reset"


def test_reboot_detected_by_uptime_regression():
    col, emitter = _collector()
    html = fixture("system.html")
    col._poll_system(html)
    rebooted = html.replace("01:53:11", "00:01:00")
    assert rebooted != html
    col._poll_system(rebooted)

    events = [p for t, p, _ in emitter.published if t == "events/reboot"]
    assert len(events) == 1
    assert events[0]["previous_uptime"] == 1 * 3600 + 53 * 60 + 11
    assert events[0]["uptime"] == 60


def test_wireless_publishes_both_radios():
    col, emitter = _collector()
    col._run_batch(SLOW_ENDPOINTS, "slow")
    wireless = [p for t, p, _ in emitter.published if t == "state/wireless"][-1]
    assert set(wireless["wlan24"]) >= {"ssid", "channel", "iface"}
    assert set(wireless["wlan5"]) >= {"ssid", "channel", "iface"}
    assert wireless["wlan24"]["iface"] == "wlan00"
    assert wireless["wlan5"]["iface"] == "wlan10"
    assert {r["iface"] for r in wireless["radios"]} == {"wlan00", "wlan10"}


def test_cell_change_event():
    col, emitter = _collector()
    html = fixture("cellular.html")
    col._poll_cellular(html)
    changed = html.replace("186C60D", "186C60E").replace(">276\n", ">277\n", 1)
    col._poll_cellular(changed)

    events = [p for t, p, _ in emitter.published if t == "events/cell_change"]
    assert len(events) == 1
    assert events[0]["cell_id"] == "186C60E"
    assert events[0]["pcid"] == 277
    assert events[0]["previous_cell_id"] == "186C60D"
    assert events[0]["previous_pcid"] == 276


def test_ca_change_event():
    col, emitter = _collector()
    html = fixture("cellular.html")
    col._poll_cellular(html)

    extra = (
        '<tr id="cbi-table-23"><td><div id="cbi-table-23-content">'
        '<p class="form-control-static hidden-xs">SCC1</p></div></td>'
        '<td><div id="cbi-table-23-data">'
        '<p class="form-control-static hidden-xs">LTE BAND 3 / 20MHz</p>'
        '</div></td></tr>'
    )
    col._poll_cellular(html.replace("</tbody>", extra + "</tbody>", 1))

    events = [p for t, p, _ in emitter.published if t == "events/ca_change"]
    assert len(events) == 1
    assert events[0]["ca_count"] == 3
    assert events[0]["scc_count"] == 2
    assert events[0]["previous_ca_count"] == 2
    assert events[0]["scc_list"][-1] == "LTE BAND 3 / 20MHz"


def test_usage_config_numeric_fields():
    col, emitter = _collector()
    col._poll_usage_config(fixture("config_data.html"))
    state = [p for t, p, _ in emitter.published if t == "state/usage_config"][-1]
    assert state["monthly_stats_enabled"] is False
    assert state["monthly_limit_bytes"] == 0
    assert state["monthly_allowance_bytes"] == 10_000_000_000
    assert state["monthly_used_bytes"] == 307_180_000_000
    assert state["total_used_bytes"] == 4_382_990_000_000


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

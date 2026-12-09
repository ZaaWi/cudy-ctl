"""End-to-end smoke test: replay saved probe captures through the Collector
with a stub router client and a capturing sink.
"""
import pytest
from collections import defaultdict

from tests import fixture

from cudy_ctl.client import ALLOWED_PATHS, ReadOnlyRouterClient, SafetyViolation, query_path
from cudy_ctl.collector import Collector, fast_endpoints, slow_endpoints


class CapturingSink:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def emit_sample(self, sample):
        self.published.append((f"telemetry/{sample.metric}", sample.payload()))

    def emit_state(self, snapshot):
        self.published.append((f"state/{snapshot.area}", snapshot.payload()))

    def emit_event(self, event):
        self.published.append((f"events/{event.kind}", event.payload()))

    def healthy(self) -> bool:
        return True


class StubRouter:
    def __init__(self) -> None:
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


def _collector(**kwargs):
    sink = CapturingSink()
    return Collector(StubRouter(), (sink,), **kwargs), sink


def _by_area(emitter):
    topics = defaultdict(list)
    for topic, payload in emitter.published:
        topics[topic].append(payload)
    return topics


def test_telemetry_topics_published():
    col, emitter = _collector()
    col._run_batch(fast_endpoints(), "fast")
    topics = {t for t, _ in emitter.published}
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


def test_devices_seed_without_join_flood_on_first_poll():
    col, emitter = _collector()
    col._poll_devices(fixture("devlist.html"))

    kinds = {t for t, _ in emitter.published if t.startswith("events/")}
    assert kinds == set(), "first poll must seed clients.map without replaying joins"
    assert len(col.state.get("clients.map")) == 4

    by = _by_area(emitter)
    state = by["state/clients"][0]
    assert state["count"] == 4
    assert state["clients"][0]["mac"] == "02:00:00:00:00:01"

    # A second identical poll is a no-op for the event timeline.
    col._poll_devices(fixture("devlist.html"))
    kinds = {t for t, _ in emitter.published if t.startswith("events/")}
    assert kinds == set()


def test_devices_emit_join_after_seed_and_leave_with_identity():
    col, emitter = _collector()
    empty = '<table class="cbi-table"></table>'
    devices = fixture("devlist.html")
    col._poll_devices(empty)
    col._poll_devices(devices)
    col._poll_devices(empty)
    assert not _by_area(emitter)["events/client_join"]
    col._poll_devices(devices)
    assert not _by_area(emitter)["events/client_join"]
    col._poll_devices(devices)
    joins = [p for t, p in emitter.published if t == "events/client_join"]
    assert len(joins) == 4
    assert {j["mac"] for j in joins} == {
        "02:00:00:00:00:01", "02:00:00:00:00:09", "02:00:00:00:00:08", "02:00:00:00:00:02"
    }

    col._poll_devices(empty)
    col._poll_devices(devices)
    col._poll_devices(empty)
    assert not _by_area(emitter)["events/client_leave"]
    col._poll_devices(empty)
    leaves = {p["mac"]: p for t, p in emitter.published if t == "events/client_leave"}
    assert len(leaves) == 4
    assert leaves["02:00:00:00:00:01"]["hostname"] == "example-client-1"
    assert leaves["02:00:00:00:00:01"]["ip"] == "192.0.2.132"


def test_sub_minute_reconnect_detected_by_counter_regression():
    col, emitter = _collector()
    html = fixture("cellular.html")
    col._poll_cellular(html)
    # Same connected boolean, but the modem's connected timer restarted: a PDP
    # drop + re-attach happened between the two 60s polls.
    reset = html.replace("02:05:46", "00:00:10")
    assert reset != html
    col._poll_cellular(reset)

    events = [p for t, p in emitter.published if t == "events/connectivity"]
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

    events = [p for t, p in emitter.published if t == "events/reboot"]
    assert len(events) == 1
    assert events[0]["previous_uptime"] == 1 * 3600 + 53 * 60 + 11
    assert events[0]["uptime"] == 60


def test_wireless_publishes_both_radios():
    col, emitter = _collector()
    col._run_batch(slow_endpoints(), "slow")
    wireless = [p for t, p in emitter.published if t == "state/wireless"][-1]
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

    events = [p for t, p in emitter.published if t == "events/cell_change"]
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

    events = [p for t, p in emitter.published if t == "events/ca_change"]
    assert len(events) == 1
    assert events[0]["ca_count"] == 3
    assert events[0]["scc_count"] == 2
    assert events[0]["previous_ca_count"] == 2
    assert events[0]["scc_list"][-1] == "LTE BAND 3 / 20MHz"


def test_usage_config_numeric_fields():
    col, emitter = _collector()
    col._poll_usage_config(fixture("config_data.html"))
    state = [p for t, p in emitter.published if t == "state/usage_config"][-1]
    assert state["monthly_stats_enabled"] is False
    assert state["monthly_limit_bytes"] == 0
    assert state["monthly_allowance_bytes"] == 10_000_000_000
    assert state["monthly_used_bytes"] == 307_180_000_000
    assert state["total_used_bytes"] == 4_382_990_000_000


def test_all_paths_allowed_or_guard_ok():
    col, emitter = _collector()
    for endpoint in fast_endpoints() + slow_endpoints():
        path, _ = endpoint
        assert path in ALLOWED_PATHS
        col.client.get(query_path(path, endpoint[1]))


@pytest.mark.parametrize("path", [
    "admin/system/reboot", "/admin/system/status", "admin/system/status/../reboot",
    "admin/system/status?reboot=1", "admin/network/gcom/status?iface=4g&iface=wan",
    "admin/network/gcom/status?iface=4g%26reboot=1", "admin/system/status#fragment",
])
def test_nonallowlisted_path_rejected(path):
    client = ReadOnlyRouterClient("http://router.invalid", "admin", "example", request_interval=0)
    with pytest.raises(SafetyViolation):
        client.get(path)

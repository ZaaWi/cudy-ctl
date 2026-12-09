import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from cudy_ctl.cli import main
from cudy_ctl.collector import Collector, fast_endpoints
from cudy_ctl.models import DeviceProfile
from cudy_ctl.sinks.prometheus import PrometheusSink
from tests import fixture
from tests.test_collector import StubRouter, _collector


def test_empty_pages_never_mark_a_fast_poll_successful():
    col, _ = _collector()
    col.client.get = lambda path: "<html>Login required</html>"
    assert not col._run_batch(fast_endpoints(), "fast")


def test_failover_event_uses_target_and_gateway():
    col, sink = _collector()
    col._poll_routes(fixture("routes.html"))
    col._poll_routes(fixture("routes.html").replace("198.51.100.184", "192.0.2.254"))
    events = [p for t, p in sink.published if t == "events/wan_failover"]
    assert len(events) == 1
    assert events[0]["gateway"] == "192.0.2.254"


def test_health_http_and_stalled_workers():
    col, _ = _collector()
    sink = PrometheusSink("127.0.0.1:0", status=col.status)
    sink.connect()
    base = f"http://127.0.0.1:{sink.port}"
    try:
        with urllib.request.urlopen(base + "/healthz") as response:
            assert json.load(response)["alive"]
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(base + "/readyz")
        assert error.value.code == 503
        col._last_fast_ok = col._last_slow_ok = time.time()
        with urllib.request.urlopen(base + "/readyz") as response:
            assert json.load(response)["ready"]
        col._last_slow_ok = 0
        assert not col.status()["ready"]
        col._progress["fast"] = time.monotonic() - 400
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(base + "/healthz")
        assert error.value.code == 503
    finally:
        sink.close()


def test_dead_poll_thread_fails_liveness():
    col, _ = _collector()
    col._threads = [threading.Thread(target=lambda: None)]
    assert not col.status()["alive"]


@pytest.mark.parametrize("changes", [{"fast_seconds": 0}, {"slow_seconds": float("nan")}])
def test_bad_poll_configuration_fails_at_startup(changes):
    with pytest.raises(ValueError):
        _collector(**changes)


def test_profile_controls_router_interfaces_and_radio_aliases():
    profile = DeviceProfile(cellular_iface="lte0", wan_iface="uplink", wifi_ifaces=("wifi24", "wifi5"))
    col, sink = _collector(profile=profile)
    assert col.poll_once()
    assert "admin/network/gcom/status?detail=1&iface=lte0" in col.client.calls
    assert "admin/network/wan/status?detail=1&iface=uplink" in col.client.calls
    wireless = [p for t, p in sink.published if t == "state/wireless"][-1]
    assert wireless["wlan24"]["iface"] == "wifi24"
    assert wireless["wlan5"]["iface"] == "wifi5"


@pytest.mark.parametrize("opt_in", [False, True])
def test_status_cli_pii_and_read_subset(monkeypatch, capsys, opt_in):
    router = StubRouter()
    monkeypatch.setattr("cudy_ctl.cli.ReadOnlyRouterClient", lambda *args: router)
    monkeypatch.setenv("CUDY_BASE_URL", "http://router.invalid")
    monkeypatch.setenv("CUDY_PASSWORD", "example")
    args = ["status", "--area", "cellular", "--format", "jsonl"]
    if opt_in:
        args.append("--no-redact-pii")
    assert main(args) == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    state, = [p for p in records if p["type"] == "state"]
    assert state["name"] == "cellular"
    assert ({"imei", "imsi", "iccid"} & state.keys()) == ({"imei", "imsi", "iccid"} if opt_in else set())
    assert router.calls == ["admin/network/gcom/status?detail=1&iface=4g"]


def test_delivery_failure_keeps_other_sinks_and_fails_batch():
    col, good = _collector()
    class BrokenSink:
        def emit_sample(self, sample):
            raise OSError("unavailable")

        def emit_state(self, snapshot):
            raise OSError("unavailable")

    col = Collector(col.client, [BrokenSink(), good])
    assert not col._run_batch(fast_endpoints(), "fast")
    assert any(topic == "state/cellular" for topic, _ in good.published)

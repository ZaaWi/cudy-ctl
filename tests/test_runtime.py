import json
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import MagicMock

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from cudy_collector import Config
from cudy_collector.collector import FAST_ENDPOINTS
from cudy_collector.mqtt import PahoEmitter, PublishError, make_emitter
from cudy_collector.session import RouterClient
from tests import fixture
from tests.test_collector import _collector


def test_paho_v2_connect_and_disconnect():
    emitter = PahoEmitter("unused", 1883, "user", "password", "cudy")
    emitter._client = MagicMock()
    emitter._client.is_connected.return_value = True
    emitter._on_connect(None, None, None, ReasonCode(PacketTypes.CONNACK, "Success"))
    assert emitter.connected()
    emitter._on_disconnect(None, None, None, ReasonCode(PacketTypes.DISCONNECT, "Normal disconnection"))
    assert not emitter.connected()


def test_publish_requires_connection_ack_and_bounded_payload():
    emitter = PahoEmitter("unused", 1883, "user", "password", "cudy")
    with pytest.raises(PublishError, match="disconnected"):
        emitter.publish("telemetry/rsrp", {"value": -70})
    emitter._client = MagicMock()
    emitter._connected.set()
    info = emitter._client.publish.return_value
    info.rc = 0
    info.is_published.return_value = False
    with pytest.raises(PublishError, match="timed out"):
        emitter.publish("telemetry/rsrp", {"value": -70})
    info.is_published.return_value = True
    emitter.publish("telemetry/rsrp", {"value": -70})
    info.wait_for_publish.assert_called_with(timeout=5.0)
    with pytest.raises(PublishError, match="exceeds"):
        emitter.publish("state/clients", {"clients": "x" * 4096})


def test_missing_paho_does_not_report_dry_run_success(monkeypatch):
    monkeypatch.setattr("cudy_collector.mqtt.mqtt", None)
    with pytest.raises(RuntimeError, match="required"):
        make_emitter(Config())


def test_login_html_triggers_reauthentication():
    client = RouterClient("http://unused", "admin", "password", {"status"})
    client._request = MagicMock(side_effect=[(200, '<input name="luci_password">'), (200, "valid status")])
    client.login = MagicMock(return_value=True)
    assert client.get("status", backoff=0) == "valid status"
    client.login.assert_called_once()


def test_empty_pages_never_mark_a_fast_poll_successful():
    col, _ = _collector()
    col.client.get = lambda path: "<html>Login required</html>"
    assert not col._run_batch(FAST_ENDPOINTS, "fast")


def test_failover_event_uses_target_and_gateway():
    col, emitter = _collector()
    col._poll_routes(fixture("routes.html"))
    col._poll_routes(fixture("routes.html").replace("10.160.96.184", "192.168.10.254"))
    events = [p for t, p, _ in emitter.published if t == "events/wan_failover"]
    assert len(events) == 1
    assert events[0]["gateway"] == "192.168.10.254"


def test_large_snapshot_is_explicitly_truncated():
    col, emitter = _collector()
    clients = [{"hostname": "x" * 100, "mac": str(i)} for i in range(100)]
    col._state("clients", {"clients": clients, "count": len(clients)})
    _, payload, retained = emitter.published[-1]
    assert retained and payload["truncated"]
    assert payload["count"] == payload["total_clients"] == 100
    assert len(json.dumps(payload, separators=(",", ":")).encode()) <= 4096
    assert len(clients) == 100


def test_health_http_and_stalled_workers():
    col, _ = _collector()
    col.config.health_port = 0
    col.start_health()
    base = f"http://127.0.0.1:{col._httpd.server_port}"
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
        col.stop_health()


def test_dead_poll_thread_fails_liveness():
    col, _ = _collector()
    col._threads = [threading.Thread(target=lambda: None)]
    assert not col.status()["alive"]


@pytest.mark.parametrize("changes", [{"mqtt_password": ""}, {"fast_seconds": 0},
                                    {"slow_seconds": float("nan")}, {"qos": 0},
                                    {"topic_prefix": "pi"}])
def test_bad_production_config_fails_at_startup(changes):
    args = dict(password="router", mqtt_user="cudy", mqtt_password="broker")
    args.update(changes)
    with pytest.raises(ValueError):
        Config(**args).validate()

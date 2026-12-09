import io
import json
import re
import urllib.error
import urllib.request
from unittest.mock import MagicMock

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from cudy_ctl import MetricSample, RouterEvent, StateSnapshot
from cudy_ctl.cli import _mqtt
from cudy_ctl.collector import Collector
from cudy_ctl.sinks.mqtt import MqttSink, PublishError
from cudy_ctl.sinks.prometheus import PrometheusSink
from cudy_ctl.sinks.stdout import StdoutSink
from tests import fixture
from tests.test_collector import StubRouter


def mqtt_mock(**kwargs):
    sink = MqttSink("broker.invalid", **kwargs)
    sink._client = MagicMock()
    sink._connected.set()
    sink._client.publish.return_value.rc = 0
    sink._client.publish.return_value.is_published.return_value = True
    return sink


def published(sink):
    return [
        (call.args[0], json.loads(call.args[1]), call.kwargs)
        for call in sink._client.publish.call_args_list
    ]


def test_paho_v2_connect_and_disconnect():
    sink = MqttSink("broker.invalid")
    sink._client = MagicMock()
    sink._on_connect(None, None, None, ReasonCode(PacketTypes.CONNACK, "Success"))
    assert sink.healthy()
    sink._on_disconnect(None, None, None, ReasonCode(PacketTypes.DISCONNECT, "Normal disconnection"))
    assert not sink.healthy()


def test_publish_requires_connection_ack_and_bounded_payload():
    sink = mqtt_mock(max_payload_bytes=4096)
    sample = MetricSample("rsrp", 1000, -70, "dBm")
    sink._connected.clear()
    with pytest.raises(PublishError, match="disconnected"):
        sink.emit_sample(sample)
    sink._connected.set()
    info = sink._client.publish.return_value
    info.is_published.return_value = False
    with pytest.raises(PublishError, match="timed out"):
        sink.emit_sample(sample)
    info.is_published.return_value = True
    sink.emit_sample(sample)
    info.wait_for_publish.assert_called_with(timeout=5.0)
    with pytest.raises(PublishError, match="exceeds"):
        sink.emit_state(StateSnapshot("clients", 1000, {"clients": "x" * 4096}))


def test_missing_paho_is_reported(monkeypatch):
    monkeypatch.setattr("cudy_ctl.sinks.mqtt.mqtt", None)
    with pytest.raises(RuntimeError, match="requires cudy-ctl"):
        MqttSink("broker.invalid")


@pytest.mark.parametrize("options", [
    {"qos": 3}, {"port": 0}, {"max_payload_bytes": -1}, {"prefix": "cudy/+"}, {"password": "example"},
])
def test_invalid_mqtt_config_fails_at_startup(options):
    with pytest.raises(ValueError):
        MqttSink("broker.invalid", **options)


def test_mqtt_env_config_and_optional_tls(monkeypatch):
    client_factory = MagicMock()
    monkeypatch.setattr("cudy_ctl.sinks.mqtt.mqtt.Client", client_factory)
    for key, value in {
        "HOST": "broker.invalid", "USERNAME": "user", "PASSWORD": "example", "TLS": "true",
        "CA_FILE": "/ca.pem", "TOPIC_PREFIX": "site/router", "CLIENT_ID": "router-one",
        "MAX_PAYLOAD_BYTES": "4096",
    }.items():
        monkeypatch.setenv(f"CUDY_MQTT_{key}", value)
    sink = _mqtt()
    assert sink.prefix == "site/router"
    assert sink.max_payload_bytes == 4096
    assert client_factory.call_args.kwargs["client_id"] == "router-one"
    client_factory.return_value.username_pw_set.assert_called_once_with("user", "example")
    client_factory.return_value.tls_set.assert_called_once_with(ca_certs="/ca.pem")
    sink.connect()
    client_factory.return_value.connect_async.assert_called_once_with("broker.invalid", 8883, keepalive=30)


def test_pi_mix_mqtt_wire_contract(monkeypatch):
    sink = mqtt_mock(prefix="cudy", qos=1, max_payload_bytes=4096)
    collector = Collector(StubRouter(), [sink])
    monkeypatch.setattr("cudy_ctl.collector._now", lambda: 1700000000)
    assert collector.poll_once()
    collector._poll_cellular(fixture("cellular.html").replace("02:05:46", "00:00:10"))
    records = published(sink)
    assert all(len(call.args[1]) <= 4096 for call in sink._client.publish.call_args_list)
    assert all(re.fullmatch(r"cudy/(telemetry|state|events)/[^/]+", topic) for topic, _, _ in records)
    assert all(opts == {"qos": 1, "retain": topic.startswith("cudy/state/")} for topic, _, opts in records)
    state_areas = {
        "cellular", "usage", "interfaces", "clients", "mesh", "mesh_nodes", "lan", "wan",
        "wireless", "system", "arp", "routes", "usage_config",
    }
    assert {topic for topic, _, _ in records if "/state/" in topic} == {f"cudy/state/{area}" for area in state_areas}
    metrics = {
        "rssi", "rsrp", "rsrq", "sinr", "band", "ul_bandwidth", "dl_bandwidth", "connected",
        "pcid", "cell_id_num", "ca_count", "scc_count", "session_traffic_bytes",
        "current_bytes", "monthly_bytes", "total_bytes", "clients_count",
    }
    metrics.update(
        f"{iface}_{direction}_{unit}"
        for iface in ("wlan24", "wlan5", "lan", "cellular")
        for direction in ("rx", "tx") for unit in ("bytes", "pkts")
    )
    assert {topic for topic, _, _ in records if "/telemetry/" in topic} == {
        f"cudy/telemetry/{metric}" for metric in metrics
    }
    for topic, payload, _ in records:
        assert payload["ts"] == 1700000000
        if "/telemetry/" in topic:
            assert payload.keys() == {"ts", "value", "unit"}
            assert type(payload["value"]) in (int, float)
            assert isinstance(payload["unit"], str)
    by_topic = {topic: payload for topic, payload, _ in records}
    assert by_topic["cudy/telemetry/connected"]["value"] == 1
    assert {"Cellular", "LAN", "wlan24", "wlan5", "ts"} == by_topic["cudy/state/interfaces"].keys()
    assert {"rxbytes", "txbytes"} <= by_topic["cudy/state/interfaces"]["Cellular"].keys()
    assert {"ts", "clients", "count"} == by_topic["cudy/state/clients"].keys()
    assert {"mac", "hostname", "up_kbps", "down_kbps"} <= by_topic["cudy/state/clients"]["clients"][0].keys()
    assert {"imsi", "imei", "iccid"}.isdisjoint(by_topic["cudy/state/cellular"])
    event = by_topic["cudy/events/connectivity"]
    assert re.fullmatch("[0-9a-f]{32}", event.pop("id"))
    assert event == {
        "ts": 1700000000, "kind": "connectivity", "state": "up", "previous": "down",
        "reason": "counter_reset", "public_ip": by_topic["cudy/state/cellular"]["public_ip"],
        "cell_id": by_topic["cudy/state/cellular"]["cell_id"],
    }


def test_mqtt_truncation_does_not_affect_other_sinks():
    mqtt = mqtt_mock(max_payload_bytes=4096)
    stream = io.StringIO()
    stdout = StdoutSink(stream=stream)
    clients = [{"hostname": "x" * 100, "mac": str(i)} for i in range(100)]
    collector = Collector(StubRouter(), [mqtt, stdout])
    collector._state("clients", {"clients": clients, "count": len(clients)})
    _, payload, opts = published(mqtt)[0]
    assert opts["retain"] and payload["truncated"]
    assert payload["count"] == payload["total_clients"] == 100
    assert payload["clients"] == clients[:len(payload["clients"])]
    assert len(mqtt._client.publish.call_args.args[1]) <= 4096
    assert json.loads(stream.getvalue())["clients"] == clients
    unlimited = mqtt_mock()
    unlimited.emit_state(StateSnapshot("clients", 1000, {"clients": clients}))
    assert len(unlimited._client.publish.call_args.args[1]) > 4096


@pytest.mark.parametrize("format", ["jsonl", "table"])
def test_stdout_formats(format):
    stream = io.StringIO()
    sink = StdoutSink(format, stream=stream)
    sink.emit_sample(MetricSample("rsrp", 1000, -70, "dBm"))
    sink.emit_state(StateSnapshot("cellular", 1010, {"connected": True}))
    sink.emit_event(RouterEvent("connectivity", 1020, {"state": "up"}, "example"))
    lines = stream.getvalue().splitlines()
    assert len(lines) == 3
    if format == "jsonl":
        assert json.loads(lines[0]) == {
            "type": "telemetry", "name": "rsrp", "ts": 1000, "value": -70, "unit": "dBm",
        }
        assert json.loads(lines[1])["connected"] is True
        assert json.loads(lines[2])["id"] == "example"
    else:
        assert "rsrp" in lines[0] and "-70 dBm" in lines[0]
        assert "connected=true" in lines[1]
        assert "connectivity" in lines[2]


def test_prometheus_standalone_metrics_and_endpoints():
    sink = PrometheusSink("127.0.0.1:0")
    sink.connect()
    base = f"http://127.0.0.1:{sink.port}"
    try:
        with urllib.request.urlopen(base + "/healthz") as response:
            assert json.load(response) == {"alive": True, "ready": False}
        with pytest.raises(urllib.error.HTTPError, match="503"):
            urllib.request.urlopen(base + "/readyz")
        sink.emit_sample(MetricSample("rsrp", 1000, -70, "dBm"))
        with urllib.request.urlopen(base + "/readyz") as response:
            assert json.load(response)["ready"] is True
        with urllib.request.urlopen(base + "/metrics") as response:
            assert response.headers.get_content_type() == "text/plain"
            assert response.read() == b"# TYPE cudy_rsrp gauge\ncudy_rsrp -70\n"
        with pytest.raises(urllib.error.HTTPError, match="404"):
            urllib.request.urlopen(base + "/other")
    finally:
        sink.close()
    assert not sink.healthy()

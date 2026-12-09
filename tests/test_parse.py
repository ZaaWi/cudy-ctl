import pytest

from tests import fixture

from cudy_ctl import parsers as parse


def test_cellular_status():
    c = parse.parse_cellular_status(fixture("cellular.html"))
    assert c["connected"] is True
    assert c["network_type"] == "LTT LTT4G 4G"
    assert c["public_ip"] == "203.0.113.208"
    assert c["ip_address"] == "198.51.100.183"
    assert {"imsi", "imei", "iccid"}.isdisjoint(c)
    assert c["mode"] == "FDD"
    assert c["mcc"] == "606"
    assert c["mnc"] == "03"
    assert c["cell_id"] == "186C60D"
    assert c["pcid"] == 276
    assert c["band"] == 7
    assert c["ul_bandwidth_mhz"] == 20
    assert c["dl_bandwidth_mhz"] == 20
    assert c["rsrp"] == -74
    assert c["rsrq"] == -15
    assert c["sinr"] == 15
    assert c["rssi"] == 31
    assert c["cell_id_num"] == int("186C60D", 16)
    assert c["scc_list"] == ["LTE BAND 7\n/ 20MHz"]
    assert c["scc_count"] == 1
    assert c["ca_count"] == 2
    assert c["connected_seconds"] == 2 * 3600 + 5 * 60 + 46
    assert c["upload_bytes"] == 76_120_000
    assert c["download_bytes"] == 101_960_000
    assert c["session_traffic_bytes"] == 178_080_000


def test_cellular_sensitive_fields_opt_in():
    unredacted = parse.parse_cellular_status(fixture("cellular.html"), redact_pii=False)
    assert unredacted["imsi"] == "001010000000001"
    assert unredacted["imei"] == "000000000000001"
    assert unredacted["iccid"] == "8901000000000000001F"


def test_parse_cell_id_num():
    assert parse._parse_cell_id_num("186C60D") == int("186C60D", 16)
    assert parse._parse_cell_id_num("0x186C60D") == int("186C60D", 16)
    # Cudy always renders the E-UTRAN Cell ID in hex, even when every digit
    # happens to be 0-9.
    assert parse._parse_cell_id_num("1234567") == int("1234567", 16)
    assert parse._parse_cell_id_num("101234") == int("101234", 16)
    assert parse._parse_cell_id_num("12345") == int("12345", 16)
    # An explicit decimal marker overrides the hex default.
    assert parse._parse_cell_id_num("0d12345") == 12345
    assert parse._parse_cell_id_num("dec:12345") == 12345
    assert parse._parse_cell_id_num("") is None
    assert parse._parse_cell_id_num("not-a-cell") is None


def test_parse_hms_supports_day_prefix():
    assert parse._parse_hms("26 Day 18:10:45") == 26 * 86400 + 18 * 3600 + 10 * 60 + 45
    assert parse._parse_hms("22 Day 00:04:03") == 22 * 86400 + 4 * 60 + 3
    assert parse._parse_hms("1 Days 2:03:04") == 86400 + 2 * 3600 + 3 * 60 + 4
    assert parse._parse_hms("02:05:46") == 2 * 3600 + 5 * 60 + 46
    assert parse._parse_hms("") is None
    assert parse._parse_hms("not a duration") is None


def test_cellular_multiple_scc_rows():
    extra = (
        '<tr id="cbi-table-23"><td><div id="cbi-table-23-content">'
        '<p class="form-control-static hidden-xs">SCC1</p></div></td>'
        '<td><div id="cbi-table-23-data">'
        '<p class="form-control-static hidden-xs">LTE BAND 3 / 20MHz</p>'
        '</div></td></tr>'
    )
    html = fixture("cellular.html").replace("</tbody>", extra + "</tbody>", 1)
    c = parse.parse_cellular_status(html)
    assert c["scc_list"] == ["LTE BAND 7\n/ 20MHz", "LTE BAND 3 / 20MHz"]
    assert c["scc_count"] == 2
    assert c["ca_count"] == 3


@pytest.mark.parametrize(("value", "expected"), [
    ("0 B", 0),
    ("42 B", 42),
    ("123", 123),
    (" 1.25kb ", 1_250),
    ("1.25 MB", 1_250_000),
    ("307.19 GB", 307_190_000_000),
    ("1.25 TB", 1_250_000_000_000),
    ("1.25 KiB", 1_280),
    ("1.25 MiB", 1_310_720),
    ("1.25 GiB", 1_342_177_280),
    ("1.25 TiB", 1_374_389_534_720),
    (".1 KiB", 102),
    ("1.5 B", 2),
    ("2.5 B", 2),
    ("9007199254740993 B", 9_007_199_254_740_993),
])
def test_size_to_bytes(value, expected):
    assert parse.size_to_bytes(value) == expected


@pytest.mark.parametrize("value", [
    "", " ", "-", ".", "1.2.3 GB", "-1 B", "GB", "1 XB", "1 MB/s", "1 GB extra",
])
def test_size_to_bytes_rejects_invalid_text(value):
    assert parse.size_to_bytes(value) is None


def test_statistics():
    assert parse.parse_statistics(fixture("statistics.html")) == {
        "current_bytes": 136_560_000,
        "monthly_bytes": 307_190_000_000,
        "total_bytes": 4_383_000_000_000,
    }


def test_ifstat():
    stats = parse.ifstat(fixture("ifstat.html"))
    # WLAN rows are keyed by radio position, not by the rendered SSID/index.
    assert set(stats) == {"wlan24", "wlan5", "LAN", "Cellular"}
    wlan24 = stats["wlan24"]
    assert wlan24["name"] == "~${WN001}"
    assert wlan24["label"] == "WLAN 2.4G"
    assert wlan24["section"] == "WLAN"
    assert wlan24["idx"] == 0
    wlan5 = stats["wlan5"]
    assert wlan5["name"] == "1"
    assert wlan5["label"] == "WLAN 5G"
    assert wlan5["idx"] == 1
    lan = stats["LAN"]
    assert lan["txbytes"] == 83990938
    assert lan["rxbytes"] == 71447011
    assert lan["section"] == "LAN"
    cell = stats["Cellular"]
    assert cell["txbytes"] == 77887348
    assert cell["rxbytes"] == 102834441


def test_ifstat_wlan_names_do_not_change_metric_keys():
    # A Wi-Fi SSID change must not rename the telemetry series.
    html = fixture("ifstat.html").replace("~${WN001}", "HomeWifi").replace(">1<", ">HomeWifi5G<")
    stats = parse.ifstat(html)
    assert set(stats) == {"wlan24", "wlan5", "LAN", "Cellular"}
    assert stats["wlan24"]["name"] == "HomeWifi"
    assert stats["wlan24"]["label"] == "WLAN 2.4G"
    assert stats["wlan5"]["name"] == "HomeWifi5G"
    assert stats["wlan5"]["label"] == "WLAN 5G"


def _kv_row(idx: int, label: str, value: str) -> str:
    return (
        f'<tr id="cbi-table-{idx}"><td><div id="cbi-table-{idx}-content">'
        f'<p class="form-control-static hidden-xs">{label}</p></div></td>'
        f'<td><div id="cbi-table-{idx}-data">'
        f'<p class="form-control-static hidden-xs">{value}</p></div></td></tr>'
    )


def test_kv_values_skips_placeholder_rows():
    html = "".join([
        _kv_row(1, "SCC", "-"),
        _kv_row(2, "SCC1", "---"),
        _kv_row(3, "SCC2", "None"),
        _kv_row(4, "SCC3", "N/A"),
        _kv_row(5, "SCC4", "LTE BAND 7 / 20MHz"),
    ])
    assert parse.kv_values(html, "SCC") == ["LTE BAND 7 / 20MHz"]


def test_cellular_inactive_scc_placeholder_is_not_a_carrier():
    import re
    html = re.sub(
        r'(<div id="cbi-table-22-data">.*?)LTE BAND 7\s*/\s*20MHz',
        r"\1-",
        fixture("cellular.html"),
        count=1,
        flags=re.S,
    )
    c = parse.parse_cellular_status(html)
    assert c["scc_list"] == []
    assert c["scc_count"] == 0
    assert c["ca_count"] == 1


def test_devlist():
    clients = parse.parse_devices(fixture("devlist.html"))
    assert len(clients) == 4
    first = clients[0]
    assert first["hostname"] == "example-client-1"
    assert first["conn_type"] == "Wired"
    assert first["ip"] == "192.0.2.132"
    assert first["mac"] == "02:00:00:00:00:01"
    assert first["up_kbps"] == 360.11
    assert first["down_kbps"] == 52.18
    assert first["internet"] is True
    assert first["online_seconds"] == 1 * 3600 + 37 * 60 + 57
    # 2.4G WiFi client with signal
    second = clients[1]
    assert second["signal"] == 46
    assert second["conn_type"] == "2.4G WiFi"


def test_arp():
    entries = parse.parse_arp(fixture("arp.html"))
    assert len(entries) == 5
    first = entries[0]
    assert first["ip"] == "192.0.2.189"
    assert first["mac"] == "02:00:00:00:00:08"
    assert first["interface"] == "br-lan"


def test_routes():
    routes = parse.parse_ip4routes(fixture("routes.html"))
    assert routes[0]["network"] == "4g"
    assert routes[0]["target"] == "0.0.0.0/0"
    assert routes[0]["gateway"] == "198.51.100.184"
    assert routes[0]["metric"] == "40"
    assert routes[0]["table_name"] == "main"


def test_mesh_status():
    m = parse.parse_mesh_status(fixture("mesh_status.html"))
    assert m["device_name"] == "ExampleMesh"
    assert m["mesh_units"] == "1"
    assert m["role"] == "SOLE"


def test_mesh_clients():
    nodes = parse.parse_mesh_clients(fixture("mesh_clients.json"))
    assert len(nodes) == 1
    n = nodes[0]
    assert n["name"] == "ExampleMesh"
    assert n["ipaddr"] == "192.0.2.1"
    assert n["model"] == "R20"
    assert n["board"] == "LT18"
    assert n["firmware"] == "2.1.10"
    assert n["parent_hop"] == "1"


def test_system():
    s = parse.parse_system_status(fixture("system.html"))
    assert s["firmware"] == "2.1.10 DE"
    assert s["uptime_seconds"] == 1 * 3600 + 53 * 60 + 11
    assert s["local_time"] == "2026-09-13 18:22:09"


def test_system_uptime_with_day_prefix():
    html = fixture("system.html").replace("01:53:11", "26 Day 18:10:45")
    s = parse.parse_system_status(html)
    assert s["uptime_seconds"] == 26 * 86400 + 18 * 3600 + 10 * 60 + 45


def test_wan_not_connected():
    w = parse.parse_wan_status(fixture("wan.html"))
    assert w["protocol"] == "DHCP client"
    assert w["connected"] is False
    assert w["status_word"] == "Not connected"


def test_lan():
    l = parse.parse_lan_status(fixture("lan.html"))
    assert l["ip"] == "192.0.2.1"
    assert l["mac"] == "02:00:00:00:00:04"


def test_wireless():
    w = parse.parse_wireless_status(fixture("wireless.html"))
    assert w["ssid"] == "~${WN001}"
    assert w["channel"] == "8"


def test_config_data():
    cfg = parse.parse_config_data(fixture("config_data.html"))
    assert cfg.get("SIM Slot") == "1"
    assert cfg.get("Total Allowance") == "10"
    assert cfg.get("Monthly Allowance") == "10"
    assert cfg.get("Usage Alert") == "90"
    assert cfg["Total Used"] == "4382.99 GB"
    assert cfg["Monthly Used"] == "307.18 GB"
    assert cfg["Total Allowance Unit"] == "GB"


def test_config_selected_sim_and_duplicate_labels():
    html = '''<select id="cbid.network.4g.data_simslot">
      <option value="1">1</option><option value="2" selected>2</option></select>
      <input id="cbid.network.4g.total_limit1" value="1">
      <input id="cbid.network.4g.total_limit2" value="0">
      <input id="cbid.network.4g.monthly_limit2" value="1">
      <input value="20" id="cbid.network.4g.total_allow2.tvalue">
      <input id="cbid.network.4g.monthly_allow2.tvalue" value="5">'''
    cfg = parse.parse_config_data(html)
    assert cfg["SIM Slot"] == "2"
    assert cfg["Total Limit"] == "0"
    assert cfg["Monthly Limit"] == "1"
    assert cfg["Total Allowance"] == "20"
    assert cfg["Monthly Allowance"] == "5"

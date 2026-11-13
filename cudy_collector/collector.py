"""Collector orchestration: read-only LuCI polling -> MQTT cudy/#.

Safety model
------------
* A hard allowlist of GET endpoints is defined below. RouterClient.get() refuses
  any path not on it, so mutating pages (apply/toggle/sms/reboot) can never be hit.
* The MQTT side publishes only under the configured prefix (default `cudy`).

Polling cadence
---------------
* fast set  (~60s): cellular status detail, data statistics, per-interface
  counters, per-client live rates
* slow set  (~300s): mesh status + clients, wan/lan/wireless, system, arp,
  ip4routes, usage config snapshot
"""
from __future__ import annotations

import logging
import json
import re
import signal
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

import cudy_collector.parse as parse
from cudy_collector import Config, StateStore
from cudy_collector.mqtt import BaseEmitter, encode_payload, make_emitter
from cudy_collector.session import RouterClient

LOG = logging.getLogger("cudy.collector")

# Read-only allowlist: every path we are permitted to GET. Nothing else.
ALLOWED_PATHS = {
    "admin/network/gcom/status",          # detail=1&iface=4g
    "admin/network/gcom/statistics",      # iface=4g
    "admin/system/status/ifstat",
    "admin/network/devices/devlist",      # detail=1
    "admin/network/mesh/status",
    "admin/network/mesh/clients",         # clients=all  (JSON)
    "admin/network/lan/status",           # detail=1
    "admin/network/wan/status",           # detail=1&iface=wan
    "admin/network/wireless/status",
    "admin/system/status",
    "admin/system/status/arp",
    "admin/system/status/ip4routes",
    "admin/network/gcom/config/data",     # embedded=&iface=4g (GET snapshot only)
}

FAST_ENDPOINTS = [
    ("admin/network/gcom/status", {"detail": "1", "iface": "4g"}),
    ("admin/network/gcom/statistics", {"iface": "4g"}),
    ("admin/system/status/ifstat", {}),
    ("admin/network/devices/devlist", {"detail": "1"}),
]

SLOW_ENDPOINTS = [
    ("admin/network/mesh/status", {}),
    ("admin/network/mesh/clients", {"clients": "all"}),
    ("admin/network/lan/status", {"detail": "1"}),
    ("admin/network/wan/status", {"detail": "1", "iface": "wan"}),
    ("admin/network/wireless/status", {"iface": "wlan00"}),
    ("admin/network/wireless/status", {"iface": "wlan10"}),
    ("admin/system/status", {}),
    ("admin/system/status/arp", {}),
    ("admin/system/status/ip4routes", {}),
    ("admin/network/gcom/config/data", {"embedded": "", "iface": "4g"}),
]


def _path(path: str, params: Dict[str, str]) -> str:
    if not params:
        return path
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    return f"{path}?{qs}"


def _now() -> int:
    return int(time.time())


class Collector:
    def __init__(self, config: Config, emitter: BaseEmitter,
                 client: Optional[RouterClient] = None) -> None:
        self.config = config
        self.emitter = emitter
        self.state = StateStore()
        self.client = client or RouterClient(
            config.base_url, config.user, config.password, ALLOWED_PATHS
        )
        self._last_fast_ok = 0.0
        self._last_slow_ok = 0.0
        self._progress = {"fast": time.monotonic(), "slow": time.monotonic()}
        self._wireless_radios: Dict[str, Dict[str, Any]] = {}
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._httpd: Optional[ThreadingHTTPServer] = None

    # ---- telemetry/state publishing helpers --------------------------------
    def _telemetry(self, metric: str, value: Any, unit: str = "") -> None:
        if value is None:
            return
        if isinstance(value, bool):
            value = int(value)
        self.emitter.publish(f"telemetry/{metric}", {"ts": _now(), "value": value, "unit": unit})

    def _state(self, area: str, fields: Dict[str, Any]) -> None:
        body = {"ts": _now()}
        body.update({k: v for k, v in fields.items() if v is not None})
        # Retained snapshots are bounded; counts describe the full population.
        lists = {k: list(v) for k, v in body.items() if isinstance(v, list)}
        body.update(lists)
        while len(encode_payload(body)) > self.config.max_payload_bytes:
            candidates = [k for k, v in lists.items() if v]
            if not candidates:
                raise ValueError(f"state/{area} exceeds payload limit")
            key = max(candidates, key=lambda k: len(encode_payload({k: lists[k]})))
            body.setdefault(f"total_{key}", len(lists[key]))
            body["truncated"] = True
            lists[key].pop()
        self.emitter.publish(f"state/{area}", body, retain=True)

    def _event(self, kind: str, fields: Dict[str, Any]) -> None:
        # Events are non-retained and may be redelivered by QoS1. A stable id
        # lets the API's Redis timeline deduplicate identical deliveries.
        body = {"id": uuid.uuid4().hex, "ts": _now(), "kind": kind}
        body.update(fields)
        self.emitter.publish(f"events/{kind}", body)

    # ---- fast poll handlers -------------------------------------------------
    def _poll_cellular(self, html: str) -> None:
        if parse.status_word(html) not in {"Connected", "Not connected", "Disconnected", "Connecting"}:
            raise ValueError("unrecognized cellular status page")
        c = parse.parse_cellular_status(html)
        connected = c["connected"]
        self._telemetry("rssi", c["rssi"])
        self._telemetry("rsrp", c["rsrp"], "dBm")
        self._telemetry("rsrq", c["rsrq"], "dB")
        self._telemetry("sinr", c["sinr"], "dB")
        self._telemetry("band", c["band"])
        self._telemetry("ul_bandwidth", c["ul_bandwidth_mhz"], "MHz")
        self._telemetry("dl_bandwidth", c["dl_bandwidth_mhz"], "MHz")
        self._telemetry("connected", connected, "")
        self._telemetry("pcid", c.get("pcid"))
        self._telemetry("cell_id_num", c.get("cell_id_num"))
        self._telemetry("ca_count", c.get("ca_count"))
        self._telemetry("scc_count", c.get("scc_count"))
        self._telemetry("session_traffic_bytes", c.get("session_traffic_bytes"), "B")
        self._state("cellular", c)

        prev_connected = self.state.previous("cellular.connected")
        prev_conn_sec = self.state.previous("cellular.connected_seconds")
        conn_sec = c.get("connected_seconds")
        if prev_connected is not None and connected != prev_connected:
            self._event("connectivity", {
                "state": "up" if connected else "down",
                "previous": "up" if prev_connected else "down",
                "public_ip": c.get("public_ip"),
                "cell_id": c.get("cell_id"),
            })
        # A PDP context drop + re-attach can complete between two 60s polls, so
        # the boolean above never changes. A monotonic regression in the modem's
        # connected timer proves the link reconnected in that window.
        if (prev_connected and connected
                and prev_conn_sec is not None and conn_sec is not None
                and conn_sec < prev_conn_sec):
            self._event("connectivity", {
                "state": "up",
                "previous": "down",
                "reason": "counter_reset",
                "public_ip": c.get("public_ip"),
                "cell_id": c.get("cell_id"),
            })
        prev_ip = self.state.previous("cellular.public_ip")
        if prev_ip is not None and c.get("public_ip") and c["public_ip"] != prev_ip:
            self._event("public_ip", {"previous": prev_ip, "current": c["public_ip"]})

        # Serving-cell and carrier-aggregation transitions. These are emitted
        # once per change and persisted by the API into a durable timeline.
        current_cell = (c.get("cell_id"), c.get("pcid"), c.get("band"))
        prev_cell = self.state.previous("cellular.cell")
        if (prev_cell is not None and current_cell != prev_cell
                and current_cell[0] and current_cell[1] is not None and current_cell[2] is not None):
            self._event("cell_change", {
                "cell_id": current_cell[0],
                "pcid": current_cell[1],
                "band": current_cell[2],
                "previous_cell_id": prev_cell[0],
                "previous_pcid": prev_cell[1],
                "previous_band": prev_cell[2],
            })
        self.state.set("cellular.cell", current_cell)

        current_ca = (c.get("ca_count"), c.get("scc_count"))
        prev_ca = self.state.previous("cellular.ca")
        if prev_ca is not None and current_ca != prev_ca and current_ca[0] is not None:
            self._event("ca_change", {
                "ca_count": current_ca[0],
                "scc_count": current_ca[1],
                "pcc": c.get("pcc"),
                "scc_list": c.get("scc_list") or [],
                "previous_ca_count": prev_ca[0],
                "previous_scc_count": prev_ca[1],
            })
        self.state.set("cellular.ca", current_ca)

        self.state.set("cellular.connected", connected)
        self.state.set("cellular.connected_seconds", conn_sec)
        self.state.set("cellular.public_ip", c.get("public_ip"))

        if connected:
            self.state.set("cellular.last_connected", _now())

    def _poll_statistics(self, html: str) -> None:
        s = parse.parse_statistics(html)
        if not any(v is not None for v in s.values()):
            raise ValueError("usage page contains no traffic values")
        self._telemetry("current_bytes", s["current_bytes"], "B")
        self._telemetry("monthly_bytes", s["monthly_bytes"], "B")
        self._telemetry("total_bytes", s["total_bytes"], "B")
        self._state("usage", s)

    def _poll_ifstat(self, html: str) -> None:
        stats = parse.ifstat(html)
        if not stats:
            raise ValueError("interface page contains no counters")
        for iface, c in stats.items():
            topic_name = re.sub(r"[^a-z0-9_]+", "_", iface.lower()).strip("_") or "iface"
            self._telemetry(f"{topic_name}_rx_bytes", c["rxbytes"], "B")
            self._telemetry(f"{topic_name}_tx_bytes", c["txbytes"], "B")
            self._telemetry(f"{topic_name}_rx_pkts", c["rxpkts"], "")
            self._telemetry(f"{topic_name}_tx_pkts", c["txpkts"], "")
        self._state("interfaces", stats)

    # ---- slow poll handlers -------------------------------------------------
    def _poll_devices(self, html: str) -> None:
        clients = parse.parse_devices(html)
        self._state("clients", {"clients": clients, "count": len(clients)})
        self._telemetry("clients_count", len(clients))

        by_mac = {c["mac"]: c for c in clients if c.get("mac")}
        prev_map = self.state.previous("clients.map")
        if prev_map is None:
            # First poll after a collector restart: seed the baseline without
            # replaying client_join for every already-connected device.
            self.state.set("clients.map", by_mac)
            return

        for mac in by_mac.keys() - prev_map.keys():
            c = by_mac[mac]
            self._event("client_join", {"mac": mac, "hostname": c.get("hostname"),
                                        "ip": c.get("ip"), "conn_type": c.get("conn_type")})
        for mac in prev_map.keys() - by_mac.keys():
            previous = prev_map.get(mac) or {}
            self._event("client_leave", {
                "mac": mac,
                "hostname": previous.get("hostname"),
                "ip": previous.get("ip"),
            })
        self.state.set("clients.map", by_mac)

    def _poll_mesh(self, html: str) -> None:
        self._state("mesh", parse.parse_mesh_status(html))

    def _poll_mesh_clients(self, raw: str) -> None:
        nodes = parse.parse_mesh_clients(raw)
        self._state("mesh_nodes", {"nodes": nodes, "count": len(nodes)})

    def _poll_lan(self, html: str) -> None:
        self._state("lan", parse.parse_lan_status(html))

    def _poll_wan(self, html: str) -> None:
        self._state("wan", parse.parse_wan_status(html))

    def _poll_wireless(self, html: str, params: Optional[Dict[str, str]] = None) -> None:
        iface = (params or {}).get("iface") or "wlan00"
        radio = parse.parse_wireless_status(html)
        radio["iface"] = iface
        self._wireless_radios[iface] = radio
        payload: Dict[str, Any] = {
            "radios": [self._wireless_radios[k] for k in sorted(self._wireless_radios)]
        }
        if "wlan00" in self._wireless_radios:
            payload["wlan24"] = self._wireless_radios["wlan00"]
        if "wlan10" in self._wireless_radios:
            payload["wlan5"] = self._wireless_radios["wlan10"]
        self._state("wireless", payload)

    def _poll_system(self, html: str) -> None:
        system = parse.parse_system_status(html)
        uptime = system.get("uptime_seconds")
        prev_uptime = self.state.previous("system.uptime_seconds")
        if prev_uptime is not None and uptime is not None and uptime < prev_uptime:
            self._event("reboot", {"previous_uptime": prev_uptime, "uptime": uptime})
        self.state.set("system.uptime_seconds", uptime)
        self._state("system", system)

    def _poll_arp(self, html: str) -> None:
        self._state("arp", {"entries": parse.parse_arp(html)})

    def _poll_routes(self, html: str) -> None:
        routes = parse.parse_ip4routes(html)
        self._state("routes", {"routes": routes})

        defaults = [r for r in routes if r["target"] == "0.0.0.0/0"
                    and r.get("table_name") in ("main", "254", "")]
        default = min(defaults, key=lambda r: int(r.get("metric") or 0), default=None)
        prev = self.state.previous("routes.default")
        if default:
            key = (default.get("gateway"), default.get("network"))
            if prev is not None and prev != key:
                self._event("wan_failover", {
                    "gateway": default.get("gateway"),
                    "network": default.get("network"),
                })
            self.state.set("routes.default", key)

    def _poll_usage_config(self, html: str) -> None:
        cfg = parse.parse_config_data(html)
        unit = cfg.get("Monthly Allowance Unit") or "GB"
        total_unit = cfg.get("Total Allowance Unit") or unit

        def size(field: str, field_unit: str) -> Optional[int]:
            value = cfg.get(field)
            if value is None or value == "":
                return None
            # "Total Used" already carries a unit ("4382.99 GB"); the limit
            # fields are bare numbers that inherit the allowance unit.
            if re.search(r"[A-Za-z]", value):
                return parse.size_to_bytes(value)
            return parse.size_to_bytes(f"{value} {field_unit}")

        self._state("usage_config", {
            "sim_slot": cfg.get("SIM Slot"),
            "monthly_stats": cfg.get("Monthly Data Statistics"),
            "monthly_stats_enabled": cfg.get("Monthly Data Statistics") not in (None, "", "0"),
            "start_date": cfg.get("Start Date"),
            "total_used": cfg.get("Total Used"),
            "monthly_used": cfg.get("Monthly Used"),
            "total_used_bytes": size("Total Used", total_unit),
            "monthly_used_bytes": size("Monthly Used", unit),
            "total_correct": cfg.get("Total Correct"),
            "monthly_correct": cfg.get("Monthly Correct"),
            "total_limit": cfg.get("Total Limit"),
            "monthly_limit": cfg.get("Monthly Limit"),
            "total_limit_bytes": size("Total Limit", total_unit),
            "monthly_limit_bytes": size("Monthly Limit", unit),
            "total_allowance": cfg.get("Total Allowance"),
            "monthly_allowance": cfg.get("Monthly Allowance"),
            "total_allowance_bytes": size("Total Allowance", total_unit),
            "monthly_allowance_bytes": size("Monthly Allowance", unit),
            "total_allowance_unit": cfg.get("Total Allowance Unit"),
            "monthly_allowance_unit": cfg.get("Monthly Allowance Unit"),
            "alert_pct": cfg.get("Usage Alert"),
        })

    # ---- dispatch ------------------------------------------------------------
    _HANDLERS = {
        "admin/network/gcom/status": _poll_cellular,
        "admin/network/gcom/statistics": _poll_statistics,
        "admin/system/status/ifstat": _poll_ifstat,
        "admin/network/devices/devlist": _poll_devices,
        "admin/network/mesh/status": _poll_mesh,
        "admin/network/mesh/clients": _poll_mesh_clients,
        "admin/network/lan/status": _poll_lan,
        "admin/network/wan/status": _poll_wan,
        "admin/network/wireless/status": _poll_wireless,
        "admin/system/status": _poll_system,
        "admin/system/status/arp": _poll_arp,
        "admin/system/status/ip4routes": _poll_routes,
        "admin/network/gcom/config/data": _poll_usage_config,
    }

    def _run_batch(self, endpoints: List[tuple], tag: str) -> bool:
        ok = True
        for path, params in endpoints:
            if self._stop.is_set():
                return False
            self._progress[tag] = time.monotonic()
            try:
                html = self.client.get(_path(path, params))
                if path == "admin/network/mesh/clients":
                    if not isinstance(json.loads(html), list):
                        raise ValueError("mesh clients response must be a JSON list")
                elif not re.search(r'cbi-table|class=[\"\']form-group', html):
                    raise ValueError("unrecognized router page")
                handler = self._HANDLERS[path]
                if path == "admin/network/wireless/status":
                    handler(self, html, params)
                else:
                    handler(self, html)
            except Exception as exc:
                ok = False
                LOG.warning("[%s] %s failed: %s", tag, path, exc)
            finally:
                self._progress[tag] = time.monotonic()
        return ok

    # ---- run loops -----------------------------------------------------------
    def _fast_loop(self) -> None:
        while not self._stop.is_set():
            if self._run_batch(FAST_ENDPOINTS, "fast"):
                self._last_fast_ok = time.time()
            self._stop.wait(self.config.fast_seconds)

    def _slow_loop(self) -> None:
        while not self._stop.is_set():
            if self._run_batch(SLOW_ENDPOINTS, "slow"):
                self._last_slow_ok = time.time()
            self._stop.wait(self.config.slow_seconds)

    def start_polling(self) -> None:
        self._threads = [threading.Thread(target=target, name=name, daemon=True)
                         for name, target in (("fast", self._fast_loop), ("slow", self._slow_loop))]
        for thread in self._threads:
            thread.start()

    # ---- health ---------------------------------------------------------------
    def _make_handler(self):
        def handler_cls(*args, **kwargs):
            return _HealthHandler(*args, collector=self, **kwargs)
        return handler_cls

    def start_health(self) -> None:
        self._httpd = ThreadingHTTPServer(("0.0.0.0", self.config.health_port),
                                          self._make_handler())
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def stop_health(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()

    def status(self) -> Dict[str, Any]:
        connected = self.emitter.connected()
        now = time.time()
        stale_fast = now - self._last_fast_ok > self.config.fast_seconds * 3
        stale_slow = now - self._last_slow_ok > self.config.slow_seconds * 3
        alive = not self._stop.is_set() and all(
            time.monotonic() - self._progress[tag] < interval + 300
            for tag, interval in (("fast", self.config.fast_seconds), ("slow", self.config.slow_seconds))
        ) and all(t.is_alive() for t in self._threads)
        ready = alive and connected and not stale_fast and not stale_slow
        return {
            "alive": alive,
            "ready": ready,
            "mqtt_connected": connected,
            "last_fast_ok": self._last_fast_ok,
            "last_slow_ok": self._last_slow_ok,
            "fast_stale": stale_fast,
            "slow_stale": stale_slow,
        }

    def stop(self) -> None:
        self._stop.set()


class _HealthHandler(BaseHTTPRequestHandler):
    collector: Collector

    def __init__(self, *args, collector: Collector, **kwargs):
        self.collector = collector
        super().__init__(*args, **kwargs)

    def log_message(self, fmt: str, *args) -> None:
        pass

    def _reply(self, code: int, body: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self) -> None:
        if self.path in ("/healthz", "/health"):
            s = self.collector.status()
            self._reply(200 if s["alive"] else 503, json.dumps(s))
            return
        if self.path in ("/readyz", "/ready"):
            s = self.collector.status()
            if s["ready"]:
                self._reply(200, json.dumps(s))
            else:
                self._reply(503, json.dumps(s))
            return
        self._reply(404, '{"status":"not found"}')


def run(config: Config) -> None:
    config.validate()
    level = logging.INFO
    if config.log_level:
        level = getattr(logging, config.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    emitter = make_emitter(config)
    emitter.connect()
    collector = Collector(config, emitter)
    collector.start_health()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: collector.stop())
    collector.start_polling()
    LOG.info("collector started: base=%s poll=%.0fs/%.0fs mqtt=%s prefix=%s",
             config.base_url, config.fast_seconds, config.slow_seconds,
             config.mqtt_host or "(console)", config.topic_prefix or "cudy")

    try:
        collector._stop.wait()
    finally:
        collector.stop()
        deadline = time.monotonic() + 35
        for thread in collector._threads:
            thread.join(max(0, deadline - time.monotonic()))
        emitter.disconnect()
        collector.stop_health()

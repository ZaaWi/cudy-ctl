"""Poll LuCI in two cadences and publish typed telemetry to configured sinks."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from typing import Any, Dict, Optional, Sequence

from . import parsers as parse
from .client import ReadOnlyRouterClient, query_path
from .models import DeviceProfile, MetricSample, RouterEvent, StateSnapshot
from .sinks.base import Sink

LOG = logging.getLogger(__name__)

Endpoint = tuple[str, dict[str, str]]


def fast_endpoints(profile: DeviceProfile = DeviceProfile()) -> list[Endpoint]:
    return [
        ("admin/network/gcom/status", {"detail": "1", "iface": profile.cellular_iface}),
        ("admin/network/gcom/statistics", {"iface": profile.cellular_iface}),
        ("admin/system/status/ifstat", {}),
        ("admin/network/devices/devlist", {"detail": "1"}),
    ]


def slow_endpoints(profile: DeviceProfile = DeviceProfile()) -> list[Endpoint]:
    return [
        ("admin/network/mesh/status", {}),
        ("admin/network/mesh/clients", {"clients": "all"}),
        ("admin/network/lan/status", {"detail": "1"}),
        ("admin/network/wan/status", {"detail": "1", "iface": profile.wan_iface}),
        *(("admin/network/wireless/status", {"iface": iface}) for iface in profile.wifi_ifaces),
        ("admin/system/status", {}),
        ("admin/system/status/arp", {}),
        ("admin/system/status/ip4routes", {}),
        ("admin/network/gcom/config/data", {"embedded": "", "iface": profile.cellular_iface}),
    ]


_STATUS_AREAS = {
    "cellular": {"admin/network/gcom/status"},
    "clients": {"admin/network/devices/devlist"},
    "usage": {"admin/network/gcom/statistics", "admin/network/gcom/config/data"},
    "interfaces": {
        "admin/system/status/ifstat", "admin/network/lan/status",
        "admin/network/wan/status", "admin/network/wireless/status",
    },
}


def _now() -> int:
    return int(time.time())


class Collector:
    def __init__(
        self, client: ReadOnlyRouterClient, sinks: Sequence[Sink], *,
        profile: DeviceProfile = DeviceProfile(), fast_seconds: float = 60,
        slow_seconds: float = 300,
    ) -> None:
        if any(not math.isfinite(v) or v < 1 for v in (fast_seconds, slow_seconds)):
            raise ValueError("poll intervals must be finite and at least one second")
        self.client = client
        self.sinks = tuple(sinks)
        self.profile = profile
        self.fast_seconds = fast_seconds
        self.slow_seconds = slow_seconds
        self.state: dict[str, Any] = {}
        self._pending_clients: set[str] = set()
        self._delivery = threading.local()
        self._last_fast_ok = self._last_slow_ok = 0.0
        self._progress = {"fast": time.monotonic(), "slow": time.monotonic()}
        self._wireless_radios: Dict[str, Dict[str, Any]] = {}
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()

    def _emit(self, method: str, record: MetricSample | StateSnapshot | RouterEvent) -> None:
        for sink in self.sinks:
            if self._stop.is_set():
                return
            try:
                getattr(sink, method)(record)
            except Exception as exc:
                self._delivery.failed = True
                LOG.warning("%s delivery failed: %s", type(sink).__name__, exc)

    def _telemetry(self, metric: str, value: int | float | None, unit: str = "") -> None:
        if value is not None:
            if isinstance(value, bool):
                value = int(value)
            self._emit("emit_sample", MetricSample(metric, _now(), value, unit))

    def _state(self, area: str, fields: Dict[str, Any]) -> None:
        self._emit("emit_state", StateSnapshot(area, _now(), fields))

    def _event(self, kind: str, fields: Dict[str, Any]) -> None:
        self._emit("emit_event", RouterEvent.create(kind, _now(), fields))

    # ---- fast poll handlers -------------------------------------------------
    def _poll_cellular(self, html: str) -> None:
        if parse.status_word(html) not in {"Connected", "Not connected", "Disconnected", "Connecting"}:
            raise ValueError("unrecognized cellular status page")
        c = parse.parse_cellular_status(html, redact_pii=self.profile.redact_pii)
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

        prev_connected = self.state.get("cellular.connected")
        prev_conn_sec = self.state.get("cellular.connected_seconds")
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
        prev_ip = self.state.get("cellular.public_ip")
        if prev_ip is not None and c.get("public_ip") and c["public_ip"] != prev_ip:
            self._event("public_ip", {"previous": prev_ip, "current": c["public_ip"]})

        # Serving-cell and carrier-aggregation transitions. These are emitted
        # once per change and persisted by the API into a durable timeline.
        current_cell = (c.get("cell_id"), c.get("pcid"), c.get("band"))
        prev_cell = self.state.get("cellular.cell")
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
        self.state["cellular.cell"] = current_cell

        current_ca = (c.get("ca_count"), c.get("scc_count"))
        prev_ca = self.state.get("cellular.ca")
        if prev_ca is not None and current_ca != prev_ca and current_ca[0] is not None:
            self._event("ca_change", {
                "ca_count": current_ca[0],
                "scc_count": current_ca[1],
                "pcc": c.get("pcc"),
                "scc_list": c.get("scc_list") or [],
                "previous_ca_count": prev_ca[0],
                "previous_scc_count": prev_ca[1],
            })
        self.state["cellular.ca"] = current_ca

        self.state["cellular.connected"] = connected
        self.state["cellular.connected_seconds"] = conn_sec
        self.state["cellular.public_ip"] = c.get("public_ip")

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

    # ---- snapshot handlers -------------------------------------------------
    def _poll_devices(self, html: str) -> None:
        clients = parse.parse_devices(html)
        self._state("clients", {"clients": clients, "count": len(clients)})
        self._telemetry("clients_count", len(clients))

        by_mac = {c["mac"]: c for c in clients if c.get("mac")}
        prev_map = self.state.get("clients.map")
        if prev_map is None:
            # First poll after a collector restart: seed the baseline without
            # replaying client_join for every already-connected device.
            self.state["clients.map"] = by_mac
            return

        changed = by_mac.keys() ^ prev_map.keys()
        confirmed = changed & self._pending_clients
        for mac in sorted(confirmed & by_mac.keys()):
            c = by_mac[mac]
            self._event("client_join", {"mac": mac, "hostname": c.get("hostname"),
                                        "ip": c.get("ip"), "conn_type": c.get("conn_type")})
            prev_map[mac] = c
        for mac in sorted(confirmed - by_mac.keys()):
            previous = prev_map.pop(mac)
            self._event("client_leave", {
                "mac": mac,
                "hostname": previous.get("hostname"),
                "ip": previous.get("ip"),
            })
        for mac in prev_map.keys() & by_mac.keys():
            prev_map[mac] = by_mac[mac]
        self._pending_clients = changed - confirmed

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
        for alias, radio_iface in zip(("wlan24", "wlan5"), self.profile.wifi_ifaces):
            if radio_iface in self._wireless_radios:
                payload[alias] = self._wireless_radios[radio_iface]
        self._state("wireless", payload)

    def _poll_system(self, html: str) -> None:
        system = parse.parse_system_status(html)
        uptime = system.get("uptime_seconds")
        prev_uptime = self.state.get("system.uptime_seconds")
        if prev_uptime is not None and uptime is not None and uptime < prev_uptime:
            self._event("reboot", {"previous_uptime": prev_uptime, "uptime": uptime})
        if uptime is not None:
            self.state["system.uptime_seconds"] = uptime
        self._state("system", system)

    def _poll_arp(self, html: str) -> None:
        self._state("arp", {"entries": parse.parse_arp(html)})

    def _poll_routes(self, html: str) -> None:
        routes = parse.parse_ip4routes(html)
        self._state("routes", {"routes": routes})

        defaults = [r for r in routes if r["target"] == "0.0.0.0/0"
                    and r.get("table_name") in ("main", "254", "")]
        default = min(defaults, key=lambda r: int(r.get("metric") or 0), default=None)
        prev = self.state.get("routes.default")
        if default:
            key = (default.get("gateway"), default.get("network"))
            if prev is not None and prev != key:
                self._event("wan_failover", {
                    "gateway": default.get("gateway"),
                    "network": default.get("network"),
                })
            self.state["routes.default"] = key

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

    def _run_batch(self, endpoints: Sequence[Endpoint], tag: str) -> bool:
        ok = True
        self._delivery.failed = False
        for path, params in endpoints:
            if self._stop.is_set():
                return False
            self._progress[tag] = time.monotonic()
            try:
                html = self.client.get(query_path(path, params))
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
        return ok and not self._delivery.failed

    def poll_once(self, area: str = "all") -> bool:
        """Collect the requested status areas without starting worker threads."""
        endpoints = fast_endpoints(self.profile) + slow_endpoints(self.profile)
        if area != "all":
            endpoints = [item for item in endpoints if item[0] in _STATUS_AREAS[area]]
        return self._run_batch(endpoints, "status")

    def _poll_loop(self, tag: str, endpoints: Sequence[Endpoint], interval: float) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            if self._run_batch(endpoints, tag):
                if tag == "fast":
                    self._last_fast_ok = time.time()
                else:
                    self._last_slow_ok = time.time()
            self._stop.wait(max(0, started + interval - time.monotonic()))

    def start_polling(self) -> None:
        self._threads = [
            threading.Thread(
                target=self._poll_loop, args=(tag, endpoints, interval),
                name=f"cudy-{tag}", daemon=True,
            )
            for tag, endpoints, interval in (
                ("fast", fast_endpoints(self.profile), self.fast_seconds),
                ("slow", slow_endpoints(self.profile), self.slow_seconds),
            )
        ]
        for thread in self._threads:
            thread.start()

    def status(self) -> dict[str, Any]:
        now = time.time()
        stale_fast = now - self._last_fast_ok > self.fast_seconds * 3
        stale_slow = now - self._last_slow_ok > self.slow_seconds * 3
        alive = not self._stop.is_set() and all(
            time.monotonic() - self._progress[tag] < interval + 300
            for tag, interval in (("fast", self.fast_seconds), ("slow", self.slow_seconds))
        ) and all(t.is_alive() for t in self._threads)
        sinks_healthy = all(sink.healthy() for sink in self.sinks)
        return {
            "alive": alive,
            "ready": alive and sinks_healthy and not stale_fast and not stale_slow,
            "sinks_healthy": sinks_healthy,
            "last_fast_ok": self._last_fast_ok,
            "last_slow_ok": self._last_slow_ok,
            "fast_stale": stale_fast,
            "slow_stale": stale_slow,
        }

    def wait(self) -> None:
        self._stop.wait()

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float = 35) -> None:
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0, deadline - time.monotonic()))

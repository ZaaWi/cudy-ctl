"""Tolerant parsers for the Cudy LuCI page fragments (CBI tables) and JSON endpoints.

The HTML fragments use the following structures:

* JSDoc-free CBI tables: rows `<tr id="cbi-table-N">` containing cells
  `<div id="cbi-table-N-<colname>">…<p class="form-control-static hidden-xs">TEXT</p>…</div>`.
  Key/value status pages use columns `content` (label) and `data` (value); pages like
  devlist/arp/ip4routes/ifstat use one column per named header.
* The `<thead>` row carries a state string in its last `<th>` (e.g. "Connected",
  "Not connected", "SOLE", "Enabled", or the firmware version on System).
* mesh/clients is raw JSON.
"""
import html
import json
import re
from fractions import Fraction
from html.parser import HTMLParser
from typing import Any, Dict, Iterator, List, Optional, Tuple

_TAG = re.compile(r"<[^>]+>")
_ROW = re.compile(r'<tr id="cbi-table-(\d+)".*?</tr>', re.S)
_CELL = re.compile(r'<div id="cbi-table-\d+-([a-z0-9_]+)">(.*?)</div>', re.S)
_HIDDEN = re.compile(r'<p class="form-control-static hidden-xs">(.*?)</p>', re.S)
_TH = re.compile(r"<th[^>]*>(.*?)</th>", re.S)
_LEGEND = re.compile(r"<legend>(.*?)</legend>", re.S)
_FORMGROUP = re.compile(
    r"<div class=\"form-group\" id=\"([^\"]+)\">(.*?)</div>", re.S
)
_SELECTED = re.compile(
    r'id="([^"]+)"[^>]*value="([^"]*)"[^>]*(selected="selected")?', re.S
)

# LuCI renders empty/inactive table cells as a dash or literal placeholder.
_PLACEHOLDERS = {"-", "---", "--", "None", "none", "N/A", "n/a"}


def _is_placeholder(value: str) -> bool:
    return value.strip() in _PLACEHOLDERS


def _clean(s: str) -> str:
    """Strip tags, drop icon glyphs, unescape entities, collapse whitespace."""
    s = _TAG.sub(" ", s)
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


_BR = re.compile(r"<br\s*/?>", re.I)


def _cell_text(cell: str) -> str:
    """Extract the hidden-xs text of a CBI cell, keeping <br> as line breaks."""
    m = _HIDDEN.search(cell)
    text = m.group(1) if m else None
    if text is None:
        m = re.search(r'<p class="visible-xs">(.*?)</p>', cell, re.S)
        text = m.group(1) if m else cell
    text = _BR.sub("\n", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def rows(html_frag: str) -> Iterator[Dict[str, str]]:
    """Yield one dict per CBI table row: {column_name: text_value}."""
    for match in _ROW.finditer(html_frag):
        row = _row_cells(match.group(0))
        if row:
            yield row


def _row_cells(row_html: str) -> Dict[str, str]:
    row = {}
    for match in _CELL.finditer(row_html):
        column, cell = match.groups()
        row[column] = _cell_text(cell)
        row[f"{column}__raw"] = cell
    return row


def kv_table(html_frag: str) -> Dict[str, str]:
    """Parse a key/value CBI table into {label: value}."""
    out: Dict[str, str] = {}
    for r in rows(html_frag):
        label = r.get("content") or r.get("descr") or ""
        value = r.get("data", "")
        if label:
            out[label] = value
    return out


def kv_values(html_frag: str, label: str) -> List[str]:
    """Return every value for a label, preserving duplicate rows.

    Carrier aggregation renders one row per component carrier. The plain
    ``kv_table`` dict collapses duplicate ``SCC`` labels, so CA-aware callers
    need this helper to see SCC1/SCC2/... rows.
    """
    pattern = re.compile(rf"^{re.escape(label)}\d*$", re.I)
    out: List[str] = []
    for r in rows(html_frag):
        key = (r.get("content") or r.get("descr") or "").strip()
        if pattern.match(key):
            value = (r.get("data") or "").strip()
            # Inactive SCC rows render "-"/"---"/"None"; they are not carriers.
            if value and not _is_placeholder(value):
                out.append(value)
    return out


def status_word(html_frag: str) -> str:
    """Return the last meaningful <th> header value (state / role / version)."""
    ths = [_clean(m.group(1)) for m in _TH.finditer(html_frag)]
    ths = [t for t in ths if t]
    return ths[-1] if ths else ""


def tables_by_legend(html_frag: str) -> Dict[str, List[Dict[str, str]]]:
    """Split ifstat-style pages on <legend> and group rows per section."""
    sections: Dict[str, List[Dict[str, str]]] = {}
    parts = re.split(r"</?legend>", html_frag)
    for i in range(1, len(parts), 2):
        legend = _clean(parts[i])
        body = parts[i + 1] if i + 1 < len(parts) else ""
        sections.setdefault(legend, []).extend(rows(body))
    return sections


def ifstat(html_frag: str) -> Dict[str, Dict[str, Any]]:
    """Return canonical interface counters keyed by stable metric prefix.

    WLAN rows are keyed by radio position rather than by their rendered name:
    LuCI emits obfuscated SSIDs (``~${WN001}``) and bare indexes (``1``), and
    those change whenever the Wi-Fi configuration changes. Index 0 is the
    2.4 GHz radio and index 1 is the 5 GHz radio. Each record keeps the raw
    ``name`` plus a clean ``label`` and its ``section``/``idx``.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for section, rows_section in tables_by_legend(html_frag).items():
        for idx, r in enumerate(rows_section):
            name = (r.get("name") or r.get("iface") or "").strip()
            if not name:
                continue
            key = name
            label = name
            if section.upper() == "WLAN":
                if idx == 0:
                    key, label = "wlan24", "WLAN 2.4G"
                elif idx == 1:
                    key, label = "wlan5", "WLAN 5G"
            out[key] = dict(
                name=name,
                label=label,
                section=section,
                idx=idx,
                txbytes=int(r.get("txbyte") or 0),
                rxbytes=int(r.get("rxbyte") or 0),
                txpkts=int(r.get("txpkts") or 0),
                rxpkts=int(r.get("rxpkts") or 0),
                txerrs=int(r.get("txerrs") or 0),
                txdrop=int(r.get("txdrop") or 0),
                rxerrs=int(r.get("rxerrs") or 0),
                rxdrop=int(r.get("rxdrop") or 0),
            )
    return out


def _parse_size(val: str) -> Optional[float]:
    """Parse '136.56 MB', '307.19 GB', '20MHz', '-74' into a number."""
    m = re.match(r"\s*(-?[\d.]+)\s*(MB|GB|KB|TB|B|MHz)?\s*$", val, re.I)
    if not m:
        return None
    return float(m.group(1))


_UNIT_MULT = {
    "B": 1,
    "KB": 1000,
    "MB": 1000 ** 2,
    "GB": 1000 ** 3,
    "TB": 1000 ** 4,
    "KIB": 1024,
    "MIB": 1024 ** 2,
    "GIB": 1024 ** 3,
    "TIB": 1024 ** 4,
}
_BYTE_SIZE = re.compile(r"\s*(\d+(?:\.\d*)?|\.\d+)\s*(B|[KMGT]i?B)?\s*", re.I)


def size_to_bytes(val: str) -> Optional[int]:
    """Convert a displayed size to whole bytes, or return None for invalid text.

    B and unitless values count bytes. KB through TB use decimal powers of
    1000, as in the LT18 LuCI traffic display. KiB through TiB use binary
    powers of 1024. Fractional bytes round to the nearest integer, ties to even.
    """
    m = _BYTE_SIZE.fullmatch(val)
    if not m:
        return None
    unit = (m.group(2) or "B").upper()
    return round(Fraction(m.group(1)) * _UNIT_MULT[unit])


_HMS = re.compile(
    r"^\s*(?:(?P<days>\d+)\s+Days?\s+)?"
    r"(?P<hours>\d+):(?P<minutes>\d{2}):(?P<seconds>\d{2})\s*$",
    re.I,
)


def _parse_hms(val: str) -> Optional[int]:
    """Parse ``HH:MM:SS`` or Cudy's ``N Day HH:MM:SS`` duration format.

    The router uses the day-prefixed form for system uptime, modem connected
    time and client online duration, e.g. ``26 Day 18:10:45``.
    """
    m = _HMS.match(val or "")
    if not m:
        return None
    days = int(m.group("days") or 0)
    return (
        days * 86400
        + int(m.group("hours")) * 3600
        + int(m.group("minutes")) * 60
        + int(m.group("seconds"))
    )


def _parse_cell_id_num(val: str) -> Optional[int]:
    """Convert the router's cell ID to int.

    Cudy's LuCI ``gcom/status`` always renders the 28-bit E-UTRAN Cell
    Identifier in hexadecimal without a ``0x`` prefix, so parse it as base 16
    even when every digit happens to be 0-9. Only an explicit decimal marker
    (``0d``, ``d:`` or ``dec:``) selects base 10.
    """
    val = (val or "").strip()
    if not val:
        return None
    low = val.lower()
    try:
        if low.startswith("0x"):
            return int(val, 16)
        for prefix in ("0d", "d:", "dec:"):
            if low.startswith(prefix):
                return int(val[len(prefix):].strip(), 10)
        return int(val, 16)
    except ValueError:
        return None


def _parse_signal(val: str) -> Optional[int]:
    m = re.match(r"(-?\d+)\s*dB", val, re.I)
    return int(m.group(1)) if m else None


def _parse_rate(val: str) -> float:
    """Parse '360.11 Kbps' (any bit-rate unit) into a Kbps float."""
    m = re.search(r"([\d.]+)\s*(Kbps|Mbps|Gbps)?", val, re.I)
    if not m:
        return 0.0
    num = float(m.group(1))
    unit = (m.group(2) or "Kbps").upper()
    return num * {"KBPS": 1.0, "MBPS": 1000.0, "GBPS": 1000000.0}.get(unit, 1.0)


def _parse_toggle_on(cell_html: str) -> bool:
    """The Internet column renders a toggle icon; on-state carries the fa-toggle-on class."""
    icon = re.search(r'<i class="fa fa-toggle-(\w+)\s+fa-2x', cell_html)
    return bool(icon and icon.group(1) == "on")


def parse_cellular_status(html_frag: str, *, redact_pii: bool = True) -> Dict[str, Any]:
    """Normalize the gcom/status detail page into telemetry-ready fields."""
    kv = kv_table(html_frag)
    connected = status_word(html_frag) == "Connected"

    ul_dl = kv.get("Upload / Download", "")
    up_s, dl_s = [x.strip() for x in ul_dl.split("/", 1)] if "/" in ul_dl else ("", "")
    up_bytes = size_to_bytes(up_s) if up_s else None
    dl_bytes = size_to_bytes(dl_s) if dl_s else None
    session_bytes = None
    if up_bytes is not None and dl_bytes is not None:
        session_bytes = up_bytes + dl_bytes

    def get_int(key: str) -> Optional[int]:
        v = _parse_size(kv.get(key, ""))
        return int(v) if v is not None else None

    pcc = kv.get("PCC", "").strip()
    if _is_placeholder(pcc):
        pcc = ""
    scc_list = kv_values(html_frag, "SCC")
    if not scc_list:
        fallback = kv.get("SCC", "").strip()
        if fallback and not _is_placeholder(fallback):
            scc_list = [fallback]
    cell_id = kv.get("Cell ID", "").strip()

    out: Dict[str, Any] = {
        "connected": connected,
        "network_type": kv.get("Network Type", "").strip(),
        "public_ip": kv.get("Public IP", "").strip(),
        "ip_address": kv.get("IP Address", "").strip(),
        "mode": kv.get("Mode", "").strip(),
        "mcc": kv.get("MCC", "").strip(),
        "mnc": kv.get("MNC", "").strip(),
        "cell_id": cell_id,
        "cell_id_num": _parse_cell_id_num(cell_id),
        "pcid": get_int("PCID"),
        "band": get_int("Band"),
        "ul_bandwidth_mhz": get_int("UL Bandwidth"),
        "dl_bandwidth_mhz": get_int("DL Bandwidth"),
        "rsrp": get_int("RSRP"),
        "rsrq": get_int("RSRQ"),
        "sinr": get_int("SINR"),
        "rssi": get_int("RSSI"),
        "pcc": pcc,
        "scc": scc_list[0] if scc_list else "",
        "scc_list": scc_list,
        "scc_count": len(scc_list),
        "ca_count": (1 if pcc else 0) + len(scc_list),
        "connected_seconds": _parse_hms(kv.get("Connected Time", "")),
        "session_traffic_bytes": session_bytes,
    }
    if not redact_pii:
        out.update({key.lower(): kv.get(key, "").strip() for key in ("IMSI", "IMEI", "ICCID")})
    if connected and up_s and dl_s:
        out.update(upload_bytes=up_bytes, download_bytes=dl_bytes)
    return out


def parse_statistics(html_frag: str) -> Dict[str, Optional[int]]:
    """Convert the rounded Current, Monthly and Total Traffic display values."""
    kv = kv_table(html_frag)
    return {
        "current_bytes": size_to_bytes(kv.get("Current Traffic:", "")),
        "monthly_bytes": size_to_bytes(kv.get("Monthly Traffic:", "")),
        "total_bytes": size_to_bytes(kv.get("Total Traffic:", "")),
    }


def parse_devices(html_frag: str) -> List[Dict[str, Any]]:
    """Normalize the devices/devlist detail page into per-client records."""
    out: List[Dict[str, Any]] = []
    for r in rows(html_frag):
        hostname = r.get("hostname", "")
        host_parts = [p.strip() for p in hostname.split("\n")]
        name = host_parts[0] if host_parts else ""
        conn_type = ""
        if len(host_parts) > 1:
            conn_type = host_parts[1]

        ipmac = r.get("ipmac", "")
        ip_parts = [p.strip() for p in ipmac.split("\n")] if ipmac else []
        ip = ip_parts[0] if len(ip_parts) > 0 else ""
        mac = ip_parts[1] if len(ip_parts) > 1 else ""

        speed = r.get("speed", "")
        up = down = 0.0
        speed_lines = speed.split("\n")
        if len(speed_lines) >= 1:
            up = _parse_rate(speed_lines[0])
        if len(speed_lines) >= 2:
            down = _parse_rate(speed_lines[1])

        online = r.get("online", "")
        internet = _parse_toggle_on(r.get("internet__raw", ""))

        out.append(
            dict(
                hostname=name or None,
                conn_type=conn_type or None,
                ip=ip or None,
                mac=mac or None,
                up_kbps=up,
                down_kbps=down,
                signal=_parse_signal(r.get("signal", "")),
                online_seconds=_parse_hms(online),
                internet=bool(internet),
            )
        )
    return out


def parse_arp(html_frag: str) -> List[Dict[str, str]]:
    out = []
    for r in rows(html_frag):
        hostname = r.get("hostname", "").strip()
        hostname = None if hostname in ("", "-") else hostname
        out.append(
            dict(
                ip=r.get("ipaddr", "").strip(),
                mac=r.get("macaddr", "").strip(),
                hostname=hostname,
                interface=r.get("interface", "").strip(),
            )
        )
    return [x for x in out if x["ip"]]


def parse_ip4routes(html_frag: str) -> List[Dict[str, str]]:
    out = []
    for r in rows(html_frag):
        out.append(
            dict(
                network=r.get("network", "").strip(),
                target=r.get("target", "").strip(),
                gateway=r.get("gateway", "").strip(),
                metric=r.get("metric", "").strip(),
                table_name=r.get("table", "").strip(),
            )
        )
    return [x for x in out if x["network"]]


def parse_mesh_status(html_frag: str) -> Dict[str, Any]:
    kv = kv_table(html_frag)
    return {
        "device_name": kv.get("Device Name", "").strip(),
        "mesh_units": kv.get("Mesh Units", "").strip(),
        "role": status_word(html_frag),
    }


def parse_mesh_clients(raw: str) -> List[Dict[str, Any]]:
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("mesh clients must be a JSON list")
    nodes = []
    for item in data if isinstance(data, list) else []:
        sysreport = item.get("sysreport") or {}
        parent = sysreport.get("parent") or {}
        nodes.append(
            dict(
                id=item.get("id"),
                name=item.get("name"),
                ipaddr=sysreport.get("ipaddr"),
                model=sysreport.get("model"),
                board=sysreport.get("board"),
                firmware=sysreport.get("firmware"),
                macaddr=sysreport.get("macaddr"),
                parent_mac=parent.get("macaddr"),
                parent_hop=parent.get("hop"),
                vaps=sysreport.get("vap", [])[:4],
            )
        )
    return nodes


def parse_system_status(html_frag: str) -> Dict[str, Any]:
    kv = kv_table(html_frag)
    return {
        "firmware": status_word(html_frag) if "Firmware" in html_frag else "",
        "local_time": kv.get("Local Time", "").strip(),
        "uptime_seconds": _parse_hms(kv.get("Uptime", "")),
    }


def parse_wan_status(html_frag: str) -> Dict[str, Any]:
    kv = kv_table(html_frag)
    protocol = kv.get("Protocol", "").strip()
    status = kv.get("Status", "").strip()
    return {
        "protocol": protocol or None,
        "connected": status not in ("", "-") ,
        "status_word": status_word(html_frag),
    }


def parse_lan_status(html_frag: str) -> Dict[str, Any]:
    kv = kv_table(html_frag)
    return {
        "ip": kv.get("IP Address", "").strip() or None,
        "mac": kv.get("MAC-Address", "").strip() or None,
    }


def parse_wireless_status(html_frag: str) -> Dict[str, Any]:
    kv = kv_table(html_frag)
    return {
        "ssid": kv.get("SSID", "").strip() or None,
        "channel": kv.get("Channel", "").strip() or None,
    }


_SELECTED2 = re.compile(
    r'<(?:input|option)[^>]*value="([^"]*)"[^>]*'
    r'(?:id="([^"]+)")?[^>]*(selected="selected")?',
    re.S,
)


def parse_config_data(html_frag: str) -> Dict[str, Any]:
    """Extract read-only usage config from gcom/config/data.

    Note this page is a write-form snapshot (GET); we never submit it. We only read
    the current values: sim slot, allowances, limits, alert thresholds.
    """
    parser = _ConfigInputs()
    parser.feed(html_frag)
    slot = parser.values.get("data_simslot")
    if slot not in {"1", "2"}:
        raise ValueError("usage config has no selected SIM slot")
    out: Dict[str, Any] = {"SIM Slot": slot}
    fields = {"monthly": "Monthly Data Statistics", "start_date": "Start Date",
              "_total": "Total Used", "_monthly": "Monthly Used",
              "total_correct": "Total Correct", "monthly_correct": "Monthly Correct",
              "total_limit": "Total Limit", "monthly_limit": "Monthly Limit",
              "total_allow": "Total Allowance", "monthly_allow": "Monthly Allowance",
              "usage_alert": "Usage Alert"}
    for field, label in fields.items():
        key = field + slot
        value = parser.values.get(key + ".tvalue", parser.values.get(key))
        if value is not None:
            out[label] = value
        if key + ".lvalue" in parser.values:
            out[label + " Unit"] = parser.values[key + ".lvalue"]
    return out


class _ConfigInputs(HTMLParser):
    """Read input/select values by stable field ID, preserving SIM and field scope."""
    def __init__(self):
        super().__init__()
        self.values = {}
        self.select = None
        self.group = None
        self.text_key = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = attrs.get("id") or attrs.get("name") or ""
        key = name.removeprefix("cbid.network.4g.")
        if tag == "div" and "form-group" in attrs.get("class", "").split():
            self.group = name.removeprefix("cbi-network-4g-")
        if tag == "p" and "hidden-xs" in attrs.get("class", "").split():
            self.text_key = self.group
        if tag == "input" and name.startswith("cbid.network.4g."):
            self.values[key] = attrs.get("value", "")
        elif tag == "select":
            self.select = key if name.startswith("cbid.network.4g.") else None
        elif tag == "option" and self.select:
            if "selected" in attrs or self.select not in self.values:
                self.values[self.select] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "select":
            self.select = None
        elif tag == "p":
            self.text_key = None

    def handle_data(self, data):
        if self.text_key:
            self.values[self.text_key] = self.values.get(self.text_key, "") + data.strip()


def device_internet_field(html_frag: str, mac: str) -> str:
    """Find the CBI Internet field for an exact MAC in the device table."""
    matches = []
    for match in _ROW.finditer(html_frag):
        row_html = match.group(0)
        devices = parse_devices(row_html)
        if devices and devices[0]["mac"].casefold() == mac.casefold():
            field = f"cbid.table.{match.group(1)}.internet"
            if re.search(rf"""name=["']{re.escape(field)}["']""", row_html):
                matches.append(field)
    if len(matches) != 1:
        raise ValueError("device has no unique LuCI Internet control field")
    return matches[0]


def at_output(html_frag: str) -> str:
    match = re.search(
        r"""<textarea\b[^>]*\bid=["']cbid\.atcmd\.1\._custom["'][^>]*>(.*?)</textarea>""",
        html_frag, re.I | re.S,
    )
    return html.unescape(match.group(1)).strip() if match else ""


def sms_messages(html_frag: str) -> list[dict[str, str]]:
    """Read visible SMS previews and the message ID from a row's SMS action link."""
    messages = []
    for match in _ROW.finditer(html_frag):
        source = match.group(0)
        fields = {key: value for key, value in _row_cells(source).items() if not key.endswith("__raw")}
        if fields:
            action = re.search(r"(?:readsms|delsms)\?[^\s\"'<>]*?\bcfg=([A-Za-z0-9_-]+)", html.unescape(source))
            if action:
                fields.setdefault("cfg", action[1])
            messages.append(fields)
    return messages

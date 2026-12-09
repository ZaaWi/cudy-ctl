# Cudy LTE Router — Unofficial Web API Reference

Unofficial documentation of the HTTP API exposed by the LuCI-based admin interface on
Cudy LTE routers (LT series). There is **no official public API**. Everything described
here was reverse-engineered from the router firmware and two open-source projects:

- [`usersaynoso/ha-cudy-router`](https://github.com/usersaynoso/ha-cudy-router) (Python, most complete)
- [`sebcej/cudy-admin-api`](https://github.com/sebcej/cudy-admin-api) (Go, tested on LT700V)

> **Status:** Research-grade. Endpoints marked `(candidate)` vary by model/firmware and
> must be probed on your specific device. Cudy does not guarantee stability of these
> pages between firmware revisions.

---

## 1. Conventions

| Convention | Value |
|---|---|
| Base URL | `http://<router-ip>/cgi-bin/luci/` (HTTPS supported) |
| Default router IP | `192.168.10.1` |
| Default user | `admin` (some models have no username; use `admin`) |
| Session | Cookie-based (see [Authentication](#2-authentication)) |
| Content type (POST) | `application/x-www-form-urlencoded` (SMS/AJAX may use `multipart/form-data`) |
| Response format | HTML pages (scraped), one JSON endpoint (mesh) |
| Retryable statuses | `408, 429, 500, 502, 503, 504` |
| Retry policy | backoff `0.35s * 2^attempt`, max ~2–3 retries |
| Referer | send `Referer: http://<router-ip>/cgi-bin/luci/admin` on every request |
| Origin (POST) | send `Origin: http://<router-ip>` when the router checks it |

**Known interface names:** `4g`, `usb0`, `ra0` (cellular) · `wlan00`, `wlan10` (2.4G / 5G
Wi-Fi) · `wan`, `wan1`, `wanb`, `wanc`, `wand` (WAN) · `apcli0`, `wwan`, `wisp`, `wlan01`,
`wlan11` (WISP uplinks).

**Verified on LT18 V1.0 (fw 2.1.10-20240603-104024):** cellular `4g` with SIM slot
`network.4g.simslot` 1/2 · Wi-Fi `wlan00` (2.4G), `wlan10` (5G), guest `wlan02`/`wlan12`
· LAN bridge `br-lan` · WAN/LAN port switch state `lanwan.1.lanwan` (LAN by default) ·
`network.4g` is the cellular config section (UCI `network.4g.*`).

**Important quirk:** the router returns random `500 Internal Server Error` responses under
load. Always retry transient failures. HTTP `403` means the session expired — re-login.

---

## 2. Authentication

Login state is materialised as a cookie. Two flows exist; the router decides which one to
use. **Check for a `salt` hidden field first** — its presence decides the flow:

- `salt` present → salt+token SHA-256 flow (§2.1)
- `salt` **absent** → plaintext flow (§2.2) — **this is what the LT18 V1.0 does**

### 2.0 Run-time decision (mandatory)

```
GET /   (or GET the login page)
if node has <input name="salt">       → use §2.1 hashing
else                                  → plaintext: luci_password = <plain password>
```

> ⚠️ **Verified on this device (LT18 V1.0, fw 2.1.10-20240603-104024): the login form
> has NO `salt`, so the password is POSTed in PLAINTEXT** in `luci_password`. The firmware
> JS (`/luci-static/bootstrap/js/sysauth.js`) confirms: hashing only happens when a
> `salt` input exists. Earlier attempts to SHA-256 the LT18 password will always 403.

### 2.1 New flow (salt + token, SHA-256) — LT700/5G models

**Step 1 — discover the login form:**

```
GET /
```

Parse the returned HTML for these hidden fields in the login `<form>`, plus the form
`action` URL and the selected `<option>` in `luci_language`:

```
_csrf   (hidden input)
token   (hidden input)
salt    (hidden input)
```

**Step 2 — compute the hashed password:**

```
h1            = SHA256_HEX(password + salt)
luci_password = token != "" ? SHA256_HEX(h1 + token) : h1
```

**Step 3 — submit credentials:**

```
POST <form_action>          # normally /cgi-bin/luci/
Content-Type: application/x-www-form-urlencoded
Referer: <login page URL>
Origin:  <scheme>://<router-ip>

_csrf=<csrf>
token=<token>
salt=<salt>
luci_username=<user>
luci_password=<hashed>
luci_language=en
zonename=<IANA timezone, e.g. Europe/Rome>
timeclock=<unix timestamp>
```

**Success:** `302` redirect + `Set-Cookie: sysauth_https=<session>` (or `sysauth`).

### 2.2 Legacy / plaintext flow — LT18 V1.0 (verified), older routers (e.g. LT700)

No `salt`, no `token` hashing on this device. POST the plaintext password:

```
POST /cgi-bin/luci/
Content-Type: application/x-www-form-urlencoded

_csrf=<csrf observed on login page>
token=<token observed on login page>
luci_username=admin
luci_password=<plaintext password>
luci_language=en
zonename=<IANA timezone, e.g. Europe/Rome>
timeclock=<unix timestamp>
```

**Success:** `200` + `Set-Cookie: sysauth=<session>` (as verified on LT18: POST returns
200, cookie `sysauth`, subsequent authenticated GETs return `200`).

### 2.3 Session handling

- Send the session cookie (`sysauth`, `sysauth_http`, or `sysauth_https`) with every request.
- On **HTTP 403**, the session expired → re-authenticate.
- The auth cookie name must be read from the `Set-Cookie` header — it varies by transport.

### 2.4 Model detection

The login page contains the hardware model, e.g.:

```html
<span>HW: LT700 2.0</span>
```

Useful for feature detection (see [9. Feature/capability notes](#9-featurecapability-notes)).

---

## 3. Read endpoints (GET)

All endpoints relative to `http://<router-ip>/cgi-bin/luci/`. Authenticated with the
session cookie. Responses are HTML; extract values with a parser or regex.

### 3.1 System

| Endpoint | Description | Mandatory |
|---|---|---|
| `admin/status/overview` | Dashboard overview | |
| `admin/system/status` | System status, firmware version (`(candidate)`) | |
| `admin/panel` | Main panel; often contains firmware + client counts | x |
| `admin/system/system` | System details (`(candidate)`) | |
| `admin/status/load` | CPU/RAM/load (`(candidate)`) | |

Best practice: fetch `admin/panel` + `admin/system/status`, merge results.

Fields extracted: uptime, firmware version, model, local time, CPU/RAM load.

### 3.2 Modem / Cellular

| Endpoint | Description |
|---|---|
| `admin/network/gcom/status` | Modem status |
| `admin/network/gcom/status?detail=1&iface=4g` | Rich modem status **x** |
| `admin/network/gcom?iface=4g` | **Cellular detailed page** (tabs: Status / Statistics / Settings) — verified on LT18 |
| `admin/network/gcom/statistics` | **Data usage tab**: Current / Monthly / Total traffic + **Clear history** |
| `admin/network/gcom/config` | **Settings tab**: sub-nav Cellular · APN · SMS · Data Settings · AT Command · Modem Reset |
| `admin/network/gcom/config/apn` | APN / SIM / roaming / band-lock settings + 2× APN profiles (read **and** write) |
| `admin/network/gcom/config/sms` | SMS feature enable/disable (`sms.4g.enabled`) |
| `admin/network/gcom/config/data` | Data-limit + monthly statistics + SMS-alert form (`network.4g.*_1/_2`) |
| `admin/network/gcom/atcmd?embedded=&iface=4g` | AT command page (see [4.6](#46-at-commands---adminnetworkgcomatcmd)) |

> Verified on LT18: the plain `gcom/status` card shows **Status / Network Type /
> Upload-Download** only; the richer dashboard lives at `gcom?iface=4g`. `statistics`
> and `config` are tabs of that page (no `?iface=` needed on the tab URLs).

Fields from `gcom/status` (verified): connection state, network type (LTE/4G), session
upload/download bytes. Rich status adds RSRP, RSRQ, SINR, signal %, band, cell ID,
operator, IMEI, ICCID, public IP, connected time.

### 3.3 Connected devices

| Endpoint | Description |
|---|---|
| `admin/network/devices/devlist?detail=1` | Device list (MAC/IP/rx/tx/signal) **x** |
| `admin/network/devices/status?detail=1` | Device/client counts |
| `admin/system/status/arp` | ARP table (`(candidate)`, `br-lan`) |

Per-device toggles (internet on/off, DNS filter, VPN) are togglable via the device table
(see [4.8](#48-per-device-controls)).

### 3.4 WAN (Ethernet / PPPoE / DHCP uplink)

Pattern for the primary interface `wan` (`iface=wan`), and secondary interfaces
`wanb`, `wanc`, `wand` (aliases `wan2`…`wan4`):

```
admin/network/wan/status?detail=1&iface={iface}
admin/network/wan/status?iface={iface}
admin/network/wan/config?nomodal=&iface={iface}
admin/network/wan/config/detail?nomodal=&iface={iface}
```

Newer firmware may use REST-style paths instead (`(candidate)`):

```
admin/network/wan/iface/{iface}
admin/network/wan/iface/{iface}/status
admin/network/wan/iface/{iface}/config
```

Fields: protocol, status, public IP, gateway, subnet mask, DNS, RX/TX bytes.

### 3.5 WISP (host-network wireless uplink)

Many endpoint shapes exist; probe candidates until one returns populated values:

```
admin/network/wireless/wds/status?detail=1
admin/network/wireless/wds/status            (variants: ?detail=, ?status=, ?mode=wisp)
admin/network/wireless/wds/status/detail/1/wisp
admin/network/wireless/wds/data              (also ?iface=wlan11, ?iface=wlan01)
admin/network/wireless/wds/config?nomodal=&mode=wisp
admin/network/wireless/wds/config/nomodal/wisp
admin/network/wireless/wds/config/nomodal/mode/wisp
admin/network/wireless/wds                   (variants: ?detail=, ?status=)
```

### 3.6 LAN

```
admin/network/lan/status?detail=1
admin/network/lan/status
admin/network/lan/config?nomodal=
admin/network/lan/config/detail?nomodal=
```

Fields: LAN IP, subnet, DHCP server state, clients served, gateway/DNS info.

### 3.7 DHCP

```
admin/services/dhcp/status?detail=1
```

Fields: leases, default gateway, preferred DNS.

### 3.8 Wi-Fi

```
admin/network/wireless/status?iface=wlan00    # 2.4 GHz
admin/network/wireless/status?iface=wlan10    # 5 GHz
```

Config pages (for reads *and* writes):

```
admin/network/wireless/config/combo
admin/network/wireless/config/combine
admin/network/wireless/config/uncombine
```

Fields: SSID, channel, width, tx power, client counts, hidden/isolate state.

### 3.9 VPN

Status candidates (firmware picks one protocol-specific variant):

```
admin/network/vpn/status
admin/network/vpn/status?detail=
admin/network/vpn?mvpn=
admin/network/vpn/wireguard/status        (also ?detail=, ?status=)
admin/network/vpn/openvpns/status         (also ?status=, ?detail=)
admin/network/vpn/pptp/status             (also ?status=, ?detail=)
admin/network/vpn/openvpnc/status         (also ?detail=)
```

Config:

```
admin/network/vpn/config
```

Fields: VPN enabled, active protocol, client count, site-to-site state, policy.

### 3.10 Load balancing (mwan3)

```
admin/network/mwan3/status
admin/network/mwan3/status?detail=
```

### 3.11 SMS

| Endpoint | Description |
|---|---|
| `admin/network/gcom/sms/status` | Inbox/outbox/unread counts |
| `admin/network/gcom/sms/smslist?smsbox=rec&iface=4g` | Message list (previews, no body). Boxes: `rec`, `sentsms` |
| `admin/network/gcom/sms/readsms?iface=4g&cfg=<id>&smsbox=rec` | Full message body |

### 3.12 Auto-update

```
admin/system/autoupgrade
admin/setup        # fallback location
```

### 3.13 Mesh

```
admin/network/mesh/status
admin/network/mesh
admin/network/mesh/topology
admin/network/mesh/nodes
admin/easymesh/status
admin/easymesh
admin/network/mesh/clients?clients=all
admin/network/mesh/client/devstatus?embedded=&client=<mac>
admin/network/mesh/client/devlist?embedded=&client=<mac>
```

**`admin/network/mesh/clients?clients=all` is the one true JSON endpoint.** Response is a
JSON array of objects shaped like:

```json
[
  {
    "id": "001122334455",
    "name": "Mesh AP",
    "state": "connected",
    "sysreport": {
      "hardware": "RE1200 V1.0",
      "firmware": "1.3.x",
      "ipaddr": "192.168.10.2",
      "ledstatus": "1",
      "backhaul": "wired"
    }
  }
]
```

**Verified live on LT18 V1.0 (main node only):**

```json
[{"id":"000000000000","name":"ExampleMesh","sysreport":{
  "sta":[],
  "vap":["02:00:00:00:00:04","02:00:00:00:00:05","02:00:00:00:00:06","02:00:00:00:00:07"],
  "ipaddr":"192.168.10.1","model":"R20",
  "parent":{"hop":"1","macaddr":"02:00:00:00:00:04","iface":"br-lan"},
  "macaddr":"02:00:00:00:00:04","board":"LT18","firmware":"2.1.10"}}]
```

> `id` = MAC without colons (`000000000000` = main router). `sysreport.model` = board
> codename (**R20** on LT18), `sysreport.board` = marketing model. `vap` lists the
> interface MACs; `parent.hop` shows backhaul distance. Per-node detail is fetched via
> `client/devstatus` and `client/devlist` (HTML) keyed by compact MAC.

### 3.14 Diagnostics tools (verified on LT18)

Each tool is a form that POSTs to its own page; the response contains the command output
in a `cbid.*.1._custom` textarea (plus the normal `token` + `cbi.submit=1` pattern).

| Tool | Page | Input field(s) | Output |
|---|---|---|---|
| PING | `admin/network/ping` | `ping.1.wan` (4G \| LAN), `ping.1.addr` | `ping.1._custom` |
| TRACEROUTE | `admin/network/traceroute` | `traceroute.1.wan`, `traceroute.1.addr` | `traceroute.1._custom` |
| NSLOOKUP | `admin/network/nslookup` | `nslookup.1.hostname` | `nslookup.1._custom` |
| System Log | `admin/system/status/syslog` | — (GET) | full ring log in `<textarea>` |

> The syslog page also exposes a **Download** action. Log format is `logread` style with
> timestamps (`Sun Sep 13 09:11:20 2026 kern.notice kernel: ...`).

### 3.15 Dashboard widget endpoints (verified readouts, LT18)

The home dashboard (`/cgi-bin/luci/`) AJAX-loads these — all consume them directly:

| Widget | Endpoint | Verified readout |
|---|---|---|
| Device status | `admin/network/devices/status` | devices: 4 (2.4G 3, 5G 0) |
| Bandwidth chart | `admin/network/bandwidth?iface=4g` | inline JS arrays (RX/TX); **bare path → 500** — always pass `?iface=4g` |
| Cellular card | `admin/network/gcom/status` | Connected / LTE-4G / up·down bytes |
| Wireless card | `admin/network/wireless/status` | 2.4G Enabled, Channel 8 |
| LAN card | `admin/network/lan/status` | Enabled, 192.168.10.1, MAC 02:00:00:00:00:04 |
| Mesh card | `admin/network/mesh/status` | SOLE, ExampleMesh, 1 unit |
| DHCP card | `admin/services/dhcp/status` | Enabled, 192.168.10.100→199 |
| System card | `admin/system/status` | FW 2.1.10 DE, uptime |
| WAN card | `admin/network/wan/status?detail=1&iface=wan` | Not connected / DHCP client (Ethernet WAN idle with 4G uplink) |
| Topology | `admin/network/topology` | SVG canvas (no GET content) |

### 3.16 Connected devices table (`admin/network/devices/devlist?detail=1`)

Verified columns: **No / Hostname / medium (Wired·2.4G WiFi·5G WiFi) /
IP·MAC / Real-time Rate (down·up Kbps) / Signal (dB) / Duration / Internet / Operation
(per-device toggles)**. Example rows: `example-client-1` wired @192.168.10.132 (02:00:00:00:00:01)
360.11/52.18 Kbps.

---

## 4. Write / action endpoints (POST)

### 4.1 General write pattern

1. `GET` the config page → parse hidden `token` and current form field values.
2. `POST` back to the **same page path** with the unchanged form plus your override:
   - `token` (fresh from step 1)
   - `timeclock=<unix or 0>`
   - `cbi.submit=1`
   - the target field(s), e.g. `cbid.<section>.<idx>.<key>=<value>`
   - `cbi.apply=OK` on save-style forms
   - headers: `Content-Type: application/x-www-form-urlencoded`, `Referer`, `Origin`
3. Optionally follow the AJAX "apply" workflow (below).

**Apply-to-services workflow (newer firmware):** the POST response HTML may embed:

```
$.post('...cgi-bin/luci/admin/servicectl/restart/<service>', {token: '<token>'})
$.get ('...cgi-bin/luci/admin/servicectl/status')
```

If detected, POST the restart with the supplied token, then poll the status GET until the
body is `finish` (timeout ~30 s).

### 4.2 Reboot router

```
POST admin/system/reboot/reboot

token=<page token>
timeclock=0
cbi.submit=1
cbi.apply=OK
```

### 4.3 Modem reset / restart cellular connection

```
POST admin/network/gcom/reset

token=<page token>
timeclock=0
cbi.submit=1
cbid.reset.1.reset=Modem Reset
```

> On some models "Modem Reset" is a factory reset of the modem — it *restarts* the
> cellular connection. Verify behaviour on your unit before automating.

### 4.4 Cellular / APN settings

```
POST admin/network/gcom/config/apn
```

All fields verified on LT18 V1.0 (duplicate the profile block for SIM2: `...1` vs `...2`):

| Field | Meaning | Value |
|---|---|---|
| `cbid.network.4g.disabled` | Cellular enabled | `0` = enabled, `1` = disabled |
| `cbid.network.4g.roaming` | Data roaming | `1` / `0` |
| `cbid.network.4g.simslot` | Active SIM slot | `1` / `2` |
| `cbid.network.4g.service` | Network mode | `auto`, `4g`, `3g`, `lte`, `all`, `5g`, `5gnsa_lte` (model dependent) |
| `cbid.network.4g.pdptype` | PDP type | `IP` / `IPV4V6` etc. |
| `cbid.network.4g.selband` + …`4g.ltebands` | Band lock | multiselect of LTE bands |
| `cbid.network.4g.isp` | APN profile | profile name |
| `cbid.network.4g.apn1` / `…apn2` | APN 1 / APN 2 | |
| `cbid.network.4g.username1` / `…username2` | APN username | |
| `cbid.network.4g.password1` / `…password2` | APN password | |
| `cbid.network.4g.auth1` / `…auth2` | APN auth type | PAP / CHAP / PAP+CHAP |
| `cbid.network.4g.mtu1` / `…mtu2` | APN MTU | |

Related verified writes:
- `POST admin/network/gcom/config/sms` — `cbid.sms.4g.enabled` (0/1)
- `POST admin/network/gcom/config/data` — `cbid.network.4g.*{_1,_2}`: data limits
  (`total_limit1/2`, `monthly_limit1/2`, `total_allow1/2.{tvalue,lvalue}`),
  monthly stats (`monthly1/2`, `start_date1/2`, `_total_correct1/2.tvalue/lvalue`,
  `_monthly_correct1/2.tvalue/lvalue`), SMS alerts (`alert1/2`, `usage_alert1/2`,
  `alertsms1/2`, `smsphone1/2`)
- `POST admin/network/gcom/atcmd?embedded=&iface=4g` — `cbid.atcmd.1.command` (AT string)

### 4.5 VPN settings

```
POST admin/network/vpn/config
```

| Field | Meaning | Value |
|---|---|---|
| `cbid.vpn.config.enabled` | VPN enabled | `1` / `0` |
| `cbid.vpn.config._proto` | Protocol | `openvpn`, `wireguard`, `ipsec`, `zerotier`, `pptp`, `l2tp` (client+server variants on LT18) |
| `cbid.vpn.config.filter` | Default rule | allow all / ban all |
| `cbid.vpn.config.access` | Client access | internet+local / internet / local |
| `cbid.vpn.config.s2s` | Site-to-site | `1` / `0` |
| `cbid.vpn.config.policy` | VPN policy | disable / kill switch / domain / remote subnet |
| `cbid.vpn.config._dns1` / `…_dns2` | Preferred / alternate DNS via VPN | (verified on LT18) |

### 4.6 AT commands to the modem

```
POST admin/network/gcom/atcmd?embedded=&iface=4g

token=<page token>
timeclock=0
cbi.submit=1
cbid.atcmd.1.command=AT+CSQ
cbid.atcmd.1.refresh=AT Command
```

**Response:** the AT command output is in an HTML `<textarea id="cbid.atcmd.1._custom">…</textarea>`.
Extract its contents.

### 4.7 SMS

Send (fields `phone`, `content`, submit button `send`):

```
POST admin/network/gcom/sms/smsnew?nomodal=&iface=4g

token=<page token>
timeclock=0
cbi.submit=1
cbid.smsnew.1.phone=<number>
cbid.smsnew.1.content=<text>
cbid.smsnew.1.send=Send
```

> **No validation is performed by the router** — a bad phone number or oversized message
> can "send" silently while never being delivered. Validate inputs yourself.

Delete:

```
POST admin/network/gcom/sms/delsms?iface=4g&cfg=<message id>
```

Read list/body: see [3.11](#311-sms) (token obtained from the `smslist?…&smsbox=rec` page).

### 4.8 Per-device controls

The connected-devices table exposes per-client toggles. Field names follow
`cbid.table.<row>.<feature>` (e.g. `internet`, `vpn`, `dns`), discovered from the
device list page HTML for a given MAC address. Submit the whole form with the toggle
changed, as in the general pattern.

### 4.9 Mesh actions

| Action | Endpoint |
|---|---|
| Reboot a mesh node | `admin/network/mesh/client/reboot?client=<mac>` (also `admin/network/mesh/reboot?client=<mac>`, `admin/network/mesh/node/reboot?mac=<mac>`) |
| Node LED control | `admin/network/mesh/ledctl/<device_id>` |

---

## 5. Response data — practical parsing

Responses are human-oriented HTML. The open-source parsers normalise table rows into
label/value pairs and hidden-form inputs into field values. Workable approach:

1. Convert tables (`.table`, `tr/td`) into `{label: value}` maps.
2. Grab hidden inputs (`<input type="hidden" name=… value=…>`) as config state.
3. For Wi-Fi/device signal page, parse `<input>` fields named `cbid.*`.
4. Use the `token` hidden field for every POST.

Expected labels (example set from `modem`/`wan`/`wifi`/`system` pages):

```
osi state, connection state, simstate, rssi, rsrp, rsrq, sinr, band, cell id,
network operator, imei, iccid, ip address, public ip, gateway, subnet, dns,
bytes received, bytes sent, rx bytes, tx bytes, uptime, firmware version,
ssid, channel, channel width, tx power, connected time, current traffic,
monthly traffic, total traffic, vpn_clients, client count, dhcp list length
```

---

## 6. Authentication cookie corner cases

- Cookie names: `sysauth`, `sysauth_http`, `sysauth_https`.
- Read the name from the router's `Set-Cookie`; do not hard-code.
- Some firmware doesn't validate the browser; keep a single persistent session and
  re-login on `403`.
- When under load, the router may also return `500` on login — retry.

---

## 7. Reference client (Python-style pseudo-code)

```python
import hashlib, re, requests

class Cudy:
    def __init__(self, host, user, password):
        self.base = f"http://{host}/cgi-bin/luci"
        self.s = requests.Session()
        self.user, self.password = user, password
        self.cookie_name = None

    def _sha(self, s):
        return hashlib.sha256(s.encode()).hexdigest()

    def login(self):
        home = self.s.get(self.base + "/", allow_redirects=True)
        form = re.search(r'<form[^>]*>(.*?)</form>', home.text, re.S)
        token = re.search(r'name="token"[^>]*value="([^"]*)"', home.text)
        salt  = re.search(r'name="salt"[^>]*value="([^"]*)"', home.text)
        csrf  = re.search(r'name="_csrf"[^>]*value="([^"]*)"', home.text)
        token = token.group(1) if token else ""
        salt  = salt.group(1)  if salt  else ""
        csrf  = csrf.group(1)  if csrf  else ""
        pw = self._sha(self.password + salt)
        if token:
            pw = self._sha(pw + token)
        r = self.s.post(self.base + "/", data={
            "_csrf": csrf, "token": token, "salt": salt,
            "luci_username": self.user, "luci_password": pw,
            "luci_language": "en", "timeclock": "0",
        }, allow_redirects=True)
        for c in self.s.cookies:
            if c.name.startswith("sysauth"):
                self.cookie_name = c.name
                return True
        return False

    def get(self, path):
        r = self.s.get(f"{self.base}/{path}",
                       headers={"Referer": f"{self.base}/admin"})
        return r if r.ok else None

    def post_form(self, page, fields):
        tok = re.search(r'name="token"[^>]*value="([^"]*)"',
                        self.get(page).text).group(1)
        fields = {"token": tok, "timeclock": "0", "cbi.submit": "1", **fields}
        return self.s.post(f"{self.base}/{page}", data=fields,
                           headers={"Referer": f"{self.base}/admin"})

    def system_status(self):
        return self.get("admin/system/status").text

    def modem_status(self):
        return self.get("admin/network/gcom/status?detail=1&iface=4g").text

    def reboot(self):
        return self.post_form("admin/system/reboot/reboot", {"cbi.apply": "OK"})
```

---

## 8. Full endpoint index

| Area | Endpoint | R/W | Notes |
|---|---|---|---|
| Auth | `/` + `POST /cgi-bin/luci/` | W | login |
| System | `admin/system/status` | R | |
| System | `admin/panel` | R | |
| System | `admin/status/overview` | R | candidate |
| System | `admin/status/load` | R | candidate |
| System | `admin/system/system` | R | candidate |
| System | `admin/system/autoupgrade` / `admin/setup` | R/W | auto-update |
| Reboot | `admin/system/reboot/reboot` | W | |
| Modem | `admin/network/gcom/status` | R | verified (card) |
| Modem | `admin/network/gcom?iface=4g` | R | verified: Status/Statistics/Settings tabs |
| Modem | `admin/network/gcom/statistics` | R/W | verified: current/monthly/total + clear history |
| Modem | `admin/network/gcom/config` | R | verified: settings sub-nav |
| Modem | `admin/network/gcom/config/apn` | R/W | verified (§4.4) |
| Modem | `admin/network/gcom/config/sms` | R/W | verified: `sms.4g.enabled` |
| Modem | `admin/network/gcom/config/data` | R/W | verified: limits/alerts §4.4 |
| Modem | `admin/network/gcom/reset` | W | modem reset |
| Modem | `admin/network/gcom/atcmd` (+`?embedded=&iface=4g`) | W | AT commands, verified |
| Usage | `admin/network/gcom/statistics?iface=4g` | R | |
| SMS | `admin/network/gcom/sms/status` | R | |
| SMS | `admin/network/gcom/sms/smslist?smsbox=rec&iface=4g` | R | previews |
| SMS | `admin/network/gcom/sms/readsms?iface=4g&cfg=<id>&smsbox=rec` | R | |
| SMS | `admin/network/gcom/sms/smsnew?nomodal=&iface=4g` | W | send |
| SMS | `admin/network/gcom/sms/delsms?iface=4g&cfg=<id>` | W | |
| Devices | `admin/network/devices/devlist?detail=1` | R/W | per-device toggles |
| Devices | `admin/network/devices/status?detail=1` | R | |
| ARP | `admin/system/status/arp` | R | candidate |
| WiFi | `admin/network/wireless/status?iface=wlan00` | R | 2.4G |
| WiFi | `admin/network/wireless/status?iface=wlan10` | R | 5G |
| WiFi | `admin/network/wireless/config` | R/W | verified: Smart Connect toggle |
| WiFi | `admin/network/wireless/config/combine` | R/W | verified: smart-connect + shared settings |
| WiFi | `admin/network/wireless/config/uncombine` | R/W | verified: per-band settings |
| WiFi | `admin/network/wireless/config/simple` | R/W | verified: wizard SSID/PSK |
| WiFi | `admin/network/wireless/guest` | R/W | verified: wlan02/wlan12 + access_filter |
| WiFi | `admin/network/wireless/wsc` | R/W | verified: WPS |
| WISP | `admin/network/wireless/wds/config` | R/W | verified: host-network scan |
| LAN | `admin/network/lan/status` / `...?detail=1` | R | |
| LAN | `admin/network/lan/config?nomodal=` | R/W | verified |
| LAN | `admin/network/wan/switch` | R/W | verified: `lanwan.1.lanwan` |
| DHCP | `admin/services/dhcp/status?detail=1` | R | |
| DHCP | `admin/services/dhcp/config/general` | R/W | verified: `dhcp.lan.*` |
| IPv6 | `admin/network/ipv6/config` | R/W | verified: relay/SLAAC/passthrough/464XLAT/MAP-E/DS-Lite |
| IGMP | `admin/network/igmp` | R/W | verified: snooping/proxy/version |
| QoS | `admin/network/eqos` | R/W | verified: eqos speed cap |
| DNS | `admin/network/dns` | R/W | verified: override + DoT (Cloudflare/Google/Quad9/NextDNS) |
| DDNS | `admin/network/ddns` | R/W | verified: ~90 providers |
| Routes | `admin/network/routes` | R/W | static routes (table) |
| Forwards | `admin/network/forwards` | R/W | port forwards (table) |
| Trigger | `admin/network/trigger` | R/W | port trigger (table) |
| DMZ | `admin/network/dmz` | R/W | verified |
| Ping-check | `admin/network/pingcheck` | R/W | verified: online detection ICMP/TCP |
| TTL | `admin/network/ttl` | R/W | verified: `firewall…ttl_fix` |
| WOL | `admin/network/timewol` | R/W | scheduled WOL (table) |
| UPnP | `admin/network/upnp` | R/W | verified: `upnpd.1.enabled` |
| Firewall | `admin/network/firewall` | R/W | verified: SPI/DoS/ping |
| MAC filter | `admin/network/macfilter` | R/W | verified |
| IP filter | `admin/network/ipfilter` | R/W | verified |
| Domain filter | `admin/network/dnsfilter` | R/W | verified |
| ARP bind | `admin/network/arpbind` | R/W | verified |
| WiFi schedule | `admin/network/wifi_schedule` | R/W | verified |
| ALG | `admin/network/alg` | R/W | verified: IPSec/L2TP/PPTP/FTP/TFTP/H323/SIP/RTSP |
| Time | `admin/system/systime` / `admin/system/timezone` | R/W | verified |
| Firmware | `admin/network/mesh/batupgrade` | R/W | verified: local upload |
| Backup | `admin/system/backup` | R/W | verified: generate/restore |
| Admin | `admin/system/administration` | R/W | verified: local/remote mgmt |
| Admin | `admin/system/password` | R/W | verified: change login pw |
| Language | `admin/system/language` | R/W | verified: 27 languages |
| Schedule | `admin/system/autoreboot` | R/W | verified: timed reboot |
| Factory | `admin/system/reset` | W | verified: reset to defaults |
| CWMP | `admin/system/cwmp` | R/W | verified: TR069/TR098/TR181 + STUN |
| Diagnostics | `admin/network/{ping,traceroute,nslookup}` | W | verified §3.14 |
| Diagnostics | `admin/system/status/syslog` | R | verified: full log |
| WAN | `admin/network/wan/status?detail=1&iface=<i>` | R | |
| WAN | `admin/network/wan/config?nomodal=&iface=<i>` | R/W | |
| WAN | `admin/network/wan/iface/<i>[/status|/config]` | R | candidate |
| WISP | `admin/network/wireless/wds/...` | R/W | many variants |
| LB | `admin/network/mwan3/status` | R | load balancing |
| VPN | `admin/network/vpn/status` | R | |
| VPN | `admin/network/vpn/config` | R/W | |
| VPN | `admin/network/vpn/{wireguard,openvpns,openvpnc,pptp}/status` | R | |
| Mesh | `admin/network/mesh` (+`/status`,`/topology`,`/nodes`) | R | |
| Mesh | `admin/network/mesh/clients?clients=all` | R | **JSON** |
| Mesh | `admin/network/mesh/client/devstatus?embedded=&client=<mac>` | R | |
| Mesh | `admin/network/mesh/client/devlist?embedded=&client=<mac>` | R | |
| Mesh | `admin/network/mesh/client/reboot?client=<mac>` | W | reboot node |
| Mesh | `admin/network/mesh/ledctl/<id>` | W | LED control |
| Mesh | `admin/easymesh` (+`/status`) | R | candidate |
| Apply | `admin/servicectl/status` / `.../restart/<svc>` | W | AJAX apply flow |

---

## 9. Feature/capability notes

Not every model exposes every page. Treat these as a coarse capability map:

- **Modem/SMS/AT/data-usage:** only on cellular models (`gcom` family).
- **Wi-Fi:** `wlan00`=2.4G, `wlan10`=5G on most; newer models use `wlan0`/`wlan1` shapes.
- **Smart Connect:** presence of `admin/network/wireless/config/combo` page.
- **Mesh:** `easymesh` vs `mesh` naming differs by firmware; probe both.
- **WISP:** only when the device supports WISP/wireless-uplink mode.
- **VPN protocols:** availability varies (WireGuard/OpenVPN/IPsec/ZeroTier/PPTP/L2TP).
- **Load balancing / multiple WAN:** only on multi-WAN-capable models.

Recommended flow: probe each candidate endpoint, keep the one whose parsed values are
most populated (the HA integration scores candidates this way).

---

## 10. Sources & references

- https://github.com/usersaynoso/ha-cudy-router — endpoint matrix in `router_data.py`,
  write logic in `router.py`, parsers in `parser*.py`
- https://github.com/sebcej/cudy-admin-api — minimal Go client (LT700V 2.1.15 DE)
- https://github.com/corebonts/hass-cudy-router — LTE-focused scraper
- Cudy device emulators at https://support.cudy.com — offline testing per model
- Cudy product pages (LT700 2.0, LT12, LT15E) — feature matrix context

---

## 11. Device-verified map — Cudy LT18 V1.0 (fw 2.1.10-20240603-104024)

The endpoint map comes from a read-only probe of this firmware.
"Verified" = the endpoint returned 200 with the listed fields/HTML on the actual unit.

### 11.1 Login (verified)
- **Plaintext password** — form has no `salt` (§2.0). POST `/cgi-bin/luci/` with
  `luci_username=admin`, `luci_password=<plain>`, `_csrf`, `token`, `zonename`,
  `timeclock`, `luci_language` → 200 + `sysauth` cookie.
- Unauthenticated `GET /cgi-bin/luci/` returns **403 with the login form embedded**.

### 11.2 Confirmed write pages (endpoint → section in UI)

| UI page | Endpoint (POST target) | Verified fields |
|---|---|---|
| Cellular / APN | `admin/network/gcom/config/apn` | §4.4 |
| SMS enable | `admin/network/gcom/config/sms` | `sms.4g.enabled` |
| Data usage mgmt | `admin/network/gcom/config/data` | §4.4 data block |
| AT command | `admin/network/gcom/atcmd` | `atcmd.1.command` |
| Modem reset | `admin/network/gcom/reset` | reset confirm |
| VPN | `admin/network/vpn/config` | §4.5 |
| Wireless SmartConnect | `admin/network/wireless/config` →`…/combine`, `…/uncombine` | `wireless.wlan00.*`, `wlan10.*` |
| Wireless basic (wizard) | `admin/network/wireless/config/simple` | `wlan00.*` + `wlan10.*` (ssid/encryption/key) |
| Guest network | `admin/network/wireless/guest` | `wireless.wlan02.*`, `wlan12.*`, `network.guest.access_filter` |
| WISP | `admin/network/wireless/wds/config` | scan / reselect host networks |
| LAN | `admin/network/lan/config` | `network.lan.{ipaddr,netmask}`, `network.lan2.*` |
| LAN/WAN switch | `admin/network/wan/switch` | `lanwan.1.lanwan` |
| DHCP | `admin/services/dhcp/config/general` | `dhcp.lan.{ignore,start,limit,dns1,dns2,_leasetime.*}` |
| IPv6 | `admin/network/ipv6/config` | `network.lan.{ipv6,wan6,ip6type,_ip6addr,_ip6gw,_ip6prefix,_dns1,_dns2,static_macaddr,static_mtu}` |
| IGMP | `admin/network/igmp` | `igmpproxy.cfg0252f4.{igmp_snooping,enable,version}` |
| QoS | `admin/network/eqos` | `eqos.cfg02613d.{enabled,download,upload}` + per-IP rules |
| Custom DNS (DoT) | `admin/network/dns` | `dhcp.cfg02411c.{force,rebind_protection,_dns,dot,_id,_resolver1..4,_tls_auth_name,_dns1,_dns2}` |
| DDNS | `admin/network/ddns` | `ddns.myddns.{enabled,service_name,domain,username,password,param_enc,param_opt,check_interval,force_interval}` |
| Online Detection | `admin/network/pingcheck` | `pingcheck.cfg02548a.{enable,target,host,timeout,interval,protocol,tcp_port}` |
| TTL | `admin/network/ttl` | `firewall.cfg02e63d.{ttl_fix,ttl}` |
| UPnP | `admin/network/upnp` | `upnpd.1.enabled` |
| Firewall | `admin/network/firewall` | `firewall.cfg02e63d.{spi,dos,ping}` |
| MAC filter | `admin/network/macfilter` | `filter.macfilter.rule`, `filter.cfg056152.{macaddr,hostname}` |
| IP filter | `admin/network/ipfilter` | `filter.ipfilter.rule` + table |
| Domain filter | `admin/network/dnsfilter` | `filter.dnsfilter.rule` + table |
| IP/MAC bind | `admin/network/arpbind` | ARP table (client-side rows) |
| WPS | `admin/network/wireless/wsc` | start + status |
| WiFi schedule | `admin/network/wifi_schedule` | `wifi_schedule.cfg023fd6.enabled` |
| ALG | `admin/network/alg` | `filter.alg.{ipsec,l2tp,pptp,ftp,tftp,h323,sip,rtsp}` |
| System time | `admin/system/systime` | `system.cfg02e48a.timezone`, `system.ntp.{settime,server,current}` |
| Timezone (wizard) | `admin/system/timezone` | `system.cfg02e48a.timezone` |
| Firmware upload | `admin/network/mesh/batupgrade` | `upgrade.1.firmware` |
| Firmware auto-update | `admin/system/autoupgrade` | `upgrade.1.{auto_upgrade,upgrade_time,firmware}` |
| Backup / Restore | `admin/system/backup` | `backup.1.restore` |
| Administration | `admin/system/administration` | `filter.localweb.{force_https,rule,maclist}`, `filter.remoteweb.{enabled,https_port,rule,src_ip}` |
| Admin password | `admin/system/password` | `luci._pass.{user,pw1..3,salt,sha}` (client-side hash) |
| Language | `admin/system/language` | `luci.main.lang` (27 languages) |
| Timed reboot | `admin/system/autoreboot` | `system.reboot.{enable,week,hour,min}` |
| Reboot | `admin/system/reboot/reboot` | confirm |
| Reset | `admin/system/reset` | confirm (shows factory defaults) |
| TR069 | `admin/system/cwmp` | `cwmp.info.*` (ACS, conn-request auth, STUN) |
| Diagnostics | §3.14 | ping / traceroute / nslookup / syslog |
| Static routes / forwards / trigger / DMZ / WOL | `admin/network/{routes,forwards,trigger,dmz,timewol}` | table-based (rows added client-side) |

### 11.3 Factory defaults (verified, shown on the Reset page)
- The Reset page showed the default LAN IP (`192.168.10.1`) and the factory
  Wi-Fi credentials assigned to the device.
- Platform from log: MediaTek **MT7621** (MIPS 1004Kc), 256 MB RAM, kernel 4.4.140 (LEDE).

### 11.4 Deviations from the generic reference above
- Login is **plaintext**, not salt+token (§2).
- Rich cellular status lives at `admin/network/gcom?iface=4g` not
  `gcom/status?detail=1&iface=4g` (which is still 200) — probe both.
- Wi-Fi iface shapes are `wlan00/wlan10` (+`wlan02/wlan12` guest); no `combo` page;
  Smart Connect toggles between `…/config/combine` and `…/config/uncombine`.
- QoS = **eqos** (bandwidth cap) — no SQM page on this build.
- No `/cgi-bin/luci/admin/network/gcom/sms/…` SMS manager tabs beyond the enable toggle
  (`gcom/config/sms`); message send uses the API in §4.7.
- Bandwidth chart **requires `?iface=4g`** (bare `admin/network/bandwidth` → 500;
  `?iface=usb0` also 500 — the cellular iface is `4g` on this model).
- Mesh identity: `sysreport.model` = **R20** (board), `sysreport.board` = **LT18**,
  firmware `2.1.10` — use `board`/`model` for device detection, not `state` (no
  `state` field on this build).
- Ethernet WAN (`iface=wan`) is DHCP-client and shows **Not connected** when 4G is the
  active uplink (expected).
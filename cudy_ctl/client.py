"""Authenticated LuCI reads and explicitly confirmed router controls."""

from __future__ import annotations

import hashlib
import http.client
import http.cookiejar
import logging
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser

from . import parsers
from .models import DeviceProfile

LOG = logging.getLogger(__name__)
LUCI = "/cgi-bin/luci/"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
AUTH_STATUSES = {302, 303, 401, 403}
QUERY_FIELDS = {
    "admin/network/gcom/status": {"detail": "1", "iface": None},
    "admin/network/gcom/statistics": {"iface": None},
    "admin/system/status/ifstat": {},
    "admin/network/devices/devlist": {"detail": "1"},
    "admin/network/mesh/status": {},
    "admin/network/mesh/clients": {"clients": "all"},
    "admin/network/lan/status": {"detail": "1"},
    "admin/network/wan/status": {"detail": "1", "iface": None},
    "admin/network/wireless/status": {"iface": None},
    "admin/system/status": {},
    "admin/system/status/arp": {},
    "admin/system/status/ip4routes": {},
    "admin/network/gcom/config/data": {"embedded": "", "iface": None},
}
ALLOWED_PATHS = frozenset(QUERY_FIELDS)
IFACE = re.compile(r"[A-Za-z0-9_-]{1,32}")
MAC = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")


class RouterError(RuntimeError):
    """Router communication or response error."""


class SafetyViolation(RouterError):
    """An action was outside the client's allowed operations."""


def query_path(path: str, params: dict[str, str]) -> str:
    return f"{path}?{urllib.parse.urlencode(params)}" if params else path


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class _Response:
    status: int
    body: str
    location: str = ""


class _Inputs(HTMLParser):
    def __init__(self, body: str) -> None:
        super().__init__()
        self.inputs: dict[str, str] = {}
        self.hidden: dict[str, str] = {}
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        if tag == "input":
            fields = dict(attrs)
            name = fields.get("name")
            if name and "disabled" not in fields:
                value = fields.get("value") or ""
                self.inputs[name] = value
                if (fields.get("type") or "").lower() == "hidden":
                    self.hidden[name] = value


def _is_login(body: str) -> bool:
    return bool(re.search(r"""name\s*=\s*["']?luci_password\b""", body, re.I))


class ReadOnlyRouterClient:
    """A sequential, paced LuCI session. Auth credentials are POSTed at login."""

    ALLOWED_PATHS = ALLOWED_PATHS

    def __init__(
        self, base_url: str, user: str, password: str, *, request_interval: float = 0.2
    ) -> None:
        url = urllib.parse.urlsplit(base_url)
        if (url.scheme not in {"http", "https"} or not url.hostname
                or url.username is not None or url.path not in {"", "/"}
                or url.query or url.fragment or url.port == 0):
            raise ValueError("CUDY_BASE_URL must be an HTTP(S) origin without credentials")
        if not math.isfinite(request_interval) or request_interval < 0:
            raise ValueError("request interval must be finite and nonnegative")
        self.base_url = base_url.rstrip("/")
        self.user = user
        self.password = password
        self.request_interval = request_interval
        self._next_request = 0.0
        self._lock = threading.RLock()
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
            _NoRedirect(),
        )

    def _request(
        self, method: str, path: str, *, data: dict[str, str] | None = None,
        referer: str = "admin/",
    ) -> _Response:
        if method not in {"GET", "POST"}:
            raise SafetyViolation("unsupported HTTP method")
        url = self.base_url + LUCI + path
        headers = {"User-Agent": USER_AGENT, "Referer": self.base_url + LUCI + referer}
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers.update({
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.base_url,
            })
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        remaining = self._next_request - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        try:
            try:
                response = self._opener.open(req, timeout=10)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                data_bytes = response.read(1024 * 1024 + 1)
                if len(data_bytes) > 1024 * 1024:
                    raise RouterError("router response exceeds 1 MiB")
                return _Response(
                    response.code, data_bytes.decode("utf-8", "replace"),
                    response.headers.get("Location", ""),
                )
        except (OSError, http.client.HTTPException):
            return _Response(0, "")
        finally:
            self._next_request = time.monotonic() + self.request_interval

    def login(self) -> bool:
        with self._lock:
            self._cookie_jar.clear()
            response = self._request("GET", "admin/")
            if not _is_login(response.body):
                response = self._request("GET", "")
            if not _is_login(response.body):
                return False
            fields = _Inputs(response.body).inputs
            token = fields.get("token", "")
            password = self.password
            if "salt" in fields:
                password = hashlib.sha256((password + fields["salt"]).encode()).hexdigest()
                if token:
                    password = hashlib.sha256((password + token).encode()).hexdigest()
            form = {
                "_csrf": fields.get("_csrf", ""), "token": token, "zenename": "",
                "zonename": "UTC", "timeclock": str(int(time.time())), "luci_language": "auto",
                "luci_username": self.user, "luci_password": password,
            }
            result = self._request("POST", "", data=form, referer="")
            return result.status in {200, 302, 303} and any(
                c.name.startswith("sysauth") and c.value for c in self._cookie_jar
            )

    def get(self, path: str, *, retries: int = 2, backoff: float = 0.35) -> str:
        """Fetch a GET endpoint with validated query fields and bounded retries."""
        base, _, query = path.partition("?")
        if base not in ALLOWED_PATHS or "#" in path:
            raise SafetyViolation(f"endpoint is outside the read allowlist: {base!r}")
        params = urllib.parse.parse_qsl(query, keep_blank_values=True)
        allowed = QUERY_FIELDS[base]
        if len(dict(params)) != len(params) or any(
            key not in allowed or (not IFACE.fullmatch(value) if key == "iface" else value != allowed[key])
            for key, value in params
        ):
            raise SafetyViolation(f"unsupported query for {base!r}")
        with self._lock:
            return self._get(query_path(base, dict(params)), retries, backoff)

    def _get(self, path: str, retries: int = 2, backoff: float = 0.35) -> str:
        for attempt in range(retries + 1):
            response = self._request("GET", path)
            auth_error = response.status in AUTH_STATUSES or _is_login(response.body)
            if response.status == 200 and not auth_error and response.body.strip():
                return response.body
            if not auth_error and response.status not in {0, 408, 429} and response.status < 500:
                raise RouterError(f"HTTP {response.status} for {path}")
            if attempt == retries:
                break
            if auth_error and not self.login():
                LOG.debug("router login did not establish a session")
            if backoff:
                time.sleep(backoff * (attempt + 1))
        raise RouterError(f"failed to fetch {path} after {retries + 1} attempts")


@dataclass(frozen=True)
class ControlPlan:
    action: str
    method: str
    endpoint: str


class ControlRouterClient(ReadOnlyRouterClient):
    """Explicit CBI actions. Dry runs return a plan without making requests."""

    def _control(
        self, action: str, path: str, fields: dict[str, str] | None = None,
        *, dry_run: bool = False, confirmed: bool = False,
        form_path: str | None = None, device_mac: str | None = None,
    ) -> ControlPlan | str:
        method = "GET" if fields is None else "POST"
        if dry_run:
            return ControlPlan(action, method, path)
        if method == "POST" and not confirmed:
            raise SafetyViolation(f"{action} requires confirmation")
        with self._lock:
            page = self._get(form_path or path)
            if fields is None:
                return page
            hidden = _Inputs(page).hidden
            tokens = {name: hidden[name] for name in ("token", "_csrf") if hidden.get(name)}
            if not tokens:
                raise RouterError("control form is missing its token/CSRF field")
            data = {**tokens, "timeclock": "0", "cbi.submit": "1", **fields}
            if device_mac is not None:
                field = parsers.device_internet_field(page, device_mac)
                marker = field.replace("cbid.", "cbi.cbe.", 1)
                data.update({field: fields["internet"], marker: hidden.get(marker, "1")})
                del data["internet"]
            result = self._request("POST", path, data=data, referer=form_path or path)
            # Retrying a POST can repeat a side effect after a lost response.
            if result.status in {302, 303} and result.location and not _is_login(result.body):
                target = urllib.parse.urlsplit(urllib.parse.urljoin(self.base_url + LUCI + path, result.location))
                expected = urllib.parse.urlsplit(self.base_url + LUCI + (form_path or path))
                if (target.scheme, target.netloc, target.path) == (expected.scheme, expected.netloc, expected.path):
                    return result.body
            if result.status != 200 or _is_login(result.body):
                raise RouterError(f"{action} returned HTTP {result.status}; verify the outcome on the router")
            if re.search(r"""class=["'][^"']*\bcbi-(?:value-)?error\b""", result.body):
                raise RouterError(f"{action} was rejected by the router form")
            return result.body

    def reboot(self, *, dry_run: bool = False, confirmed: bool = False) -> ControlPlan | str:
        return self._control(
            "reboot", "admin/system/reboot/reboot", {"cbi.apply": "OK"},
            dry_run=dry_run, confirmed=confirmed,
        )

    def modem_reset(self, *, dry_run: bool = False, confirmed: bool = False) -> ControlPlan | str:
        return self._control(
            "modem-reset", "admin/network/gcom/reset", {"cbid.reset.1.reset": "Modem Reset"},
            dry_run=dry_run, confirmed=confirmed,
        )

    def at(
        self, command: str, *, iface: str = DeviceProfile().cellular_iface,
        dry_run: bool = False, confirmed: bool = False,
    ) -> ControlPlan | str:
        if not re.fullmatch(r"AT[ -~]{0,253}", command, re.I):
            raise ValueError("expected a single printable AT command")
        result = self._control(
            "at", self._cellular_path("atcmd", iface, embedded=""),
            {"cbid.atcmd.1.command": command, "cbid.atcmd.1.refresh": "AT Command"},
            dry_run=dry_run, confirmed=confirmed,
        )
        return parsers.at_output(result) if isinstance(result, str) else result

    def sms_list(
        self, *, box: str = "rec", iface: str = DeviceProfile().cellular_iface,
        dry_run: bool = False,
    ) -> ControlPlan | list[dict[str, str]]:
        result = self._control("sms list", self._sms_list_path(iface, box), dry_run=dry_run)
        if isinstance(result, ControlPlan):
            return result
        return parsers.sms_messages(result)

    def sms_send(
        self, phone: str, text: str, *, iface: str = DeviceProfile().cellular_iface,
        dry_run: bool = False, confirmed: bool = False,
    ) -> ControlPlan | str:
        if not re.fullmatch(r"\+?[0-9]{3,15}", phone) or not text.strip() or len(text) > 160:
            raise ValueError("SMS requires a 3–15 digit number and 1–160 characters")
        return self._control(
            "sms send", self._cellular_path("sms/smsnew", iface, nomodal=""),
            {"cbid.smsnew.1.phone": phone, "cbid.smsnew.1.content": text, "cbid.smsnew.1.send": "Send"},
            dry_run=dry_run, confirmed=confirmed,
        )

    def sms_delete(
        self, message_id: str, *, box: str = "rec", iface: str = DeviceProfile().cellular_iface,
        dry_run: bool = False, confirmed: bool = False,
    ) -> ControlPlan | str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", message_id):
            raise ValueError("invalid SMS message ID")
        return self._control(
            "sms delete", self._cellular_path("sms/delsms", iface, cfg=message_id), {},
            form_path=self._sms_list_path(iface, box), dry_run=dry_run, confirmed=confirmed,
        )

    def device_internet(
        self, mac: str, *, block: bool, dry_run: bool = False, confirmed: bool = False,
    ) -> ControlPlan | str:
        if not MAC.fullmatch(mac):
            raise ValueError("expected a colon-separated MAC address")
        action = "block" if block else "unblock"
        return self._control(
            f"device-internet {action}", "admin/network/devices/devlist?detail=1",
            {"internet": "0" if block else "1"},
            device_mac=mac, dry_run=dry_run, confirmed=confirmed,
        )

    @staticmethod
    def _cellular_path(page: str, iface: str, **params: str) -> str:
        if not IFACE.fullmatch(iface):
            raise ValueError("invalid cellular interface")
        return query_path(f"admin/network/gcom/{page}", {**params, "iface": iface})

    def _sms_list_path(self, iface: str, box: str) -> str:
        if box not in {"rec", "sentsms"}:
            raise ValueError("SMS box must be rec or sentsms")
        return self._cellular_path("sms/smslist", iface, smsbox=box)

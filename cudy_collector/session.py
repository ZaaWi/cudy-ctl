"""Read-only HTTP session against the Cudy LuCI web UI.

Ported from the working probe (/tmp/opencode/cudy_probe.py). This module NEVER
performs write operations: login is a plaintext/salted password POST (needed to
obtain the sysauth cookie) and every data fetch is a GET. There is no code path
that can toggle, apply, reboot, or send. The endpoint allowlist in collector.py
enforces that only GET endpoints are ever requested.
"""
from __future__ import annotations

import hashlib
import http.cookiejar
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Tuple

LOG = logging.getLogger("cudy.session")

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


class RouterError(Exception):
    """Base error for router communication."""


class SafetyViolation(RouterError):
    """A non-allowlisted (potentially mutating) operation was attempted."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not let a router response bypass the GET allowlist or leak cookies.
        return None


class RouterClient:
    """A session that can log in and GET allowlisted read-only endpoints."""

    def __init__(self, base_url: str, user: str, password: str,
                 allowed_paths: set[str]) -> None:
        self.base_url = base_url.rstrip("/")
        self.user = user
        self.password = password
        self.allowed_paths = set(allowed_paths)
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar), _NoRedirect()
        )
        self._lock = threading.RLock()

    # -- low-level request -------------------------------------------------
    def _request(self, method: str, path: str, *, data: Optional[dict] = None,
                 referer: Optional[str] = None) -> Tuple[int, str]:
        url = f"{self.base_url}/cgi-bin/luci/{path.lstrip('/')}"
        headers = {
            "User-Agent": UA,
            "Referer": referer or f"{self.base_url}/cgi-bin/luci/admin",
        }
        body = None
        if data:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Origin"] = self.base_url
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=10) as resp:
                body = resp.read(1024 * 1024 + 1)
                if len(body) > 1024 * 1024:
                    raise RouterError("router response exceeds 1 MiB")
                return resp.status, body.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as e:
            return 0, str(e)

    # -- auth ---------------------------------------------------------------
    def _hidden(self, html: str, name: str) -> str:
        m = re.search(r'name="%s"[^>]*value="([^"]*)"' % re.escape(name), html)
        return m.group(1) if m else ""

    def login(self) -> bool:
        with self._lock:
            self._cookie_jar.clear()
            code, html = self._request("GET", "admin/")
            csrf = self._hidden(html, "_csrf")
            token = self._hidden(html, "token")
            has_salt = bool(re.search(r'name="salt"', html))
            if has_salt:
                h = hashlib.sha256((self.password + self._hidden(html, "salt")).encode()).hexdigest()
                pw = hashlib.sha256((h + token).encode()).hexdigest() if token else h
            else:
                pw = self.password  # plaintext per sysauth.js
            data = {
                "_csrf": csrf, "token": token, "zenename": "", "zonename": "UTC",
                "timeclock": str(int(time.time())), "luci_language": "auto",
                "luci_username": self.user, "luci_password": pw,
            }
            code, _ = self._request("POST", "", data=data, referer=f"{self.base_url}/cgi-bin/luci/")
            cookies = {c.name: c.value for c in self._cookie_jar}
            ok = code in (200, 302, 303) and any(n.startswith("sysauth") for n in cookies)
            LOG.debug("login POST=%s cookies=%s ok=%s", code, sorted(cookies), ok)
            return ok

    # -- fetch ---------------------------------------------------------------
    def get(self, path: str, *, retries: int = 2, backoff: float = 2.0) -> str:
        """GET an allowlisted read-only endpoint; re-login on auth errors."""
        with self._lock:
            return self._get(path, retries=retries, backoff=backoff)

    def _get(self, path: str, *, retries: int, backoff: float) -> str:
        base = path.split("?", 1)[0]
        if base not in self.allowed_paths:
            raise SafetyViolation(f"endpoint not allowlisted for read-only GET: {path!r}")
        for attempt in range(retries + 1):
            code, html = self._request("GET", path)
            login_page = bool(re.search(r'name=[\"\']luci_password[\"\']', html))
            if code == 200 and not login_page and html.strip():
                return html
            if code in (401, 403, 302, 303) or login_page:
                LOG.warning("auth error %s on %s (attempt %d)", code, path, attempt)
                self.login()
                time.sleep(backoff * (attempt + 1))
                continue
            if code == 0 or code >= 500:
                LOG.warning("network error fetching %s (attempt %d)", path, attempt)
                time.sleep(backoff * (attempt + 1))
                continue
            raise RouterError(f"HTTP {code} for {path}")
        raise RouterError(f"failed to fetch {path} after {retries + 1} attempts")

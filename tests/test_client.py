import hashlib
import http.cookiejar
from unittest.mock import Mock

import pytest

from cudy_ctl.cli import main
from cudy_ctl.client import ControlPlan, ControlRouterClient, ReadOnlyRouterClient, RouterError, SafetyViolation, _Response
from tests import fixture

CELLULAR = "admin/network/gcom/status?detail=1&iface=4g"
FORM = """<form><input value="session-token" type="hidden" name="token">
<input name='_csrf' value='csrf-value' type='hidden'></form>"""
LOGIN = '<input name="luci_password" type="password">' + FORM


@pytest.mark.parametrize("status", [200, 302, 303, 401, 403])
def test_read_reauthenticates_and_retries_auth_failure(status):
    client = ReadOnlyRouterClient("http://router.invalid", "admin", "example")
    client._request = Mock(side_effect=[_Response(status, LOGIN if status == 200 else ""), _Response(200, "status")])
    client.login = Mock(return_value=True)
    assert client.get(CELLULAR, backoff=0) == "status"
    client.login.assert_called_once_with()
    assert [item.args for item in client._request.call_args_list] == [("GET", CELLULAR)] * 2


@pytest.mark.parametrize("salt", [None, "", "router-salt"])
def test_salted_and_plaintext_login_forms(salt):
    client = ReadOnlyRouterClient("http://router.invalid", "admin", "example")
    login_page = LOGIN if salt is None else LOGIN + f'<input name="salt" value="{salt}" type="hidden">'

    def request(method, path, **kwargs):
        if method == "GET":
            return _Response(302, "") if path == "admin/" else _Response(403, login_page)
        password = "example"
        if salt is not None:
            password = hashlib.sha256((password + salt).encode()).hexdigest()
            password = hashlib.sha256((password + "session-token").encode()).hexdigest()
        assert method == "POST" and path == ""
        assert kwargs["data"]["luci_password"] == password
        assert kwargs["data"]["luci_username"] == "admin"
        assert kwargs["data"]["_csrf"] == "csrf-value"
        client._cookie_jar.set_cookie(http.cookiejar.Cookie(
            0, "sysauth", "example-session", None, False, "router.invalid", True, False,
            "/", True, False, None, True, None, None, {},
        ))
        return _Response(302, "")

    client._request = Mock(side_effect=request)
    assert client.login()
    assert [req.args for req in client._request.call_args_list] == [("GET", "admin/"), ("GET", ""), ("POST", "")]


def test_sequential_request_pacing(monkeypatch):
    client = ReadOnlyRouterClient("http://router.invalid", "admin", "example", request_interval=0.25)
    response = Mock(code=200, headers={})
    response.read.return_value = b"status"
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock()
    client._opener = Mock()
    client._opener.open.return_value = response
    clock = Mock(return_value=100.0)
    sleep = Mock()
    monkeypatch.setattr("cudy_ctl.client.time.monotonic", clock)
    monkeypatch.setattr("cudy_ctl.client.time.sleep", sleep)
    assert client.get(CELLULAR) == "status"
    assert client.get(CELLULAR) == "status"
    sleep.assert_called_once_with(0.25)
    for request in client._opener.open.call_args_list:
        assert request.args[0].get_method() == "GET"


@pytest.mark.parametrize("method,args,kwargs", [
    ("reboot", (), {}),
    ("modem_reset", (), {}),
    ("at", ("AT+CSQ",), {}),
    ("sms_send", ("+15550100000", "example"), {}),
    ("sms_delete", ("42",), {}),
    ("device_internet", ("02:00:00:00:00:01",), {"block": True}),
])
def test_control_requires_confirmation_and_dry_run_does_not_contact_router(method, args, kwargs):
    client = ControlRouterClient("http://router.invalid", "admin", "example")
    client._request = Mock()
    operation = getattr(client, method)
    with pytest.raises(SafetyViolation, match="requires confirmation"):
        operation(*args, **kwargs)
    assert isinstance(operation(*args, dry_run=True, confirmed=True, **kwargs), ControlPlan)
    client._request.assert_not_called()


@pytest.mark.parametrize("method,args,form,post,fields", [
    ("reboot", (), "admin/system/reboot/reboot", "admin/system/reboot/reboot", {"cbi.apply": "OK"}),
    ("modem_reset", (), "admin/network/gcom/reset", "admin/network/gcom/reset",
     {"cbid.reset.1.reset": "Modem Reset"}),
    ("at", ("AT+CSQ",), "admin/network/gcom/atcmd?embedded=&iface=4g",
     "admin/network/gcom/atcmd?embedded=&iface=4g",
     {"cbid.atcmd.1.command": "AT+CSQ", "cbid.atcmd.1.refresh": "AT Command"}),
    ("sms_send", ("+15550100000", "hello"), "admin/network/gcom/sms/smsnew?nomodal=&iface=4g",
     "admin/network/gcom/sms/smsnew?nomodal=&iface=4g",
     {"cbid.smsnew.1.phone": "+15550100000", "cbid.smsnew.1.content": "hello", "cbid.smsnew.1.send": "Send"}),
    ("sms_delete", ("42",), "admin/network/gcom/sms/smslist?smsbox=rec&iface=4g",
     "admin/network/gcom/sms/delsms?cfg=42&iface=4g", {}),
])
def test_confirmed_controls_submit_one_tokenized_cbi_form(method, args, form, post, fields):
    client = ControlRouterClient("http://router.invalid", "admin", "example")
    client._request = Mock(side_effect=[
        _Response(200, FORM), _Response(200, '<textarea id="cbid.atcmd.1._custom">&gt; OK</textarea>'),
    ])
    result = getattr(client, method)(*args, confirmed=True)
    assert [req.args for req in client._request.call_args_list] == [("GET", form), ("POST", post)]
    assert client._request.call_args.kwargs == {
        "referer": form, "data": {"token": "session-token", "_csrf": "csrf-value",
                                 "cbi.submit": "1", "timeclock": "0", **fields},
    }
    if method == "at":
        assert result == "> OK"


@pytest.mark.parametrize("block", [False, True])
def test_device_controls_update_the_row_for_the_requested_mac(block):
    client = ControlRouterClient("http://router.invalid", "admin", "example")
    client._request = Mock(side_effect=[_Response(200, fixture("devlist.html")), _Response(200, "")])
    client.device_internet("02:00:00:00:00:01", block=block, confirmed=True)
    assert client._request.call_args.args == ("POST", "admin/network/devices/devlist?detail=1")
    data = client._request.call_args.kwargs["data"]
    assert data["cbi.cbe.table.1.internet"] == "1"
    assert data["cbid.table.1.internet"] == ("0" if block else "1")
    assert [key for key in data if key.endswith(".internet")] == [
        "cbid.table.1.internet", "cbi.cbe.table.1.internet",
    ]


def test_sms_list_is_read_only_and_strips_form_metadata():
    page = FORM + (
        '<tr id="cbi-table-1"><div id="cbi-table-1-preview">hello</div>'
        '<a href="/cgi-bin/luci/admin/network/gcom/sms/readsms?iface=4g&amp;cfg=42">Read</a></tr>'
    )
    client = ControlRouterClient("http://router.invalid", "admin", "example")
    client._request = Mock(return_value=_Response(200, page))
    assert client.sms_list() == [{"preview": "hello", "cfg": "42"}]
    client._request.assert_called_once_with("GET", "admin/network/gcom/sms/smslist?smsbox=rec&iface=4g")


def test_no_form_token_means_no_mutation():
    client = ControlRouterClient("http://router.invalid", "admin", "example")
    client._request = Mock(return_value=_Response(200, "no form"))
    with pytest.raises(RouterError, match="missing its token"):
        client.reboot(confirmed=True)
    client._request.assert_called_once_with("GET", "admin/system/reboot/reboot")


def test_uncertain_post_is_not_replayed():
    client = ControlRouterClient("http://router.invalid", "admin", "example")
    client._request = Mock(side_effect=[_Response(200, FORM), _Response(403, LOGIN)])
    with pytest.raises(RouterError, match="verify the outcome"):
        client.reboot(confirmed=True)
    assert client._request.call_count == 2


@pytest.mark.parametrize("location, accepted", [
    ("/cgi-bin/luci/admin/system/reboot/reboot", True),
    ("/cgi-bin/luci/admin/", False),
    ("http://elsewhere.invalid/cgi-bin/luci/admin/system/reboot/reboot", False),
])
def test_post_only_accepts_redirects_back_to_the_same_router_form(location, accepted):
    client = ControlRouterClient("http://router.invalid", "admin", "example")
    client._request = Mock(side_effect=[_Response(200, FORM), _Response(303, "", location)])
    if accepted:
        client.reboot(confirmed=True)
    else:
        with pytest.raises(RouterError, match="verify the outcome"):
            client.reboot(confirmed=True)
    assert client._request.call_count == 2


def test_cli_dry_run_confirms_nothing(monkeypatch, capsys):
    monkeypatch.delenv("CUDY_BASE_URL", raising=False)
    monkeypatch.delenv("CUDY_PASSWORD", raising=False)
    assert main(["ctl", "reboot"]) == 1
    assert main(["ctl", "--dry-run", "sms", "send", "+15550100000", "example", "--yes"]) == 0
    assert '"dry_run": true' in capsys.readouterr().out

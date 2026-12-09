"""Command-line entry points for polling, exporting, and controlling a router."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
from contextlib import ExitStack
from dataclasses import asdict
from typing import Sequence

from .client import ControlPlan, ControlRouterClient, IFACE, ReadOnlyRouterClient
from .collector import Collector
from .models import DeviceProfile
from .sinks.base import Sink
from .sinks.mqtt import MqttSink
from .sinks.prometheus import PrometheusSink
from .sinks.stdout import StdoutSink

SINKS = ("stdout", "prometheus", "mqtt")
LOG = logging.getLogger(__name__)


def _format_option(parser: argparse.ArgumentParser, default: str) -> None:
    parser.add_argument("--format", choices=("table", "jsonl"), default=default)


def _control_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS,
                        help="show the planned operation without contacting the router")
    parser.add_argument("--yes", action="store_true", default=argparse.SUPPRESS,
                        help="confirm an operation that changes router state")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cudy-ctl", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="poll router status once")
    status.add_argument("--area", choices=("all", "cellular", "clients", "usage", "interfaces"), default="all")
    status.add_argument("--no-redact-pii", action="store_true", help="include modem and SIM identifiers")
    _format_option(status, "table")

    daemon = commands.add_parser("daemon", help="continuously export router telemetry")
    daemon.add_argument("--sink", action="append", choices=SINKS,
                        help="repeat to enable multiple sinks; defaults to CUDY_SINKS or stdout")
    daemon.add_argument("--listen", metavar="HOST:PORT",
                        help="enable the HTTP exporter; defaults to :8080 when selected as a sink")
    daemon.add_argument("--fast", type=float, help="fast poll interval in seconds (default 60)")
    daemon.add_argument("--slow", type=float, help="slow poll interval in seconds (default 300)")
    daemon.add_argument("--no-redact-pii", action="store_true", help="include modem and SIM identifiers")
    _format_option(daemon, "jsonl")

    ctl = commands.add_parser("ctl", help="run an explicit router control")
    _control_flags(ctl)
    actions = ctl.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("reboot", "reboot the router"), ("modem-reset", "reset the cellular modem"),
        ("at", "run an AT modem command"), ("sms", "list, send, or delete messages"),
        ("device-internet", "block or unblock a device by MAC address"),
    ):
        sub = actions.add_parser(action, help=help_text)
        _control_flags(sub)
        if action == "at":
            sub.add_argument("at_command")
        elif action == "sms":
            sms = sub.add_subparsers(dest="operation", required=True)
            for operation in ("list", "send", "delete"):
                item = sms.add_parser(operation)
                _control_flags(item)
                if operation in ("list", "delete"):
                    item.add_argument("--box", choices=("rec", "sentsms"), default="rec")
                if operation == "send":
                    item.add_argument("phone")
                    item.add_argument("text")
                if operation == "delete":
                    item.add_argument("message_id")
        elif action == "device-internet":
            device = sub.add_subparsers(dest="operation", required=True)
            for operation in ("block", "unblock"):
                item = device.add_parser(operation)
                _control_flags(item)
                item.add_argument("mac")
    return parser


def _profile(redact_pii: bool = True) -> DeviceProfile:
    defaults = DeviceProfile()
    wifi = os.getenv("CUDY_WIFI_IFACES", ",".join(defaults.wifi_ifaces))
    profile = DeviceProfile(
        cellular_iface=os.getenv("CUDY_CELLULAR_IFACE", defaults.cellular_iface),
        wan_iface=os.getenv("CUDY_WAN_IFACE", defaults.wan_iface),
        wifi_ifaces=tuple(value.strip() for value in wifi.split(",") if value.strip()),
        redact_pii=redact_pii,
    )
    if not all(IFACE.fullmatch(iface) for iface in (profile.cellular_iface, profile.wan_iface, *profile.wifi_ifaces)):
        raise ValueError("invalid interface name in CUDY interface settings")
    if len(set(profile.wifi_ifaces)) != len(profile.wifi_ifaces):
        raise ValueError("CUDY_WIFI_IFACES must contain distinct interface names")
    return profile


def _credentials(*, offline: bool = False) -> tuple[str, str, str]:
    if offline:
        return "http://router.invalid", "", ""
    base_url = os.getenv("CUDY_BASE_URL")
    password = os.getenv("CUDY_PASSWORD")
    if not base_url or not password:
        raise ValueError("CUDY_BASE_URL and CUDY_PASSWORD are required")
    return base_url, os.getenv("CUDY_USER", "admin"), password


def _env_flag(name: str) -> bool:
    value = os.getenv(name, "false").lower()
    if value not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        raise ValueError(f"{name} must be a boolean")
    return value in {"1", "true", "yes", "on"}


def _number_arg(name: str, default: int | float):
    value = os.getenv(name, str(default))
    try:
        return type(default)(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be numeric") from exc


def _mqtt() -> MqttSink:
    tls = _env_flag("CUDY_MQTT_TLS")
    return MqttSink(
        host=os.getenv("CUDY_MQTT_HOST", ""),
        port=_number_arg("CUDY_MQTT_PORT", 8883 if tls else 1883),
        username=os.getenv("CUDY_MQTT_USERNAME", ""),
        password=os.getenv("CUDY_MQTT_PASSWORD", ""),
        prefix=os.getenv("CUDY_MQTT_TOPIC_PREFIX", "cudy"),
        qos=_number_arg("CUDY_MQTT_QOS", 1),
        client_id=os.getenv("CUDY_MQTT_CLIENT_ID", "cudy-ctl"),
        max_payload_bytes=_number_arg("CUDY_MQTT_MAX_PAYLOAD_BYTES", 0),
        tls=tls, ca_file=os.getenv("CUDY_MQTT_CA_FILE"),
    )


def _status(args: argparse.Namespace) -> int:
    sink = StdoutSink(args.format)
    with ExitStack() as stack:
        stack.callback(sink.close)
        sink.connect()
        collector = Collector(
            ReadOnlyRouterClient(*_credentials()), (sink,), profile=_profile(not args.no_redact_pii),
        )
        return 0 if collector.poll_once(args.area) else 1


def _daemon(args: argparse.Namespace) -> int:
    selected = args.sink
    if selected is None:
        selected = [name.strip() for name in os.getenv("CUDY_SINKS", "stdout").split(",") if name.strip()]
    if not selected or any(name not in SINKS for name in selected):
        raise ValueError("CUDY_SINKS must select stdout, prometheus, or mqtt")
    sinks: dict[str, Sink] = {}
    if "stdout" in selected:
        sinks["stdout"] = StdoutSink(args.format)
    if "mqtt" in selected:
        sinks["mqtt"] = _mqtt()
    http = None
    if "prometheus" in selected or args.listen is not None:
        http = PrometheusSink(args.listen or os.getenv("CUDY_LISTEN", ":8080"))
        sinks["prometheus"] = http
    collector = Collector(
        ReadOnlyRouterClient(*_credentials()), tuple(sinks.values()),
        profile=_profile(not args.no_redact_pii),
        fast_seconds=args.fast if args.fast is not None else _number_arg("CUDY_POLL_FAST_SECONDS", 60.0),
        slow_seconds=args.slow if args.slow is not None else _number_arg("CUDY_POLL_SLOW_SECONDS", 300.0),
    )
    if http is not None:
        http.status = collector.status
    with ExitStack() as stack:
        for sink in sinks.values():
            stack.callback(sink.close)
            sink.connect()
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, lambda *_: collector.stop())
            stack.callback(signal.signal, sig, previous)
        try:
            LOG.info("polling router with sinks %s", ", ".join(sinks))
            collector.start_polling()
            collector.wait()
        finally:
            collector.stop()
            collector.join()
    return 0


def _control(args: argparse.Namespace) -> int:
    dry_run = getattr(args, "dry_run", False)
    confirmed = getattr(args, "yes", False)
    read_only = args.action == "sms" and args.operation == "list"
    if not (dry_run or confirmed or read_only):
        raise ValueError("active router controls require --yes or --dry-run")
    client = ControlRouterClient(*_credentials(offline=dry_run))
    iface = _profile().cellular_iface
    guard = {"dry_run": dry_run, "confirmed": confirmed}
    if args.action == "reboot":
        result = client.reboot(**guard)
    elif args.action == "modem-reset":
        result = client.modem_reset(**guard)
    elif args.action == "at":
        result = client.at(args.at_command, iface=iface, **guard)
    elif args.action == "device-internet":
        result = client.device_internet(args.mac, block=args.operation == "block", **guard)
    elif args.operation == "list":
        result = client.sms_list(box=args.box, iface=iface, dry_run=dry_run)
    elif args.operation == "send":
        result = client.sms_send(args.phone, args.text, iface=iface, **guard)
    else:
        result = client.sms_delete(args.message_id, box=args.box, iface=iface, **guard)
    if isinstance(result, ControlPlan):
        print(json.dumps({"dry_run": True, **asdict(result)}))
    elif read_only:
        print(json.dumps(result, ensure_ascii=False))
    elif args.action == "at":
        print(result)
    else:
        print("Router accepted the request.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, os.getenv("CUDY_LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        return {"status": _status, "daemon": _daemon, "ctl": _control}[args.command](args)
    except (ValueError, RuntimeError, OSError) as exc:
        LOG.error("%s", exc)
        return 1

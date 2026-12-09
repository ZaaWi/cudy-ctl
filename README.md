# cudy-ctl

Poll a Cudy router through LuCI, export telemetry to stdout, Prometheus, or an
MQTT broker, and run explicitly confirmed maintenance commands. The collector
and sinks also work as a Python library. LuCI page support varies by model and
firmware. See the [router API reference](docs/cudy-router-api.md).

## Install and configure

Requires Python 3.11 or newer.

```sh
python -m pip install .
python -m pip install '.[mqtt]'  # Add MQTT support if needed
```

Set `CUDY_BASE_URL` to the router's HTTP(S) origin, `CUDY_PASSWORD` to its
password, and optionally `CUDY_USER` (default `admin`). Keep credentials in your
environment or secret manager. The router URL is required so each
installation targets its own device explicitly.

```sh
cudy-ctl status --area cellular
cudy-ctl status --area clients --format jsonl
cudy-ctl daemon --sink stdout --format table
cudy-ctl daemon --sink prometheus --listen 127.0.0.1:8080
cudy-ctl daemon --sink stdout --sink mqtt --fast 60 --slow 300
```

The daemon defaults to stdout JSON Lines. Set `CUDY_SINKS` to a comma-separated
list or repeat `--sink`. `CUDY_POLL_FAST_SECONDS` and `CUDY_POLL_SLOW_SECONDS`
default to 60 and 300. The fast poll reads cellular signal and session counters,
usage, interfaces, and clients. The slow poll reads system uptime, mesh, LAN,
WAN, Wi-Fi, ARP, routes, and billing settings. A regression in the cellular
session counter detects reconnects that finish between polls. Client joins and
leaves require two consecutive observations after the initial baseline.

Default interfaces are `4g`, `wan`, and `wlan00,wlan10`. Override them with
`CUDY_CELLULAR_IFACE`, `CUDY_WAN_IFACE`, and `CUDY_WIFI_IFACES` (2.4 GHz first).
The cellular parser strips IMSI, IMEI, and ICCID unless you supply
`--no-redact-pii`. Client snapshots still contain device names, IP addresses,
and MAC addresses.

## Prometheus

The Prometheus sink uses the Python standard library and requires no broker.
The `prometheus` extra is available for explicit installs and `all` adds MQTT.
Use `--sink prometheus` or specify `--listen` to enable the HTTP server. The
default listener for this sink is `:8080` (all IPv4 interfaces). Health checks
are available at `/healthz` and readiness at `/readyz`. Readiness requires recent
successful fast and slow polls and healthy configured sinks. Scrape numeric
`cudy_*` gauges from `/metrics`.

For a non-root container with a localhost-only host port, set the router
environment variables and run `docker compose -f docker-compose.example.yml up --build`.

## MQTT

Set `CUDY_MQTT_HOST` when using the MQTT sink. Configure the following settings
as needed.

| Variable | Default |
| --- | --- |
| `CUDY_MQTT_PORT` | `1883`, or `8883` with TLS |
| `CUDY_MQTT_TOPIC_PREFIX` | `cudy` |
| `CUDY_MQTT_QOS` | `1` |
| `CUDY_MQTT_CLIENT_ID` | `cudy-ctl` |
| `CUDY_MQTT_MAX_PAYLOAD_BYTES` | `0` (unlimited) |
| `CUDY_MQTT_USERNAME` and `CUDY_MQTT_PASSWORD` | Optional |
| `CUDY_MQTT_TLS` | `false` |
| `CUDY_MQTT_CA_FILE` | System trust store when TLS is enabled |

Use a distinct MQTT client ID for each daemon sharing a broker. With the
default prefix, the MQTT JSON contract is:

| Topic | Payload | Retained |
| --- | --- | --- |
| `cudy/telemetry/<metric>` | Unix `ts`, numeric `value`, string `unit` | No |
| `cudy/state/<area>` | Unix `ts` and flattened area fields | Yes |
| `cudy/events/<kind>` | `id`, Unix `ts`, `kind`, and event fields | No |

Set the payload cap to `4096` for consumers that enforce 4 KiB. The MQTT sink
trims trailing list items as needed and adds `truncated` plus `total_<list>`
fields. Other sinks receive the original records. MQTT delivery waits for
Paho's publish completion. Events generated during an outage have no durable
queue.

## Router controls

```sh
cudy-ctl ctl reboot --dry-run
cudy-ctl ctl modem-reset --dry-run
cudy-ctl ctl at 'AT+CSQ' --dry-run
cudy-ctl ctl sms list --box rec
cudy-ctl ctl sms send +15550100000 'Hello' --dry-run
cudy-ctl ctl sms delete 42 --dry-run
cudy-ctl ctl device-internet block 02:00:00:00:00:01 --dry-run
cudy-ctl ctl device-internet unblock 02:00:00:00:00:01 --dry-run
```

Dry runs show the operation without opening a router session. Use `--yes`
to execute a write. SMS listing uses an authenticated GET. An active control
opens the relevant form, extracts its fresh LuCI token, and submits a single
CBI POST. If the outcome is uncertain, verify it on the router before
repeating the command. Modem reset behavior varies by firmware.

## Library and tests

Instantiate `cudy_ctl.client.ReadOnlyRouterClient` with the router origin and
credentials, then pass it and a sequence of sinks to
`cudy_ctl.collector.Collector`. Use `poll_once(area)` for a one-shot read or
`start_polling()`, `stop()`, and `join()` to manage the background workers.
Library callers own sink connection and cleanup.

```sh
python -m pip install '.[test]'
python -m pytest -v
```

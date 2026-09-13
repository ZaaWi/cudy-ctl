# Cudy Collector

Read-only telemetry collector for the Cudy LT18 router. It reads allowlisted LuCI
status pages, authenticates when necessary, and publishes to the existing
`mosquitto.iot.svc.cluster.local` broker. It never submits router configuration.

The collector is independent of the `pi-mix` repository. Its existing ingestor
consumes `cudy/telemetry/+`, maintains Redis history, and stores closed-hour
aggregates in PostgreSQL. The existing history API serves these series. Retained
snapshots and transition events are MQTT-only; they are not stored by the ingestor.
Router dashboard panels and live SSE are outside this collector's scope.

## Topics and cadence

- `cudy/telemetry/<metric>`: QoS 1, not retained, JSON `{ts, value, unit}`.
  Fast polls publish cellular signal/band/bandwidth/connectivity, usage totals,
  and per-interface byte/packet counters. Slow polls publish `clients_count`.
- `cudy/state/<area>`: QoS 1, retained snapshots for cellular, usage, interfaces,
  clients, mesh, mesh_nodes, LAN, WAN, wireless, system, ARP, routes and usage_config.
- `cudy/events/<kind>`: QoS 1, not retained: connectivity, public_ip, client_join,
  client_leave and wan_failover. Existing clients generate join events on startup.

Fast polling defaults to 60 seconds; slow polling defaults to 300 seconds. Each
loop waits its interval after completing its batch. All router requests share a
serialized cookie session. GET redirects are rejected rather than followed outside
the allowlist; authentication is the only POST. SIM-specific usage settings are
selected by field ID, including separate total and monthly limits.

Counters are cumulative, not rates. RSSI is the router's raw displayed value,
with no assumed conversion to dBm. Other signal units follow the source fields.
Snapshots are bounded to the broker's 4096-byte limit. Large lists are shortened
and marked `truncated: true` with `total_<list>` and original counts preserved.
An oversized non-list payload fails the poll visibly.

## Configuration

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `CUDY_BASE_URL` | `http://192.168.10.1` | Router base URL |
| `CUDY_USER` | `admin` | Router login user |
| `CUDY_PASSWORD` | required | Router login password |
| `MQTT_HOST` / `MQTT_PORT` | `mosquitto` / `1883` | Broker; manifest uses cluster DNS |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | required | Broker Cudy write-only user |
| `MQTT_TOPIC_PREFIX` | `cudy` | Must match the existing broker and ingestor contract |
| `MQTT_QOS` | `1` | Required for acknowledged delivery |
| `POLL_FAST_SECONDS` / `POLL_SLOW_SECONDS` | `60` / `300` | Positive poll intervals |
| `MAX_PAYLOAD_BYTES` | `4096` | Payload limit, at most 4096 |
| `HEALTH_PORT` | `8080` | Internal HTTP health listener |
| `DRY_RUN` | `0` | Explicit console output instead of MQTT |
| `LOG_LEVEL` | `info` | Python logging level |

Production startup rejects missing credentials and invalid configuration. Missing
Paho is an error, never an implicit dry run. Avoid sharing dry-run output: snapshots
include client addresses and modem identifiers.

## Health and delivery limits

- `/readyz`: HTTP 200 only while MQTT is connected and both fast and slow batches
  have completed successfully within three respective polling intervals. Success
  includes parsing and broker acknowledgements. Until both first batches finish,
  readiness is 503.
- `/healthz`: HTTP 503 if a worker exits or makes no progress for its poll interval
  plus 300 seconds. Router or broker outages alone make readiness fail; active
  retrying workers remain live. Both endpoints return timestamps and stale flags.

Paho owns reconnection, with 1–30 second retry delays. Each publish waits up to five
seconds for acknowledgement. Failed/disconnected publishes fail their poll; the
next cycle retries current measurements. The in-flight queue is bounded to 256
messages in RAM. Messages already queued may be redelivered; the ingestor deduplicates
scalar samples by `(metric, ts)`. There is no disk spool or lossless outage promise:
restarts and outages can lose samples and events. SIGTERM stops polling and allows
up to 35 seconds for workers to finish before closing MQTT and HTTP.

## Local development

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest
```

Tests cover captured HTML/JSON, Paho callbacks, acknowledgement failures, payload
limits, reauthentication, failover events, invalid configuration and real HTTP
health responses. They never contact the router or production databases.

A read-only live router check prints topic names and sizes, without MQTT publishing
or printing private payloads:

```sh
.venv/bin/python ops/verify-router.py --credentials .local/credentials.json
```

## Credentials

Keep local credentials in ignored `.local/credentials.json` (directory mode 0700,
file mode 0600), with string keys `CUDY_PASSWORD`, `MQTT_USERNAME`, `MQTT_PASSWORD`.
Reuse the broker's existing Cudy credentials. Do not rotate its password without
updating the broker's separately managed authentication secret.

Only `manifests/secret-sealed.yaml` belongs in Git. It is strictly bound to namespace
`cudy` and secret name `cudy-collector`. To regenerate it using the cluster's public
SealedSecrets certificate:

```sh
python3 ops/seal-secret.py --credentials .local/credentials.json \
  --cert /path/to/public-cert.pem --kubeseal /path/to/kubeseal
```

The SealedSecrets recovery key must be backed up with the cluster's existing key
backup process. Plaintext credentials and build outputs are excluded from Git and
never enter the container build context.

## Deployment without a Git remote or registry

The current installation is managed from this local Git repository. The collector
runs on the Pi (`the-bear`) so collection stays with the live MQTT services. No
collector resources are added to `pi-mix` or its Argo applications.

After running tests and creating the encrypted secret:

```sh
python3 ops/deploy.py --host the-bear
```

This command builds on the Pi's Docker engine using only an explicit source-file
allowlist, checks non-root execution with a read-only filesystem, imports the image
into k3s/containerd, updates the manifest to a content-derived image tag, applies the
four manifests and waits for readiness. SSH access, Docker access and noninteractive
sudo for k3s/kubectl on the Pi are required. Nothing is pushed to a public registry.
The image is ARM64 and the node selector pins it to `the-bear`. A replacement node
or image garbage collection may require rerunning the deployment command; applying
manifests alone cannot download this locally built image.

The deployment uses `Recreate` with one replica to prevent MQTT client-ID collisions.
It runs as UID/GID 10001, drops capabilities, disables service-account token mounting,
and uses a read-only root filesystem. For remote GitOps later, publish an image and
create a separate collector Argo application from this directory.

## Verify a release

```sh
ssh the-bear 'sudo kubectl get pods -n cudy -o wide'
ssh the-bear 'sudo kubectl logs -n cudy deployment/cudy-collector --tail=50'
ssh the-bear 'sudo kubectl get sealedsecret -n cudy'
python3 ops/verify-cluster.py --duration 330
```

Inspect `/readyz` on the collector pod's port 8080 from the cluster network. Confirm
both poll timestamps advance, zero unexpected restarts, all 29 Cudy series in Redis,
and fresh results from the existing API:
`/api/history?query={__name__="sensor_cudy_rsrp"}&start=<unix>&end=<unix>`.
The verification script watches both loops and reads all 29 series through the API.
PostgreSQL receives aggregates once an hour has been closed for fifteen minutes,
on the next ten-minute ingestor maintenance cycle. An empty current-hour PostgreSQL
result is expected before then. Validate actual stored samples, not just pod readiness.

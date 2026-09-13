# Deployment verification — 2026-09-13

Collector deployed successfully on `the-bear` in namespace `cudy`.

- Image: `docker.io/mhmdzawi/cudy-collector:local-04a8942e0fa06aa5`
- Image index digest: `sha256:dc28170d8208d4fff189d2aae4bb81df44d7f721d903b72126f7a8da5e0cabdd`
- Pod at verification: `cudy-collector-5dfcd8cd-p78mq`, 1/1 Ready, zero restarts.
- Strictly scoped SealedSecret successfully unsealed in the cluster.
- Image smoke test confirmed UID 10001 with a read-only root filesystem and no capabilities.
- All 35 automated tests passed. Router fixture captures intentionally preserve source whitespace.
- Read-only live router verification successfully read all 13 endpoints and emitted all
  29 expected telemetry topic names through a summary-only emitter.
- A 330-second release observation confirmed continuous readiness and advancing fast
  and slow poll timestamps. No broker or ingestor errors were observed.
- All 29 scalar series were present in Redis and returned fresh samples through the
  existing history API. Each fast series had eight samples, newest 53–54 seconds old;
  `clients_count` had two samples, newest 183 seconds old at verification.
- All 13 retained MQTT snapshots were read using the existing authorized subscriber
  credentials, without printing credentials or private payloads. Largest snapshot: 745 bytes.
- Isolated image shutdown test used mocked router batches and disabled external network
  access. SIGTERM exited with code 0 in 0.77 seconds; the test container was removed.
- Observed collector resource usage: 24m CPU, 29 MiB memory.
- Existing `iot` and `database` workloads remained ready. The `pi-mix` Git working tree
  remained clean; no files or resources were added there.
- Git remains local; no remote repository or public image was created. Plaintext
  credential files are ignored and only the encrypted secret is tracked.

## Limits of this verification

Actual Cudy PostgreSQL aggregate rows were not yet observed: the existing ingestor
waits until an hour has been closed for fifteen minutes and then writes during its
next ten-minute maintenance cycle. For the first samples at 21:14 UTC, the first
eligible rollup is at or after 22:15 UTC. Redis and API delivery are verified now.

No router configuration was changed, and no production broker/database outage was
induced. WAN failover was validated with captured route changes rather than forcing
a real WAN outage. The collector has bounded memory delivery and no durable spool.

The image is imported locally into the Pi's containerd store. If that image or node
is lost, rebuild/import using `python3 ops/deploy.py --host the-bear` from this repository.

To repeat live checks:

```sh
python3 ops/verify-cluster.py --duration 330
```

#!/usr/bin/env python3
"""Observe both poll loops and confirm fresh telemetry through the existing API."""
import argparse
import json
import shlex
import subprocess
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="the-bear")
    parser.add_argument("--duration", type=int, default=330,
                        help="observation seconds; default covers another slow poll")
    args = parser.parse_args()

    def remote(command):
        return subprocess.check_output(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                        args.host, command], text=True, timeout=30)

    def health():
        code = "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/readyz', timeout=5).read().decode())"
        return json.loads(remote("sudo -n kubectl exec -n cudy deployment/cudy-collector -- python -B -c " + shlex.quote(code)))

    first = health()
    print(json.dumps({"initial_health": first}), flush=True)
    end = time.monotonic() + max(0, args.duration)
    last = first
    while time.monotonic() < end:
        time.sleep(min(30, max(0, end - time.monotonic())))
        last = health()
        if not last["ready"]:
            raise SystemExit("collector readiness failed")
        print(json.dumps({"health": last}), flush=True)
    if args.duration >= 330 and any(last[k] <= first[k] for k in ("last_fast_ok", "last_slow_ok")):
        raise SystemExit("both polling loops must advance during observation")
    pods = json.loads(remote("sudo -n kubectl get pods -n cudy -l app.kubernetes.io/name=cudy-collector -o json"))
    statuses = [s for p in pods["items"] for s in p["status"].get("containerStatuses", [])]
    if len(statuses) != 1 or not all(s["ready"] and s["restartCount"] == 0 for s in statuses):
        raise SystemExit("expected one ready collector with no restarts")
    # Read the actual ingestor keys, then validate every corresponding API series.
    keys = remote("sudo -n kubectl exec -n database deployment/redis -- redis-cli --user admin --scan --pattern 'pi-mix:raw:sensor_cudy_*'").splitlines()
    metrics = sorted({k.removeprefix("pi-mix:raw:") for k in keys})
    if len(metrics) != 29:
        raise SystemExit(f"expected 29 Cudy raw series, found {len(metrics)}")
    code = '''import json,time,urllib.parse,urllib.request
metrics = METRICS
now = int(time.time())
summary = []
for metric in metrics:
    query = urllib.parse.urlencode({'query': '{__name__="' + metric + '"}', 'start': now-21600, 'end': now})
    with urllib.request.urlopen('http://api-server.iot.svc.cluster.local:8080/api/history?' + query, timeout=5) as response:
        data = json.load(response)
    values = data['data']['result'][0]['values']
    assert values, metric + ': empty history'
    age = now - values[-1][0]
    assert age < (960 if metric == 'sensor_cudy_clients_count' else 240), metric + ': stale history'
    summary.append({'metric':metric, 'samples':len(values), 'latest_age_seconds':age})
print(json.dumps({'verified_series':len(summary), 'history':summary}))
'''.replace("METRICS", repr(metrics))
    print(remote("sudo -n kubectl exec -n cudy deployment/cudy-collector -- python -B -c " + shlex.quote(code)), end="")
    print("PASS: collector health, both poll loops, 29 stored series and fresh API history", flush=True)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Seal credentials from a private JSON file; never print their plaintext."""
import argparse
import json
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--kubeseal", default="kubeseal")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1] / "manifests/secret-sealed.yaml")
    args = parser.parse_args()
    data = json.loads(args.credentials.read_text())
    keys = ("CUDY_PASSWORD", "MQTT_USERNAME", "MQTT_PASSWORD")
    if not all(isinstance(data.get(k), str) and data[k] for k in keys):
        parser.error("credentials require nonempty CUDY_PASSWORD, MQTT_USERNAME, MQTT_PASSWORD")
    secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {
        "name": "cudy-collector", "namespace": "cudy"}, "type": "Opaque",
        "stringData": {k: data[k] for k in keys}}
    result = subprocess.run([args.kubeseal, "--cert", args.cert, "--namespace", "cudy", "--scope", "strict", "--format", "yaml"],
                            input=json.dumps(secret), text=True, capture_output=True)
    if result.returncode:
        raise SystemExit("kubeseal failed; verify the certificate and binary")
    args.output.write_text(result.stdout)
    print(f"Wrote encrypted credentials: {args.output}")


if __name__ == "__main__":
    main()

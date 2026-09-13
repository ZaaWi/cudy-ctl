#!/usr/bin/env python3
"""Run each read-only router poll once without publishing or printing private data."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cudy_collector import Config
from cudy_collector.collector import Collector, FAST_ENDPOINTS, SLOW_ENDPOINTS
from cudy_collector.mqtt import BaseEmitter, encode_payload


class SummaryEmitter(BaseEmitter):
    def __init__(self):
        self.messages = []

    def publish(self, topic, payload, *, retain=False):
        self.messages.append((topic, len(encode_payload(payload))))

    def connected(self):
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--base-url", default="http://192.168.10.1")
    args = parser.parse_args()
    credentials = json.loads(args.credentials.read_text())
    config = Config(base_url=args.base_url, password=credentials["CUDY_PASSWORD"], dry_run=True)
    config.validate()
    emitter = SummaryEmitter()
    collector = Collector(config, emitter)
    results = {"fast": collector._run_batch(FAST_ENDPOINTS, "fast"),
               "slow": collector._run_batch(SLOW_ENDPOINTS, "slow")}
    print(json.dumps({"polls": results, "messages": len(emitter.messages),
                      "largest_payload_bytes": max((n for _, n in emitter.messages), default=0),
                      "telemetry_topics": [t for t, _ in emitter.messages if t.startswith("telemetry/")]}))
    raise SystemExit(0 if all(results.values()) else 1)


if __name__ == "__main__":
    main()

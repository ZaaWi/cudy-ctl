#!/usr/bin/env python3
"""Build on the Pi, import into k3s and deploy from this local repository.

Only application source enters the build context. No registry or Git remote is
required. The image tag is derived from the complete build context contents.
"""
import argparse
import hashlib
import io
from pathlib import Path
import re
import shlex
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]


def ssh(host, command, data=None):
    subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command],
                   input=data, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="the-bear")
    args = parser.parse_args()
    files = [ROOT / n for n in ("Dockerfile", "pyproject.toml", "README.md")]
    files += sorted((ROOT / "cudy_collector").glob("*.py"))
    digest = hashlib.sha256()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for path in files:
            name = path.relative_to(ROOT).as_posix()
            data = path.read_bytes()
            digest.update(name.encode() + b"\0" + data + b"\0")
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    image = "docker.io/mhmdzawi/cudy-collector:local-" + digest.hexdigest()[:16]
    print(f"Building {image} on {args.host}", flush=True)
    ssh(args.host, f"docker build --tag {shlex.quote(image)} -", archive.getvalue())
    smoke = "import os; import cudy_collector.collector; assert os.getuid() == 10001; print('non-root image smoke test passed')"
    ssh(args.host, f"docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges --network none --entrypoint python {shlex.quote(image)} -B -c {shlex.quote(smoke)}")
    ssh(args.host, "bash -o pipefail -c " + shlex.quote(
        f"docker save {shlex.quote(image)} | sudo -n k3s ctr --namespace k8s.io images import -"))
    deployment = ROOT / "manifests/deployment.yaml"
    deployment.write_text(re.sub(r"image: \S+", "image: " + image, deployment.read_text()))
    manifests = [ROOT / "manifests" / n for n in
                 ("namespace.yaml", "configmap.yaml", "secret-sealed.yaml", "deployment.yaml")]
    payload = "\n---\n".join(p.read_text().rstrip() for p in manifests) + "\n"
    ssh(args.host, "sudo -n kubectl apply -f -", payload.encode())
    ssh(args.host, "sudo -n kubectl wait -n cudy sealedsecret/cudy-collector --for=condition=Synced --timeout=60s")
    ssh(args.host, "sudo -n kubectl rollout status -n cudy deployment/cudy-collector --timeout=240s")
    print(f"Deployed {image}. Verify fresh Cudy history before declaring the release healthy.", flush=True)


if __name__ == "__main__":
    main()

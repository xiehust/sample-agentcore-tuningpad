#!/usr/bin/env python3
"""Vendor a pinned copy of the official HyperPod EKS quick-setup templates.

    python3 scripts/sync_hyperpod_setup.py --commit <sha> --lifecycle-commit <sha>

Downloads `eks/cloudformation/main-stack-eks-based-template.yaml` from
aws/sagemaker-hyperpod-cluster-setup at `--commit`, plus every nested template it
references (transitively), into `cluster_assets/hyperpod_setup/`, and writes
`PIN.json` with the commits and a SHA-256 per file. `--lifecycle-commit` pins the
aws-samples/awsome-distributed-training revision the lifecycle-script stack copies
`on_create.sh` from (upstream defaults to `main`).

Files are stored byte-for-byte; the backend rewrites the nested-template URLs when
it publishes them (`app/services/hyperpod_setup.py`). Review the upstream diff before
bumping: a new add-on can change what runs on the system node.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import urllib.request
from pathlib import Path

REPO = "aws/sagemaker-hyperpod-cluster-setup"
PATH = "eks/cloudformation"
MAIN = "main-stack-eks-based-template.yaml"
LIFECYCLE_REPO = "aws-samples/awsome-distributed-training"
OUT = Path(__file__).resolve().parent.parent / "cluster_assets" / "hyperpod_setup"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
NESTED_RE = re.compile(r"/templates/([a-z0-9-]+\.yaml)")


def fetch(repo: str, commit: str, path: str) -> bytes:
    url = f"https://raw.githubusercontent.com/{repo}/{commit}/{path}"
    with urllib.request.urlopen(url, timeout=60) as r:  # noqa: S310 - fixed https host
        return r.read()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--commit", required=True, help=f"full commit SHA of {REPO}")
    ap.add_argument("--lifecycle-commit", required=True, help=f"full SHA of {LIFECYCLE_REPO}")
    a = ap.parse_args()
    for sha in (a.commit, a.lifecycle_commit):
        if not SHA_RE.match(sha):
            ap.error(f"not a full 40-char commit SHA: {sha}")

    files: dict[str, bytes] = {}
    todo = [MAIN]
    while todo:
        name = todo.pop()
        if name in files:
            continue
        files[name] = fetch(REPO, a.commit, f"{PATH}/{name}")
        todo.extend(set(NESTED_RE.findall(files[name].decode())))

    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    for name, data in files.items():
        (OUT / name).write_bytes(data)
    pin = {
        "repo": REPO,
        "commit": a.commit,
        "path": PATH,
        "main": MAIN,
        "lifecycle_repo": LIFECYCLE_REPO,
        "lifecycle_commit": a.lifecycle_commit,
        "files": {n: hashlib.sha256(files[n]).hexdigest() for n in sorted(files)},
    }
    (OUT / "PIN.json").write_text(json.dumps(pin, indent=2) + "\n")
    print(f"vendored {len(files)} templates from {REPO}@{a.commit[:12]} into {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

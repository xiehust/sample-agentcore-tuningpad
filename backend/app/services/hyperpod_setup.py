"""Pinned copy of the official HyperPod EKS quick-setup stack.

The official main stack lives at an unversioned S3 URL and pulls nested templates
from the same bucket, so AWS can change what a new cluster gets at any time (the
2026-11-05 update added the EBS CSI driver: 3 more pods on the system node). We
vendor one upstream commit in `cluster_assets/hyperpod_setup/` (see
`scripts/sync_hyperpod_setup.py`), verify it against `PIN.json`, and publish it to
the region's project bucket under an immutable prefix. Publishing rewrites:

* every nested-template URL to that prefix, so nested stacks use the pinned copy;
* the lifecycle-script GitHub refs from `main` to the pinned commit.

Lambda code zips (`resources/artifacts/*.zip`) are still read from the official
regional bucket; AWS does not publish older versions of them.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from typing import Any

from ..core import aws
from ..core.config import REPO_ROOT
from ..core.errors import AppError

ASSETS = REPO_ROOT / "cluster_assets" / "hyperpod_setup"
# Bump when `render` changes, so a changed rewrite never reuses an old prefix.
RENDER_VERSION = "3"
OFFICIAL_HOST = "aws-sagemaker-hyperpod-cluster-setup-${AWS::Region}-${Stage}.s3.${AWS::Region}"
OFFICIAL_TEMPLATES = f"https://{OFFICIAL_HOST}.amazonaws.com/templates/"


def _patches(lifecycle_commit: str) -> dict[str, list[tuple[str, str]]]:
    """Exact text edits per file; each `old` must occur exactly once upstream."""
    tree, raw = "awsome-distributed-training/tree/", "awsome-distributed-training/"
    return {
        "lifecycle-script-template.yaml": [
            (f"{tree}main/", f"{tree}{lifecycle_commit}/"),
        ],
        "main-stack-eks-based-template.yaml": [
            (f"{raw}refs/heads/main/", f"{raw}{lifecycle_commit}/"),
        ],
    }


def _invalid(msg: str) -> AppError:
    return AppError("cluster.setup_pin_invalid", f"pinned HyperPod setup templates: {msg}")


@lru_cache(maxsize=1)
def pin() -> dict[str, Any]:
    """PIN.json plus the verified file contents (cached; files are read-only assets)."""
    try:
        meta = json.loads((ASSETS / "PIN.json").read_text())
    except (OSError, ValueError) as e:
        raise _invalid(f"cannot read PIN.json ({e})") from e
    files: dict[str, bytes] = {}
    for name, digest in meta["files"].items():
        try:
            data = (ASSETS / name).read_bytes()
        except OSError as e:
            raise _invalid(f"missing {name}") from e
        if hashlib.sha256(data).hexdigest() != digest:
            raise _invalid(f"{name} does not match PIN.json")
        files[name] = data
    if meta["main"] not in files:
        raise _invalid(f"main template {meta['main']} is not vendored")
    tag = hashlib.sha256((json.dumps(meta, sort_keys=True) + RENDER_VERSION).encode())
    prefix = f"hyperpod-setup/{meta['commit'][:12]}-{tag.hexdigest()[:8]}"
    return {**meta, "content": files, "prefix": prefix}


def summary() -> dict[str, str]:
    p = pin()
    return {
        "repo": p["repo"],
        "commit": p["commit"],
        "lifecycle_repo": p["lifecycle_repo"],
        "lifecycle_commit": p["lifecycle_commit"],
    }


def _base(bucket: str, region: str) -> str:
    return f"https://{bucket}.s3.{region}.amazonaws.com/{pin()['prefix']}/templates/"


def main_url(region: str, bucket: str) -> str:
    return _base(bucket, region) + pin()["main"]


def render(bucket: str) -> dict[str, bytes]:
    """The vendored templates as published: nested URLs and lifecycle refs pinned."""
    p = pin()
    ours = f"https://{bucket}.s3.${{AWS::Region}}.amazonaws.com/{p['prefix']}/templates/"
    patches = _patches(p["lifecycle_commit"])
    if missing := set(patches) - set(p["content"]):
        raise _invalid(f"patched templates not vendored: {sorted(missing)}")
    out: dict[str, bytes] = {}
    for name, data in p["content"].items():
        text = data.decode()
        text = text.replace(OFFICIAL_TEMPLATES, ours)
        if f"{OFFICIAL_HOST}.amazonaws.com/templates/" in text:
            raise _invalid(f"{name} still references the official template bucket")
        for old, new in patches.get(name, []):
            if text.count(old) != 1:
                raise _invalid(f"{name}: expected exactly one {old.splitlines()[0].strip()!r}")
            text = text.replace(old, new)
        out[name] = text.encode()
    return out


def publish(region: str, bucket: str) -> str:
    """Upload the rendered templates to `bucket` (idempotent) and return the main URL."""
    s3 = aws.client("s3", region)
    prefix = pin()["prefix"]
    for name, body in sorted(render(bucket).items()):
        s3.put_object(
            Bucket=bucket,
            Key=f"{prefix}/templates/{name}",
            Body=body,
            ContentType="application/x-yaml",
        )
    return main_url(region, bucket)

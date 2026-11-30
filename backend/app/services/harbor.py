"""Harbor-format Tasks and the built-in SmolDataEnvs dataset.

A Harbor Task is a directory with `instruction.md`, `task.toml` (environment image, env,
Verifier settings) and `tests/` (the Verifier). TuningPad accepts only Task sets that share
one environment image (docs/adr/0001): the environment is rebuilt into the Agent image, so
only the instruction, the Verifier and the input files travel through S3.

SmolDataEnvs keeps its input files in a Hugging Face Bucket, one prefix per Kaggle dataset
and shared by many Tasks. Each prefix is stored once per TuningPad dataset:

    s3://<bucket>/datasets/<id>/smoldataenvs/tasks/<task>/{instruction.md,task.toml,tests/}
    s3://<bucket>/datasets/<id>/smoldataenvs/inputs/<prefix>/...

An uploaded Task set (a .zip or .tar.gz of Harbor Task directories) brings its own
environment: a top-level `environment/` directory, the `environment/` every Task carries
(identical across Tasks), or else just the shared `docker_image`. It is stored once and an
Agent built for the dataset builds it for arm64 (docs/adr/0001). A Task's optional `input/`
directory becomes its input files (/home/user/input in the Agent):

    s3://<bucket>/datasets/<id>/harbor/environment/{Dockerfile,...}
    s3://<bucket>/datasets/<id>/harbor/tasks/<split>/<task>/{instruction.md,task.toml,tests/}
    s3://<bucket>/datasets/<id>/harbor/inputs/<split>/<task>/...
"""

from __future__ import annotations

import hashlib
import random
import shutil
import tarfile
import tempfile
import tomllib
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from ..core import aws
from ..core.errors import AppError

SMOLDATAENVS = "smoldataenvs"  # the template's `dataset.builtin` kind
SMOL_TRAIN = "FineEnvs/SmolDataEnvs-harbor-train"
SMOL_TEST = "FineEnvs/SmolDataEnvs-harbor-test"
# Pinned dataset revisions: the same import always selects the same Tasks.
SMOL_REVISIONS = {
    SMOL_TRAIN: "588744be728257abfb8d4984ec8fab2acbd1f7e1",
    SMOL_TEST: "607665fff01d8fd80936470e57b73d8528753532",
}
SMOL_SPLIT = {SMOL_TRAIN: "train", SMOL_TEST: "test"}
SMOL_BUCKET = "AdithyaSK/jupyter-agent-kaggle-all"
DEFAULT_TRAIN_TASKS = 1000
DEFAULT_MAX_INPUT_GB = 1.0
# In-training validation runs every Task under val_n samples: a stratified subset of the
# held-out test set keeps it cheap (GSM8K does the same with 200 questions).
VAL_TASKS = 100
# Files the Agent needs; the environment/ directory is baked into the Agent image.
TASK_FILES = ("instruction.md", "task.toml", "tests/*")


class HfHub:
    """The Hugging Face boundary (tests replace it)."""

    def manifest(self, repo: str, revision: str) -> pd.DataFrame:
        from huggingface_hub import hf_hub_download

        path = hf_hub_download(repo, "manifest.parquet", repo_type="dataset", revision=revision)
        return pd.read_parquet(path)

    def prefix_sizes(self, prefixes: Iterable[str]) -> dict[str, int]:
        from huggingface_hub import list_bucket_tree

        out = {}
        for p in prefixes:
            items = list_bucket_tree(SMOL_BUCKET, prefix=f"{p}/", recursive=True)
            out[p] = sum(it.size for it in items if getattr(it, "type", None) == "file")
        return out

    def task_dirs(self, repo: str, revision: str, names: Iterable[str], dest: Path) -> Path:
        from huggingface_hub import snapshot_download

        patterns = [f"tasks/{n}/{f}" for n in names for f in TASK_FILES]
        snapshot_download(
            repo, repo_type="dataset", revision=revision, local_dir=dest, allow_patterns=patterns
        )
        return dest

    def download_prefix(self, prefix: str, dest: Path) -> None:
        from huggingface_hub import download_bucket_files, list_bucket_tree

        items = list_bucket_tree(SMOL_BUCKET, prefix=f"{prefix}/", recursive=True)
        files = [
            (it.path, str(dest / Path(it.path).relative_to(prefix)))
            for it in items
            if getattr(it, "type", None) == "file"
        ]
        dest.mkdir(parents=True, exist_ok=True)
        download_bucket_files(SMOL_BUCKET, files=files, raise_on_missing_files=True)


def _hub() -> HfHub:
    return HfHub()


# ---------------- Harbor Tasks ----------------


def read_task(task_dir: Path) -> dict[str, Any]:
    """The parts of a Harbor Task TuningPad uses."""
    try:
        cfg = tomllib.loads((task_dir / "task.toml").read_text())
        instruction = (task_dir / "instruction.md").read_text()
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise AppError(
            "dataset.harbor_invalid_task", f"{task_dir.name}: not a Harbor task ({e})"
        ) from e
    env = cfg.get("environment") or {}
    return {
        "name": task_dir.name,
        "instruction": instruction,
        "docker_image": env.get("docker_image"),
        "env": env.get("env") or {},
    }


def require_shared_image(tasks: Iterable[dict[str, Any]]) -> str:
    """All Tasks must name one environment image (docs/adr/0001)."""
    images = {t["docker_image"] for t in tasks}
    if len(images) != 1 or None in images:
        shown = ", ".join(sorted(str(i) for i in images)[:3])
        raise AppError(
            "dataset.harbor_mixed_images",
            f"Tasks must share one environment image; found {len(images)}: {shown}",
        )
    return images.pop()


# ---------------- SmolDataEnvs options and selection ----------------


@dataclass(frozen=True)
class SmolImportOptions:
    """What a SmolDataEnvs import selects: a stratified train subset (or all of it), Tasks
    with inputs no larger than the cap, and the held-out test set."""

    train_tasks: int = DEFAULT_TRAIN_TASKS
    all_tasks: bool = False
    max_input_bytes: int = int(DEFAULT_MAX_INPUT_GB * 1024**3)
    seed: int = 0

    @classmethod
    def from_request(
        cls, train_tasks: int | None, all_tasks: bool, max_input_gb: float | None
    ) -> SmolImportOptions:
        return cls(
            train_tasks=train_tasks or DEFAULT_TRAIN_TASKS,
            all_tasks=all_tasks,
            max_input_bytes=int((max_input_gb or DEFAULT_MAX_INPUT_GB) * 1024**3),
        )

    def to_job(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_job(cls, data: dict[str, Any]) -> SmolImportOptions:
        return cls(**data)


def _bucket_prefix(kaggle: str) -> str:
    """The HF Bucket prefix holding a Kaggle dataset's files (`owner/name` → `owner__name`)."""
    return kaggle.replace("/", "__")


def _stratified(rows: list[dict[str, Any]], n: int, seed: int) -> list[dict[str, Any]]:
    """n rows, allocated to difficulty tiers in proportion (largest remainder)."""
    if n >= len(rows):
        return rows
    by_tier: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_tier[r["difficulty_tier"]].append(r)
    quotas = {t: n * len(v) / len(rows) for t, v in by_tier.items()}
    take = {t: int(q) for t, q in quotas.items()}
    for t in sorted(quotas, key=lambda t: (take[t] - quotas[t], t))[: n - sum(take.values())]:
        take[t] += 1
    rng = random.Random(seed)
    picked: set[str] = set()
    for t in sorted(by_tier):
        names = sorted(r["task_dir"] for r in by_tier[t])
        rng.shuffle(names)
        picked.update(names[: take[t]])
    return [r for r in rows if r["task_dir"] in picked]


def _select_tasks(opts: SmolImportOptions) -> dict[str, Any]:
    """Manifest rows chosen per repo, how many were skipped for size, and input bytes."""
    hub = _hub()
    chosen = {}
    for repo in SMOL_SPLIT:
        rows = hub.manifest(repo, SMOL_REVISIONS[repo]).to_dict("records")
        if repo == SMOL_TRAIN and not opts.all_tasks:
            rows = _stratified(rows, opts.train_tasks, opts.seed)
        chosen[repo] = rows
    sizes = hub.prefix_sizes(
        sorted({_bucket_prefix(r["kaggle"]) for rows in chosen.values() for r in rows})
    )
    skipped = 0
    for repo, rows in chosen.items():
        kept = [r for r in rows if sizes[_bucket_prefix(r["kaggle"])] <= opts.max_input_bytes]
        skipped += len(rows) - len(kept)
        chosen[repo] = kept
    used = {_bucket_prefix(r["kaggle"]) for rows in chosen.values() for r in rows}
    return {
        "tasks": chosen,
        "skipped": skipped,
        "input_bytes": sum(sizes[p] for p in used),
    }


def smoldataenvs_estimate(opts: SmolImportOptions) -> dict[str, int]:
    """What an import with these options selects and transfers; uploads nothing."""
    sel = _select_tasks(opts)
    return {
        "train": len(sel["tasks"][SMOL_TRAIN]),
        "test": len(sel["tasks"][SMOL_TEST]),
        "skipped": sel["skipped"],
        "input_bytes": sel["input_bytes"],
    }


# ---------------- SmolDataEnvs import ----------------


def _object_sizes(s3, bucket: str, prefix: str) -> dict[str, int]:
    """Key → size of every S3 object under `prefix`."""
    out: dict[str, int] = {}
    kw: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
    while True:
        resp = s3.list_objects_v2(**kw)
        out.update({o["Key"]: o["Size"] for o in resp.get("Contents", [])})
        if not resp.get("IsTruncated"):
            return out
        kw["ContinuationToken"] = resp["NextContinuationToken"]


def _upload_tree(s3, local: Path, bucket: str, prefix: str) -> int:
    """Upload every file under `local` to `prefix`, skipping objects already there with the
    same size. Returns the number of files uploaded."""
    have = _object_sizes(s3, bucket, prefix)
    sent = 0
    for f in sorted(p for p in local.rglob("*") if p.is_file() and not p.is_symlink()):
        key = f"{prefix}{f.relative_to(local).as_posix()}"
        if "__pycache__" in key or have.get(key) == f.stat().st_size:
            continue
        s3.upload_file(str(f), bucket, key)
        sent += 1
    return sent


def _upload_one(s3, local: Path, bucket: str, key: str) -> None:
    if _object_sizes(s3, bucket, key).get(key) != local.stat().st_size:
        s3.upload_file(str(local), bucket, key)


def smoldataenvs_rows(
    dataset_id: str,
    region: str,
    bucket: str,
    log: Callable[[str], Any],
    opts: SmolImportOptions,
) -> dict[str, Any]:
    """Stage the selected Tasks and their input files in S3 and return payload rows:
    train, test (held out) and val (a stratified subset of test). Idempotent: a re-run
    uploads only what is missing, and fully staged input prefixes are not downloaded again."""
    sel = _select_tasks(opts)
    if sel["skipped"]:
        log(f"skipped {sel['skipped']} tasks whose input files exceed {opts.max_input_bytes} bytes")
    hub = _hub()
    base = f"datasets/{dataset_id}/{SMOLDATAENVS}"
    s3 = aws.client("s3", region)
    out: dict[str, Any] = {"skipped": sel["skipped"]}
    with tempfile.TemporaryDirectory(prefix="smoldataenvs-") as tmp:
        staged: dict[str, list[tuple[dict[str, Any], Path]]] = {}
        for repo, rows in sel["tasks"].items():
            root = hub.task_dirs(
                repo, SMOL_REVISIONS[repo], [r["task_dir"] for r in rows], Path(tmp) / repo
            )
            staged[repo] = [(read_task(root / "tasks" / r["task_dir"]), root) for r in rows]
        image = require_shared_image(t for items in staged.values() for t, _ in items)
        log(f"environment image: {image}")
        for repo, items in staged.items():
            want = {r["task_dir"]: _bucket_prefix(r["kaggle"]) for r in sel["tasks"][repo]}
            for t, _ in items:
                if t["env"].get("HF_BUCKET") != SMOL_BUCKET or (
                    t["env"].get("BUCKET_PREFIX") != want[t["name"]]
                ):
                    raise AppError(
                        "dataset.harbor_invalid_task",
                        f"{t['name']}: input files are not where the manifest says",
                    )

        prefixes = sorted(
            {t["env"].get("BUCKET_PREFIX") for items in staged.values() for t, _ in items}
        )
        for n, prefix in enumerate(prefixes, 1):
            # Written only after the whole prefix is uploaded, so a crash mid-prefix is
            # resumed; kept outside inputs/ so it never lands in the Task's input dir.
            done = f"{base}/inputs-complete/{prefix}"
            if _object_sizes(s3, bucket, done):
                continue
            local = Path(tmp) / "inputs" / prefix
            hub.download_prefix(prefix, local)
            _upload_tree(s3, local, bucket, f"{base}/inputs/{prefix}/")
            s3.put_object(Bucket=bucket, Key=done, Body=b"")
            for f in sorted(local.rglob("*"), reverse=True):
                f.unlink() if f.is_file() else f.rmdir()
            log(f"inputs {n}/{len(prefixes)}: {prefix}")

        for repo, items in staged.items():
            rows = []
            for task, root in items:
                key = f"{base}/tasks/{task['name']}/"
                task_dir = root / "tasks" / task["name"]
                for sub in ("instruction.md", "task.toml"):
                    if (task_dir / sub).is_file():
                        _upload_one(s3, task_dir / sub, bucket, f"{key}{sub}")
                _upload_tree(s3, task_dir / "tests", bucket, f"{key}tests/")
                rows.append(
                    {
                        "payload": {
                            "task_id": task["name"],
                            "task_uri": f"s3://{bucket}/{key}",
                            "input_uri": (
                                f"s3://{bucket}/{base}/inputs/{task['env']['BUCKET_PREFIX']}/"
                            ),
                        },
                        "prompt": [{"role": "user", "content": task["instruction"]}],
                    }
                )
            out[SMOL_SPLIT[repo]] = rows
            log(f"{SMOL_SPLIT[repo]}: {len(rows)} tasks staged")
    val_ids = {r["task_dir"] for r in _stratified(sel["tasks"][SMOL_TEST], VAL_TASKS, opts.seed)}
    out["val"] = [r for r in out["test"] if r["payload"]["task_id"] in val_ids]
    return out


# ---------------- uploaded Harbor Task sets ----------------

HARBOR = "harbor"  # S3 namespace of uploaded Task sets
ENVIRONMENT_DIR = "environment"
INPUT_DIR = "input"
LAYOUT_DIRS = ("train", "test", ENVIRONMENT_DIR)  # meaningful at an upload's top level
MAX_EXTRACT_BYTES = 4 * 1024**3
MAX_ENVIRONMENT_BYTES = 200 * 1024**2  # becomes the Agent's docker build context
MAX_TASKS = 20000
UPLOAD_VAL_TASKS = VAL_TASKS


def extract_archive(archive: Path, dest: Path, max_bytes: int = MAX_EXTRACT_BYTES) -> None:
    """Unpack a .zip / .tar(.gz) upload. Links, absolute paths and `..` are refused, and
    the unpacked size is capped, so nothing lands outside `dest`."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()

    def target(name: str) -> Path:
        out = (dest / name).resolve()
        if name.startswith("/") or not out.is_relative_to(root):
            raise AppError("dataset.harbor_bad_archive", f"unsafe path in archive: {name}")
        return out

    total = 0
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                target(info.filename)
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise AppError(
                        "dataset.harbor_bad_archive", f"link in archive: {info.filename}"
                    )
                total += info.file_size
                if total > max_bytes:
                    raise AppError("dataset.harbor_bad_archive", "archive unpacks to too much data")
            z.extractall(dest)
        return
    try:
        tf = tarfile.open(archive)
    except tarfile.TarError as e:
        raise AppError("dataset.harbor_bad_archive", "upload a .zip or .tar.gz archive") from e
    with tf:
        members = tf.getmembers()
        for m in members:
            target(m.name)
            if not (m.isfile() or m.isdir()):
                raise AppError("dataset.harbor_bad_archive", f"link or device in archive: {m.name}")
            total += m.size
            if total > max_bytes:
                raise AppError("dataset.harbor_bad_archive", "archive unpacks to too much data")
        tf.extractall(dest, members=members, filter="data")


def _content_root(root: Path) -> Path:
    """Archives often wrap everything in one folder: look inside it."""
    entries = [p for p in root.iterdir() if not p.name.startswith((".", "__MACOSX"))]
    only = entries[0] if len(entries) == 1 and entries[0].is_dir() else None
    if only and only.name not in LAYOUT_DIRS and not (only / "task.toml").exists():
        return _content_root(only)
    return root


def _task_dirs(root: Path) -> list[Path]:
    """Directories holding a task.toml, not nested inside another Task."""
    found = sorted(p.parent for p in root.rglob("task.toml") if p.is_file())
    out: list[Path] = []
    for d in found:
        if not any(d.is_relative_to(t) for t in out):
            out.append(d)
    return out


def tree_digest(root: Path) -> str:
    """sha256 over the relative paths and bytes of every file under `root`."""
    h = hashlib.sha256()
    for f in sorted(p for p in root.rglob("*") if p.is_file()):
        h.update(f.relative_to(root).as_posix().encode() + b"\0")
        h.update(hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()


def _tree_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def harbor_layout(root: Path) -> dict[str, Any]:
    """{"splits": {split: [task dir]}, "environment": dir | None} of an unpacked upload:
    `train/` and `test/` folders, else every Task is a training Task."""
    root = _content_root(root)
    splits: dict[str, list[Path]] = {}
    for split in ("train", "test"):
        if (root / split).is_dir() and (dirs := _task_dirs(root / split)):
            splits[split] = dirs
    if not splits:
        splits = {"train": _task_dirs(root)}
    if not splits.get("train"):
        raise AppError("dataset.harbor_no_tasks", "no training Tasks (directories with task.toml)")
    n = sum(len(v) for v in splits.values())
    if n > MAX_TASKS:
        raise AppError("dataset.harbor_too_many", f"{n} Tasks; the limit is {MAX_TASKS}")
    for split, dirs in splits.items():
        names = [d.name for d in dirs]
        if len(set(names)) != len(names):
            raise AppError("dataset.harbor_invalid_task", f"{split}: Task names must be unique")
        for d in dirs:
            if not (d / "tests" / "test.sh").is_file():
                raise AppError(
                    "dataset.harbor_invalid_task", f"{d.name}: tests/test.sh (the Verifier) missing"
                )
    return {"splits": splits, "environment": _environment_dir(root, splits)}


def _environment_dir(root: Path, splits: dict[str, list[Path]]) -> Path | None:
    top = root / ENVIRONMENT_DIR
    if (top / "Dockerfile").is_file():
        return top
    envs = [d / ENVIRONMENT_DIR for dirs in splits.values() for d in dirs]
    with_files = [e for e in envs if (e / "Dockerfile").is_file()]
    if not with_files:
        return None
    if len(with_files) != len(envs) or len({tree_digest(e) for e in with_files}) != 1:
        raise AppError(
            "dataset.harbor_mixed_environments",
            "Tasks must share one environment: their environment/ directories differ",
        )
    return with_files[0]


def _shared_image(tasks: list[dict[str, Any]], has_dockerfile: bool) -> str | None:
    """With an environment Dockerfile a Task may leave docker_image out; all that name one
    must still name the same image."""
    if not has_dockerfile:
        return require_shared_image(tasks)
    images = {t["docker_image"] for t in tasks} - {None}
    if len(images) > 1:
        return require_shared_image(tasks)
    return images.pop() if images else None


def harbor_upload_rows(
    dataset_id: str,
    region: str,
    bucket: str,
    log: Callable[[str], Any],
    archive: Path,
    val_fraction: float = 0.1,
    seed: int = 0,
) -> dict[str, Any]:
    """Unpack, check and stage an uploaded Task set; return payload rows per split (train,
    val, and test when the archive has one) and the environment record. Idempotent: a
    re-run uploads only what is missing."""
    base = f"datasets/{dataset_id}/{HARBOR}"
    s3 = aws.client("s3", region)
    with tempfile.TemporaryDirectory(prefix="harbor-") as tmp:
        unpacked = Path(tmp) / "x"
        extract_archive(archive, unpacked)
        layout = harbor_layout(unpacked)
        env_dir: Path | None = layout["environment"]
        tasks = {
            split: [(read_task(d), d) for d in dirs] for split, dirs in layout["splits"].items()
        }
        image = _shared_image(
            [t for items in tasks.values() for t, _ in items], env_dir is not None
        )
        staged_env = Path(tmp) / ENVIRONMENT_DIR
        if env_dir is not None:
            if _tree_bytes(env_dir) > MAX_ENVIRONMENT_BYTES:
                raise AppError(
                    "dataset.harbor_environment_too_large",
                    f"environment/ is larger than {MAX_ENVIRONMENT_BYTES // 1024**2} MB",
                )
            shutil.copytree(env_dir, staged_env, symlinks=False)
        else:
            staged_env.mkdir()
            (staged_env / "Dockerfile").write_text(f"FROM {image}\n")
        environment = {
            "s3_uri": f"s3://{bucket}/{base}/{ENVIRONMENT_DIR}/",
            "digest": tree_digest(staged_env),
            "docker_image": image,
            "generated": env_dir is None,
        }
        _upload_tree(s3, staged_env, bucket, f"{base}/{ENVIRONMENT_DIR}/")
        log(
            "environment: "
            + (f"FROM {image} (no environment/ Dockerfile)" if env_dir is None else "Dockerfile")
        )

        out: dict[str, Any] = {"environment": environment}
        for split, items in tasks.items():
            rows = []
            for task, task_dir in items:
                key = f"{base}/tasks/{split}/{task['name']}/"
                for sub in ("instruction.md", "task.toml"):
                    _upload_one(s3, task_dir / sub, bucket, f"{key}{sub}")
                _upload_tree(s3, task_dir / "tests", bucket, f"{key}tests/")
                payload = {"task_id": task["name"], "task_uri": f"s3://{bucket}/{key}"}
                inputs = task_dir / INPUT_DIR
                if inputs.is_dir() and any(p.is_file() for p in inputs.rglob("*")):
                    prefix = f"{base}/inputs/{split}/{task['name']}/"
                    _upload_tree(s3, inputs, bucket, prefix)
                    payload["input_uri"] = f"s3://{bucket}/{prefix}"
                rows.append(
                    {
                        "payload": payload,
                        "prompt": [{"role": "user", "content": task["instruction"]}],
                    }
                )
            out[split] = rows
            log(f"{split}: {len(rows)} tasks staged")
    rng = random.Random(seed)
    if "test" in out:
        out["val"] = sorted(
            rng.sample(out["test"], min(UPLOAD_VAL_TASKS, len(out["test"]))),
            key=lambda r: r["payload"]["task_id"],
        )
    elif val_fraction > 0 and len(out["train"]) > 1:
        rows = list(out["train"])
        rng.shuffle(rows)
        n = min(len(rows) - 1, max(1, round(len(rows) * val_fraction)))
        out["val"], out["train"] = rows[:n], rows[n:]
    return out

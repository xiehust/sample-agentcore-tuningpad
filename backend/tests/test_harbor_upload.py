"""Uploaded Harbor Task sets (#14): archive checks, staging, the environment an Agent builds,
and the environment match a run or eval requires. S3 is stubbed."""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from app.core.errors import AppError
from app.services import harbor
from tests.test_harbor_tasks import _wait, s3_stub

IMAGE = "docker.io/example/env:1"
DOCKERFILE = "FROM python:3.12-slim-bookworm\nRUN pip install pandas==3.1.1\n"


def make_task(
    root: Path,
    name: str,
    *,
    image: str | None = IMAGE,
    inputs: dict[str, str] | None = None,
    environment: str | None = None,
    verifier: bool = True,
) -> Path:
    d = root / name
    (d / "tests").mkdir(parents=True)
    (d / "instruction.md").write_text(f"Solve {name}; write /workdir/answer.txt")
    env = f'[environment]\ndocker_image = "{image}"\n' if image else ""
    (d / "task.toml").write_text(f'schema_version = "1.2"\n{env}[verifier]\ntimeout_sec = 60.0\n')
    if verifier:
        (d / "tests" / "test.sh").write_text("echo 1 > /logs/verifier/reward.txt\n")
    for rel, text in (inputs or {}).items():
        (d / harbor.INPUT_DIR / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / harbor.INPUT_DIR / rel).write_text(text)
    if environment is not None:
        (d / harbor.ENVIRONMENT_DIR).mkdir()
        (d / harbor.ENVIRONMENT_DIR / "Dockerfile").write_text(environment)
    return d


def tar_gz(src: Path, dest: Path, wrap: str | None = "tasks-v1") -> Path:
    with tarfile.open(dest, "w:gz") as tf:
        for p in sorted(src.rglob("*")):
            arc = p.relative_to(src).as_posix()
            tf.add(p, arcname=f"{wrap}/{arc}" if wrap else arc, recursive=False)
    return dest


def zip_of(src: Path, dest: Path) -> Path:
    with zipfile.ZipFile(dest, "w") as z:
        for p in sorted(src.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(src).as_posix())
    return dest


def stage(tmp_path: Path, archive: Path, **kw):
    s3, existing = s3_stub()
    from app.core import aws

    aws.set_factory(lambda service, region: s3)
    out = harbor.harbor_upload_rows("ds-1", "us-east-1", "bkt", print, archive, **kw)
    return out, existing


def test_tasks_inputs_and_verifiers_are_staged_with_a_val_split(tmp_path):
    src = tmp_path / "src"
    for i in range(10):
        make_task(src, f"t{i}", inputs={"data.csv": f"a,b\n{i},2\n"} if i % 2 == 0 else None)
    out, existing = stage(tmp_path, tar_gz(src, tmp_path / "a.tar.gz"), val_fraction=0.2)

    assert len(out["train"]) == 8 and len(out["val"]) == 2 and "test" not in out
    rows = {r["payload"]["task_id"]: r for r in out["train"] + out["val"]}
    t0 = rows["t0"]["payload"]
    assert t0["task_uri"] == "s3://bkt/datasets/ds-1/harbor/tasks/train/t0/"
    assert t0["input_uri"] == "s3://bkt/datasets/ds-1/harbor/inputs/train/t0/"
    assert "input_uri" not in rows["t1"]["payload"]  # no input/ directory
    assert rows["t0"]["prompt"][0]["content"].startswith("Solve t0")
    assert "datasets/ds-1/harbor/tasks/train/t0/tests/test.sh" in existing
    assert "datasets/ds-1/harbor/inputs/train/t0/data.csv" in existing
    # no environment/ anywhere: the Agent builds FROM the shared docker_image
    env = out["environment"]
    assert env["generated"] is True and env["docker_image"] == IMAGE
    assert env["s3_uri"] == "s3://bkt/datasets/ds-1/harbor/environment/"
    assert existing["datasets/ds-1/harbor/environment/Dockerfile"] == len(f"FROM {IMAGE}\n")


def test_train_and_test_folders_and_a_top_level_environment(tmp_path):
    src = tmp_path / "src"
    for i in range(3):
        make_task(src / "train", f"a{i}", image=None)
        make_task(src / "test", f"b{i}", image=None)
    (src / "environment").mkdir()
    (src / "environment" / "Dockerfile").write_text(DOCKERFILE)
    (src / "environment" / "requirements.txt").write_text("pandas\n")
    out, existing = stage(tmp_path, zip_of(src, tmp_path / "a.zip"))

    assert [len(out[k]) for k in ("train", "val", "test")] == [3, 3, 3]
    assert out["test"][0]["payload"]["task_uri"].endswith("/harbor/tasks/test/b0/")
    env = out["environment"]
    assert env["generated"] is False and env["docker_image"] is None
    assert "datasets/ds-1/harbor/environment/requirements.txt" in existing
    staged = tmp_path / "env"
    (staged).mkdir()
    (staged / "Dockerfile").write_text(DOCKERFILE)
    (staged / "requirements.txt").write_text("pandas\n")
    assert env["digest"] == harbor.tree_digest(staged)


def test_identical_per_task_environments_are_one_environment(tmp_path):
    src = tmp_path / "src"
    for i in range(3):
        make_task(src, f"t{i}", environment=DOCKERFILE)
    out, _ = stage(tmp_path, tar_gz(src, tmp_path / "a.tar.gz", wrap=None), val_fraction=0)
    assert len(out["train"]) == 3 and "val" not in out
    assert out["environment"]["generated"] is False


@pytest.mark.parametrize(
    "build, code",
    [
        (
            lambda src: make_task(src, "t0", image="img:a") and make_task(src, "t1", image="img:b"),
            "dataset.harbor_mixed_images",
        ),
        (
            lambda src: make_task(src, "t0", environment=DOCKERFILE)
            and make_task(src, "t1", environment=DOCKERFILE + "RUN true\n"),
            "dataset.harbor_mixed_environments",
        ),
        (lambda src: make_task(src, "t0", verifier=False), "dataset.harbor_invalid_task"),
        (lambda src: (src / "notes").mkdir(parents=True), "dataset.harbor_no_tasks"),
        (lambda src: make_task(src / "test", "t0"), "dataset.harbor_no_tasks"),
    ],
)
def test_task_sets_that_cannot_share_one_agent_are_refused(tmp_path, build, code):
    src = tmp_path / "src"
    src.mkdir()
    build(src)
    with pytest.raises(AppError) as e:
        stage(tmp_path, tar_gz(src, tmp_path / "a.tar.gz"))
    assert e.value.code == code


def test_archives_with_links_or_escaping_paths_are_refused(tmp_path):
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tf:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"hi"))
    with pytest.raises(AppError) as e:
        harbor.extract_archive(bad, tmp_path / "x")
    assert e.value.code == "dataset.harbor_bad_archive"

    link = tmp_path / "link.tar.gz"
    with tarfile.open(link, "w:gz") as tf:
        info = tarfile.TarInfo("t0/task.toml")
        info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(AppError) as e:
        harbor.extract_archive(link, tmp_path / "y")
    assert e.value.code == "dataset.harbor_bad_archive"

    with pytest.raises(AppError) as e:
        (tmp_path / "plain.txt").write_text("not an archive")
        harbor.extract_archive(tmp_path / "plain.txt", tmp_path / "z")
    assert e.value.code == "dataset.harbor_bad_archive"


def test_console_uploads_harbor_tasks_and_records_the_environment(client, stub_aws, tmp_path):
    from app.services import project as proj

    proj.save_region("us-east-1", {"status": "ready", "bucket": "bkt"})
    s3, _ = s3_stub()
    stub_aws({"s3": s3})
    src = tmp_path / "src"
    for i in range(4):
        make_task(src, f"t{i}")
    archive = tar_gz(src, tmp_path / "a.tar.gz")
    with archive.open("rb") as f:
        r = client.post(
            "/api/datasets/harbor",
            data={"name": "mine", "template_id": "multi_harness", "region": "us-east-1"},
            files={"file": ("a.tar.gz", f, "application/gzip")},
        )
    assert r.status_code == 200, r.text
    assert _wait(r.json()["job_id"]) == ("succeeded", None)
    d = client.get(f"/api/datasets/{r.json()['id']}").json()
    assert d["status"] == "ready" and d["source"] == "upload:harbor"
    assert d["stats"] == {"train": 3, "val": 1}
    assert d["environment"]["docker_image"] == IMAGE

    with archive.open("rb") as f:
        r = client.post(
            "/api/datasets/harbor",
            data={"name": "x", "template_id": "gsm8k_math", "region": "us-east-1"},
            files={"file": ("a.tar.gz", f, "application/gzip")},
        )
    assert r.status_code == 400 and r.json()["code"] == "dataset.no_harbor"


# ---------------- the Agent builds the dataset's environment ----------------


def test_merged_dockerfile_names_the_environment_stage():
    from app.services import agents as svc

    env = "ARG V=3.12\nFROM python:${V}-slim AS base\nRUN echo hi\nFROM base AS final\nRUN x\n"
    merged = svc.merge_dockerfiles(env, 'FROM tp_environment\nCMD ["x"]\n')
    assert "FROM python:${V}-slim AS base" in merged
    assert "FROM base AS tp_environment\nRUN x\n\nFROM tp_environment" in merged
    with pytest.raises(AppError) as e:
        svc.merge_dockerfiles("RUN true\n", "FROM tp_environment\n")
    assert e.value.code == "agent.environment_invalid"
    with pytest.raises(AppError) as e:
        svc.merge_dockerfiles("FROM x AS tp_agent\n", "FROM tp_environment\n")
    assert e.value.code == "agent.environment_invalid"


def _ready_dataset(did: str, env: dict | None, template_id: str = "multi_harness"):
    from app.core.db import session_scope
    from app.models import Dataset

    with session_scope() as s:
        s.add(
            Dataset(
                id=did,
                name=did,
                region="us-east-1",
                source="upload:harbor" if env else "builtin:smoldataenvs",
                template_id=template_id,
                status="ready",
                splits={},
                sample=[{"payload": {"task_id": f"{did}-t0", "task_uri": "s3://bkt/x/"}}],
                stats={},
                environment=env,
            )
        )


def test_agent_build_context_uses_the_datasets_environment(monkeypatch, tmp_path, stub_aws):
    from app.services import agents as svc

    env_src = tmp_path / "env"
    env_src.mkdir()
    (env_src / "Dockerfile").write_text(DOCKERFILE)
    digest = harbor.tree_digest(env_src)
    _ready_dataset(
        "ds-h", {"s3_uri": "s3://bkt/datasets/ds-h/harbor/environment/", "digest": digest}
    )

    class Paginator:
        def paginate(self, Bucket, Prefix):
            return [{"Contents": [{"Key": f"{Prefix}Dockerfile"}]}]

    def download_file(_args):
        _bucket, _key, dest = _args
        Path(dest).write_text(DOCKERFILE)

    from tests.conftest import StubClient

    stub_aws(
        {"s3": StubClient(get_paginator=lambda _args: Paginator(), download_file=download_file)}
    )
    monkeypatch.setattr(svc.toolkit_source, "resolve_source", lambda: (tmp_path, "sha"))
    monkeypatch.setattr(
        svc.toolkit_source, "copy_tracked", lambda root, dest, expected_revision: dest
    )
    monkeypatch.setattr(svc, "toolkit_wheel", lambda ctx, private: ctx / "dist")
    agent = {
        "id": "ag-h",
        "source": "template",
        "template_id": "multi_harness",
        "config": {"environment_dataset_id": "ds-h", "environment_digest": digest},
    }
    ctx = svc.prepare_context(agent)
    dockerfile = (ctx / "Dockerfile").read_text()
    assert dockerfile.startswith(
        "FROM python:3.12-slim-bookworm AS tp_environment\nRUN pip install pandas"
    )
    assert "FROM tp_environment" in dockerfile and "COPY --from=tp_agent" in dockerfile
    assert (svc.environment_dir("ag-h") / "Dockerfile").read_text() == DOCKERFILE
    assert not (ctx / "environment").exists()  # the environment is its own build context
    assert svc.static_checks(ctx)["errors"] == []

    # the template's own environment when the Agent names no dataset
    ctx = svc.prepare_context({**agent, "id": "ag-d", "config": {}})
    assert (ctx / "Dockerfile").read_text().startswith("# The SmolDataEnvs Task environment")

    # an environment that changed after the Agent was created is not built
    with pytest.raises(AppError) as e:
        svc.prepare_context({**agent, "config": {**agent["config"], "environment_digest": "x"}})
    assert e.value.code == "agent.environment_changed"


def test_docker_build_passes_the_agent_folder_as_a_named_context(monkeypatch, tmp_path):
    from app.services import agents as svc

    calls = []
    monkeypatch.setattr(svc.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(svc, "_run", lambda cmd, log, **kw: calls.append((cmd, kw)))
    svc.docker_build(tmp_path / "ctx", "t:1", print, environment=tmp_path / "env")
    cmd = calls[0][0]
    assert cmd[-1] == str(tmp_path / "env")
    assert f"tp_agent={tmp_path / 'ctx'}" in cmd and str(tmp_path / "ctx" / "Dockerfile") in cmd
    svc.docker_build(tmp_path / "ctx", "t:1", print)
    assert calls[1][0][-1] == "."


def test_agent_creation_records_the_environment_digest(client):
    _ready_dataset("ds-h", {"s3_uri": "s3://bkt/e/", "digest": "d1"})
    _ready_dataset("ds-s", None)
    body = {
        "name": "mh-env",
        "source": "template",
        "template_id": "multi_harness",
        "region": "us-east-1",
    }
    from app.jobs import engine as eng

    started = []
    original = eng.get_engine().start
    try:
        eng.get_engine().start = lambda job_type, target, payload: started.append(target) or "j"
        r = client.post("/api/agents", json={**body, "environment_dataset_id": "ds-h"})
        assert r.status_code == 200, r.text
        a = client.get(f"/api/agents/{r.json()['id']}").json()
        assert a["config"]["environment_digest"] == "d1"
        for bad in ("ds-s", "ds-missing"):
            r = client.post(
                "/api/agents", json={**body, "name": "mh-bad", "environment_dataset_id": bad}
            )
            assert r.json()["code"] == "agent.environment_dataset_invalid"
    finally:
        eng.get_engine().start = original


def test_runs_and_smoke_use_only_datasets_of_the_agents_environment():
    from types import SimpleNamespace

    from app.pipelines import agent as pagent
    from app.services import task_environment

    custom = SimpleNamespace(name="mine", environment={"digest": "d1"})
    smol = SimpleNamespace(name="smol", environment=None)
    task_environment.require_match({"environment_digest": "d1"}, custom, None)
    task_environment.require_match({}, smol)
    for agent_cfg, ds in (({}, custom), ({"environment_digest": "d1"}, smol)):
        with pytest.raises(AppError) as e:
            task_environment.require_match(agent_cfg, ds)
        assert e.value.code == "task_environment.mismatch"

    _ready_dataset("ds-h", {"s3_uri": "s3://bkt/e/", "digest": "d1"})
    _ready_dataset("ds-s", None)
    agent = {"source": "template", "template_id": "multi_harness", "config": {}}
    ids = lambda cfg: [  # noqa: E731
        p["task_id"]
        for p in pagent._base_smoke_payloads({**agent, "config": cfg}, None, "us-east-1")
    ]
    assert ids({}) == ["ds-s-t0"]
    assert ids({"environment_digest": "d1"}) == ["ds-h-t0"]


def test_an_environment_that_does_not_build_fails_with_its_own_error(monkeypatch, tmp_path):
    from app.services import agents as svc

    monkeypatch.setattr(svc.shutil, "which", lambda name: "/usr/bin/docker")
    log = (
        '#13 [stage-1 1/10] RUN ... || { echo "TuningPad: the Task environment needs python3" ...\n'
        "#13 0.213 TuningPad: the Task environment needs python3 >= 3.11\n#13 ERROR\n"
    )

    def fail(cmd, log_fn, **kw):
        raise AppError("agent.command_failed", "docker buildx build exited 1", detail=log)

    monkeypatch.setattr(svc, "_run", fail)
    with pytest.raises(AppError) as e:
        svc.docker_build(tmp_path / "ctx", "t:1", print, environment=tmp_path / "env")
    assert e.value.code == "agent.environment_build_failed"
    assert str(e.value) == "TuningPad: the Task environment needs python3 >= 3.11"
    log = "no match for platform in manifest\n"
    with pytest.raises(AppError) as e:
        svc.docker_build(tmp_path / "ctx", "t:1", print, environment=tmp_path / "env")
    assert "linux/arm64" in str(e.value) and e.value.detail == log
    with pytest.raises(AppError) as e:  # an Agent without an environment keeps the generic error
        svc.docker_build(tmp_path / "ctx", "t:1", print)
    assert e.value.code == "agent.command_failed"

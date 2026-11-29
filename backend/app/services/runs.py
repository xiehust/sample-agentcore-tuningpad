"""Run helpers: rendering a run into k8s objects, RayJob status, S3 log tail."""

from __future__ import annotations

import json
import math
from typing import Any

from botocore.exceptions import ClientError

from ..catalog import instances
from ..core import aws
from ..core.errors import AppError
from ..render import train as rt
from ..templates_lib import get_template
from . import kube, pools

RAYJOB_API = "ray.io/v1"


def rayjob_name(run_id: str, attempt: int) -> str:
    return f"{run_id}-a{attempt}".lower()


def config_map_name(run_id: str) -> str:
    return f"{run_id}-cfg".lower()


def run_dir(run_id: str) -> str:
    return f"{rt.FSX_MOUNT}/runs/{run_id}"


def validate_training_contract(
    spec: dict[str, Any], compute: dict[str, Any]
) -> tuple[rt.TrainingMode, dict[str, Any], int | None]:
    """Pure validation before persistence, image/capacity work and every submission.

    Legacy specs fall back only when the key is absent. The deadline bounds a RayJob
    attempt, not capacity waits; an attempt that reaches it ends the Run without a retry
    (stage_monitor), and budget_usd caps the total Run cost.
    """
    params = rt.merge_params(spec.get("params"))
    mode = rt.validate_training_contract(spec.get("training_mode", "sync"), spec["plan"], params)
    hours = compute.get("max_hours")
    if mode == "colocate_async":
        if (
            type(hours) not in (int, float)
            or not 0 < hours <= 720
            or not math.isfinite(hours)
            or int(hours * 3600) < 1
        ):
            raise AppError(
                "run.async_deadline_required",
                "colocate_async requires finite max_hours ≤ 720 yielding at least one second",
            )
    return mode, params, int(hours * 3600) if hours else None


def dataset_uris(
    train_splits: dict[str, Any] | None, val_splits: dict[str, Any] | None, val_split: str
) -> dict[str, str]:
    """The train/val parquet a run trains on: the val dataset's split if one was picked,
    else the train dataset's own val split."""
    out = {}
    if train_splits and "train" in train_splits:
        out["train"] = train_splits["train"]["s3_uri"]
    if val_splits is not None:
        if val_split in val_splits:
            out["val"] = val_splits[val_split]["s3_uri"]
    elif train_splits and "val" in train_splits:
        out["val"] = train_splits["val"]["s3_uri"]
    return out


def rollout_settings(template_id: str | None, params: dict[str, Any]) -> dict[str, Any]:
    """A new run's rollout settings (its spec.agent_loop) for the Agent's template."""
    template_loop = (get_template(template_id).get("agent_loop") or {}) if template_id else {}
    return rt.agent_loop_settings(template_loop, params)


def render(
    run: dict[str, Any],
    *,
    cluster: dict[str, Any],
    runtime_arn: str,
    bucket: str,
    image: str,
    template_loop: dict[str, Any],
    datasets: dict[str, str],
    attempt: int,
) -> dict[str, Any]:
    mode, params, deadline = validate_training_contract(run["spec"], run["compute"])
    spec = instances.spec(run["compute"]["instance_type"])
    nodes = int(run["compute"]["nodes"])
    plan = run["spec"]["plan"]
    rdir = run_dir(run["id"])
    model_dir = f"{rt.FSX_MOUNT}/models/{run['model_id'].replace('/', '--')}"
    data_files = {f"{rdir}/data/train.parquet": datasets["train"]}
    if datasets.get("val"):
        data_files[f"{rdir}/data/val.parquet"] = datasets["val"]
    hydra = rt.overrides(
        plan=plan,
        params=params,
        spec=spec,
        nodes=nodes,
        model_path=model_dir,
        train_file=f"{rdir}/data/train.parquet",
        val_file=f"{rdir}/data/val.parquet" if datasets.get("val") else None,
        ckpt_dir=f"{rdir}/ckpt",
        project="tuningpad",
        experiment=run["id"],
        training_mode=mode,
    )
    script = rt.train_script(
        run_id=run["id"],
        bucket=bucket,
        region=cluster["region"],
        model_id=run["model_id"],
        model_dir=model_dir,
        data=data_files,
        hydra=hydra,
        profile=plan["profile"],
        run_dir=rdir,
    )
    cm = rt.config_map(
        config_map_name(run["id"]),
        kube.NAMESPACE,
        run["id"],
        {
            "train.sh": script,
            "agentcore_agent.yaml": rt.agent_loop_yaml(
                template_loop, params, run["spec"].get("agent_loop")
            ),
            "hydra.json": json.dumps(hydra, indent=1),
        },
    )
    env = rt.pod_env(
        region=cluster["region"],
        runtime_arn=runtime_arn,
        multi_node=nodes > 1,
        spec=spec,
    )
    job = rt.rayjob(
        run_id=run["id"],
        name=rayjob_name(run["id"], attempt),
        namespace=kube.NAMESPACE,
        image=image,
        spec=spec,
        nodes=nodes,
        group=run["compute"]["instance_group"],
        env=env,
        config_map=config_map_name(run["id"]),
        service_account="tuningpad-workload",
        pvc="fsx",
        active_deadline_s=deadline,
        node_selector=pools.node_selector(
            run["compute"].get("provider", pools.HYPERPOD), run["compute"]["instance_group"]
        ),
    )
    if mode == "colocate_async":
        rendered_deadline = job["spec"].get("activeDeadlineSeconds")
        assert type(rendered_deadline) is int and rendered_deadline >= 1
    return {"config_map": cm, "rayjob": job, "hydra": hydra}


def rayjob_state(region: str, eks: str, name: str) -> dict[str, Any] | None:
    obj = kube.get(region, eks, RAYJOB_API, "RayJob", name)
    if not obj:
        return None
    st = obj.get("status") or {}
    return {
        "deployment": st.get("jobDeploymentStatus"),
        "job": st.get("jobStatus"),
        "message": st.get("message") or st.get("reason"),
        # KubeRay's JobFailedReason, e.g. DeadlineExceeded once activeDeadlineSeconds passed
        "reason": st.get("reason"),
        "start": st.get("startTime"),
        "end": st.get("endTime"),
        "cluster": st.get("rayClusterName"),
    }


def run_pods(region: str, eks: str, run_id: str) -> list[dict[str, Any]]:
    pods = kube.list_objects(
        region, eks, "v1", "Pod", label_selector="ray.io/node-type"
    )  # head+worker pods
    out = []
    for p in pods:
        labels = p["metadata"].get("labels") or {}
        cluster = labels.get("ray.io/cluster", "")
        if not cluster.startswith(run_id.lower()):
            continue
        st = p.get("status") or {}
        waiting = next(
            (
                c.get("state", {}).get("waiting", {}).get("reason")
                for c in st.get("containerStatuses") or []
                if c.get("state", {}).get("waiting")
            ),
            None,
        )
        out.append(
            {
                "name": p["metadata"]["name"],
                "type": labels.get("ray.io/node-type"),
                "phase": st.get("phase"),
                "node": p.get("spec", {}).get("nodeName"),
                "ip": st.get("podIP"),
                "reason": waiting,
            }
        )
    return out


def read_log(
    region: str, bucket: str, run_id: str, offset: int, max_bytes: int = 4 * 1024**2
) -> tuple[str, int]:
    """Bytes [offset, offset+max) of runs/<id>/logs/train.log; ("", offset) if none yet."""
    try:
        r = aws.client("s3", region).get_object(
            Bucket=bucket,
            Key=f"runs/{run_id}/logs/train.log",
            Range=f"bytes={offset}-{offset + max_bytes - 1}",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] in {"NoSuchKey", "InvalidRange", "404", "416"}:
            return "", offset
        raise
    data = r["Body"].read()
    if len(data) == max_bytes:
        # don't split a multi-byte UTF-8 character across pages: hold back its lead bytes
        cut = len(data)
        for i in range(1, min(4, len(data)) + 1):
            b = data[-i]
            if b & 0xC0 != 0x80:  # lead byte (or ASCII) of the last character
                need = 1 if b < 0x80 else 2 if b >> 5 == 6 else 3 if b >> 4 == 14 else 4
                cut = len(data) - i if need > i else len(data)
                break
        data = data[:cut]
    return data.decode("utf-8", errors="replace"), offset + len(data)


def ckpt_steps(region: str, bucket: str, run_id: str) -> list[int]:
    try:
        body = (
            aws.client("s3", region)
            .get_object(Bucket=bucket, Key=f"runs/{run_id}/ckpt_index.json")["Body"]
            .read()
        )
    except ClientError:
        return []
    steps = []
    for name in json.loads(body).get("steps", []):
        try:
            steps.append(int(name.removeprefix("global_step_")))
        except ValueError:
            continue
    return sorted(steps)

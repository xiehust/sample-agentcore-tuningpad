import pytest

from app.core.auth import validate_startup
from app.core.config import Settings, reset_settings_cache


def test_health_and_loopback_without_password(client):
    assert client.get("/api/health").json() == {"ok": True}
    assert client.get("/api/auth/status").json() == {"auth_required": False, "authenticated": True}


def test_password_flow(monkeypatch, toolkit_installation):
    monkeypatch.setenv("TUNINGPAD_PASSWORD", "s3cret")
    reset_settings_cache()
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(start_background=False)) as c:
        r = c.get("/api/meta")
        assert r.status_code == 401 and r.json()["code"] == "auth.required"
        assert (
            c.post("/api/auth/login", json={"password": "nope"}).json()["code"]
            == "auth.invalid_password"
        )
        assert c.post("/api/auth/login", json={"password": "s3cret"}).status_code == 200
        assert c.get("/api/meta").status_code == 200
        c.post("/api/auth/logout")
        assert c.get("/api/meta").status_code == 401


def test_non_loopback_refused_without_password(client):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(start_background=False), client=("10.0.0.5", 1234)) as c:
        r = c.get("/api/meta")
        assert r.status_code == 403 and r.json()["code"] == "auth.loopback_only"


def test_startup_guard():
    with pytest.raises(RuntimeError):
        validate_startup(Settings(host="0.0.0.0", password=""))
    with pytest.raises(RuntimeError):
        validate_startup(Settings(run_mode="prod", password=""))
    validate_startup(Settings(host="0.0.0.0", password="x"))


def test_error_envelope(client):
    r = client.get("/api/jobs/missing")
    assert r.status_code == 404
    assert r.json()["code"] == "job.not_found"
    r = client.get("/api/nowhere")
    assert r.json()["code"] == "http.404"


def test_k8s_bearer_prefix_and_refresh(monkeypatch):
    import base64

    from kubernetes import client as kc

    from app.core import k8s

    tokens = iter(["t1", "t2"])
    monkeypatch.setattr(k8s, "eks_token", lambda r, n: next(tokens))

    class EKS:
        def describe_cluster(self, name):
            return {
                "cluster": {
                    "endpoint": "https://x",
                    "certificateAuthority": {"data": base64.b64encode(b"ca").decode()},
                }
            }

    monkeypatch.setattr(k8s.aws, "client", lambda svc, region=None: EKS())
    api = k8s._default_factory("us-east-1", "eks")
    cfg: kc.Configuration = api.configuration
    assert cfg.auth_settings()["BearerToken"]["value"] == "Bearer t1"
    monkeypatch.setattr(k8s, "TOKEN_TTL_S", -1)
    assert cfg.auth_settings()["BearerToken"]["value"] == "Bearer t2"


# ---------------- helm: stuck releases ----------------


class _Proc:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


@pytest.mark.parametrize(
    "status,version,fix",
    [
        ("pending-install", 1, "uninstall"),
        ("pending-upgrade", 3, "rollback"),
        ("deployed", 2, None),
        (None, 0, None),  # release absent
    ],
)
def test_helm_clears_release_left_pending_by_interrupted_run(status, version, fix):
    import json as _json

    from app.services import kube

    calls = []

    def run(argv, t=0):
        calls.append(argv[0])
        if argv[0] == "status":
            if status is None:
                return _Proc(1)
            return _Proc(0, _json.dumps({"info": {"status": status}, "version": version}))
        return _Proc(0)

    args = ["upgrade", "--install", "kuberay-operator", "c", "--namespace", "kuberay"]
    kube._clear_stuck_release(run, args)
    assert calls == ["status"] + ([fix] if fix else [])


def _pod(name, *conds):
    from types import SimpleNamespace as NS

    return NS(
        metadata=NS(name=name),
        status=NS(conditions=[NS(type=t, status=st, reason=r, message=m) for t, st, r, m in conds]),
    )


@pytest.mark.parametrize(
    "message,blocked",
    [
        ("0/1 nodes are available: 1 Too many pods. preemption: 0/1 nodes are available", True),
        ("0/2 nodes are available: 2 Insufficient memory.", True),
        ("no nodes available to schedule pods", False),  # system node still joining
        ("0/1 nodes are available: 1 node(s) had untolerated taint", False),
    ],
)
def test_unschedulable_pod_only_flags_full_nodes(monkeypatch, message, blocked):
    from types import SimpleNamespace as NS

    from app.services import kube

    seen = {}

    def list_namespaced_pod(ns, label_selector):
        seen.update(ns=ns, sel=label_selector)
        pending = _pod("op-1", ("PodScheduled", "False", "Unschedulable", message))
        return NS(items=[_pod("op-0", ("PodScheduled", "True", None, None)), pending])

    monkeypatch.setattr(kube.k8s, "core", lambda r, e: NS(list_namespaced_pod=list_namespaced_pod))
    got = kube.unschedulable_pod("us-east-1", "eks", "kuberay", "kuberay-operator")
    assert seen == {"ns": "kuberay", "sel": "app.kubernetes.io/instance=kuberay-operator"}
    assert got == (f"op-1: {message}" if blocked else None)


@pytest.fixture
def fake_helm(tmp_path, monkeypatch):
    """A helm stand-in: `status` reports no release, anything else sleeps (a --wait)."""
    import contextlib
    import stat

    from app.services import kube, tools

    script = tmp_path / "helm"
    script.write_text('#!/bin/sh\n[ "$1" = status ] && exit 1\nexec sleep 30\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(tools, "ensure_helm", lambda: str(script))
    monkeypatch.setattr(kube, "kubeconfig", lambda r, e: contextlib.nullcontext("kc"))
    monkeypatch.setattr(kube, "WATCH_POLL_S", 0.05)
    monkeypatch.setattr(kube, "UNSCHEDULABLE_GRACE_S", 0.2)
    return kube


def test_helm_wait_stops_early_when_pods_cannot_fit(fake_helm, monkeypatch):
    import time

    from app.core.errors import AppError

    kube = fake_helm
    monkeypatch.setattr(kube, "unschedulable_pod", lambda *a: "op-1: 1 Too many pods")
    args = ["upgrade", "--install", "kuberay-operator", "c", "--namespace", "kuberay", "--wait"]
    t0 = time.monotonic()
    with pytest.raises(AppError) as e:
        kube.helm("us-east-1", "eks", args)
    assert time.monotonic() - t0 < 10  # not the 30 s "wait"
    assert e.value.code == "helm.pods_unschedulable"
    assert e.value.detail == "op-1: 1 Too many pods"


def test_helm_wait_ignores_a_transient_scheduling_problem(fake_helm, monkeypatch):
    kube = fake_helm
    seen = iter(["op-1: 1 Too many pods"])
    monkeypatch.setattr(kube, "unschedulable_pod", lambda *a: next(seen, None))
    from app.services import tools

    with open(tools.ensure_helm(), "w") as f:  # this helm finishes after a few polls
        f.write('#!/bin/sh\n[ "$1" = status ] && exit 1\nsleep 0.5\necho deployed\n')
    args = ["upgrade", "--install", "kuberay-operator", "c", "--namespace", "kuberay", "--wait"]
    assert kube.helm("us-east-1", "eks", args).strip() == "deployed"


def test_k8s_forget_drops_a_same_name_predecessors_client():
    from app.core import k8s

    made = []
    k8s.set_factory(lambda r, n: made.append(n) or object())
    first = k8s.api_client("us-east-1", "eks")
    assert k8s.api_client("us-east-1", "eks") is first  # cached
    k8s.forget("us-east-1", "eks")
    assert k8s.api_client("us-east-1", "eks") is not first
    assert made == ["eks", "eks"]

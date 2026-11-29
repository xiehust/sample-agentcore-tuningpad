"""Pinned HyperPod quick-setup templates: integrity, URL rewrite, publish, stack create."""

import re
import shutil
from types import SimpleNamespace

import pytest
import yaml
from botocore.exceptions import ClientError

from app.core.db import session_scope
from app.core.errors import AppError
from app.models import Cluster
from app.pipelines import cluster as pc
from app.services import hyperpod_setup as hp_setup
from app.services import project as proj
from tests.conftest import StubClient

BUCKET = "tuningpad-111122223333-us-east-1"
NESTED = re.compile(r"/templates/([a-z0-9-]+\.yaml)")


@pytest.fixture(autouse=True)
def _fresh_pin():
    cached = hp_setup.pin  # tests may monkeypatch `pin`; clear the real cache
    cached.cache_clear()
    yield
    cached.cache_clear()


def test_pin_is_full_commits_and_every_nested_template_is_vendored():
    p = hp_setup.pin()
    assert re.fullmatch(r"[0-9a-f]{40}", p["commit"])
    assert re.fullmatch(r"[0-9a-f]{40}", p["lifecycle_commit"])
    referenced = {m for data in p["content"].values() for m in NESTED.findall(data.decode())}
    assert referenced <= set(p["content"]), referenced - set(p["content"])


def test_render_points_nested_stacks_and_lifecycle_at_the_pin():
    p = hp_setup.pin()
    out = hp_setup.render(BUCKET)
    assert set(out) == set(p["content"])
    ours = f"https://{BUCKET}.s3.${{AWS::Region}}.amazonaws.com/{p['prefix']}/templates/"
    for name, body in out.items():
        text = body.decode()
        assert f"{hp_setup.OFFICIAL_HOST}.amazonaws.com/templates/" not in text, name
        assert "awsome-distributed-training/tree/main/" not in text, name
        assert "awsome-distributed-training/refs/heads/main/" not in text, name
        # every official nested URL now points at the pinned prefix
        assert text.count(ours) == p["content"][name].decode().count(hp_setup.OFFICIAL_TEMPLATES)
        yaml.safe_load(text)  # still valid YAML
    lcs = out["lifecycle-script-template.yaml"].decode()
    assert f"awsome-distributed-training/tree/{p['lifecycle_commit']}/" in lcs
    # Lambda code zips still come from the official regional bucket
    main = yaml.safe_load(out[p["main"]])
    bucket_param = main["Resources"]["HelmChartStack"]["Properties"]["Parameters"]
    assert bucket_param["CustomResourceS3Bucket"]["Fn::If"][2] == {
        "Fn::Sub": "aws-sagemaker-hyperpod-cluster-setup-${AWS::Region}-${Stage}"
    }


def test_modified_vendored_template_is_rejected(tmp_path, monkeypatch):
    copy = tmp_path / "hyperpod_setup"
    shutil.copytree(hp_setup.ASSETS, copy)
    (copy / "eks-template.yaml").write_text("tampered: true\n")
    monkeypatch.setattr(hp_setup, "ASSETS", copy)
    with pytest.raises(AppError) as e:
        hp_setup.pin()
    assert e.value.code == "cluster.setup_pin_invalid"


def test_patch_anchor_moved_upstream_fails_loudly(monkeypatch):
    p = hp_setup.pin()
    content = dict(p["content"])
    name = "lifecycle-script-template.yaml"
    content[name] = content[name].replace(b"/tree/main/", b"/tree/master/")
    monkeypatch.setattr(hp_setup, "pin", lambda: {**p, "content": content})
    with pytest.raises(AppError) as e:
        hp_setup.render(BUCKET)
    assert e.value.code == "cluster.setup_pin_invalid"
    assert name in e.value.message


def test_publish_uploads_every_template_under_the_prefix(stub_aws):
    s3 = StubClient(put_object={})
    stub_aws({"s3": s3})
    url = hp_setup.publish("us-east-1", BUCKET)
    prefix = hp_setup.pin()["prefix"]
    assert url == (
        f"https://{BUCKET}.s3.us-east-1.amazonaws.com/{prefix}/templates/"
        "main-stack-eks-based-template.yaml"
    )
    keys = {kw["Key"] for _, kw in s3.calls}
    assert keys == {f"{prefix}/templates/{n}" for n in hp_setup.pin()["content"]}
    assert {kw["Bucket"] for _, kw in s3.calls} == {BUCKET}


def test_stack_stage_creates_from_the_pinned_template(stub_aws):
    proj.save_region("us-east-1", {"status": "ready", "bucket": BUCKET})
    with session_scope() as s:
        s.add(
            Cluster(
                id="cl-1",
                name="dev",
                region="us-east-1",
                source="create",
                status="creating",
                params={"az_ids": ["use1-az4"]},
            )
        )
    created = []

    def describe_stacks(**_):
        if not created:
            err = {"Error": {"Code": "ValidationError", "Message": "Stack dev does not exist"}}
            raise ClientError(err, "DescribeStacks")
        return {
            "Stacks": [
                {
                    "StackId": "arn:stack",
                    "StackStatus": "CREATE_COMPLETE",
                    "Outputs": [
                        {"OutputKey": "OutputHyperPodClusterName", "OutputValue": "tp-dev"},
                        {"OutputKey": "OutputEKSClusterName", "OutputValue": "tp-dev-eks"},
                    ],
                }
            ]
        }

    cfn = StubClient(
        describe_stacks=describe_stacks,
        create_stack=lambda **kw: created.append(kw) or {"StackId": "arn:stack"},
        list_stack_resources={"StackResourceSummaries": []},
    )
    stub_aws({"cloudformation": cfn, "s3": StubClient(put_object={})})
    logs = []
    ctx = SimpleNamespace(
        target_id="cl-1",
        log=logs.append,
        detail=lambda _t: None,
        wait_until=lambda probe, **_: probe(),
    )
    pc.stage_stack(ctx)
    assert created[0]["TemplateURL"] == hp_setup.main_url("us-east-1", BUCKET)
    assert any(hp_setup.pin()["commit"][:12] in line for line in logs)

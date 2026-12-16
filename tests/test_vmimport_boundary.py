"""With an IAM user's key, the VM Import role harvester-cloud creates is capped by a permissions boundary
(docs/aws-identity.md). With SSO keys nothing changes."""

import dataclasses
import io
import json
from pathlib import Path

import pytest

from ep_studio.config import load_settings
from ep_studio.engine import BOUNDARY_FILES, VMIMPORT_MODULE, Engine, StudioError
from ep_studio.lab import REGIONS

STATIC = Path(__file__).parent.parent / "src/ep_studio/static"


def _module(tmp_path, main_tf='resource "aws_iam_role" "vmimport" {\n}\n'):
    module = tmp_path / VMIMPORT_MODULE
    module.mkdir(parents=True)
    (module / "main.tf").write_text(main_tf)
    return module


IAM_USER_KEY = {"AWS_ACCESS_KEY_ID": "AKIAFAKE", "AWS_SECRET_ACCESS_KEY": "secret"}
SSO_KEYS = {"AWS_ACCESS_KEY_ID": "ASIAFAKE", "AWS_SECRET_ACCESS_KEY": "secret", "AWS_SESSION_TOKEN": "token"}


def _write(settings, workdir, env=IAM_USER_KEY):
    log = io.StringIO()
    Engine._write_vmimport_boundary(type("E", (), {"settings": settings})(), workdir, env, log)
    return log.getvalue()


def test_the_role_gets_the_boundary(settings, tmp_path):
    module = _module(tmp_path)
    log = _write(settings, tmp_path)
    override = (module / "ep_studio_boundary_override.tf").read_text()
    assert 'resource "aws_iam_role" "vmimport"' in override
    assert "policy/ep-studio-vmimport-boundary" in override and "aws_caller_identity.ep_studio.account_id" in override
    assert 'data "aws_caller_identity" "ep_studio"' in (module / "ep_studio_boundary.tf").read_text()
    assert "permissions boundary ep-studio-vmimport-boundary" in log


def test_without_a_boundary_the_files_go_away(settings, tmp_path):
    module = _module(tmp_path)
    _write(settings, tmp_path)
    _write(dataclasses.replace(settings, vmimport_boundary=""), tmp_path)
    assert not any((module / name).exists() for name in BOUNDARY_FILES)
    assert load_settings({"EP_STUDIO_VMIMPORT_BOUNDARY": ""}).vmimport_boundary == ""
    assert load_settings({}).vmimport_boundary == "ep-studio-vmimport-boundary"


def test_sso_keys_change_nothing(settings, tmp_path):
    """The boundary guards a key that does not expire. SSO keys expire within hours and can create roles anyway:
    with them the role is created as harvester-cloud does, and no boundary policy is needed."""
    module = _module(tmp_path)
    _write(settings, tmp_path)
    assert _write(settings, tmp_path, env=SSO_KEYS) == ""
    assert not any((module / name).exists() for name in BOUNDARY_FILES)


def test_sso_keys_need_no_boundary_policy(settings, tfvars, monkeypatch):
    with Engine(settings) as e:
        e.set_aws_credentials("ASIAFAKEFAKEFAKE", "fake-secret-value", "token")
        dep_id = e.create_deployment(tfvars("lab1"))
        assert e.apply(dep_id) == "active"
        assert "permissions boundary" not in e.log(dep_id)


def test_a_harvester_cloud_without_the_role_is_refused(settings, tmp_path):
    _module(tmp_path, main_tf="# the role moved elsewhere\n")
    with pytest.raises(StudioError, match="harvester-cloud changed"):
        _write(settings, tmp_path)


def test_an_apply_writes_it_and_explains_a_missing_boundary_policy(engine, tfvars, monkeypatch):
    dep_id = engine.create_deployment(tfvars("lab1"))
    monkeypatch.setenv("FAKE_TF_FAIL_APPLY", "boundary")
    assert engine.apply(dep_id) == "failed"
    dep = engine.get(dep_id)
    assert "ep-studio-vmimport-boundary does not exist in your AWS account" in dep["last_error"]
    assert "permissions boundary ep-studio-vmimport-boundary" in engine.log(dep_id)
    monkeypatch.delenv("FAKE_TF_FAIL_APPLY")
    assert engine.apply(dep_id) == "active"


def test_the_policies_keep_the_key_minimal():
    """The key's policy: only the Studio's regions, only harvester-cloud's instance types and names, roles only
    with the boundary, never another role; the boundary: only what VM Import needs."""
    policy = json.loads((STATIC / "ep-studio-key-policy.json").read_text())
    by_sid = {st["Sid"]: st for st in policy["Statement"]}
    for st in policy["Statement"]:
        actions = [st["Action"]] if isinstance(st["Action"], str) else st["Action"]
        if any(a.startswith("ec2:") for a in actions):
            assert sorted(st["Condition"]["StringEquals"]["aws:RequestedRegion"]) == sorted(REGIONS), st["Sid"]
    launch = by_sid["LaunchOnlyHarvesterInstanceTypes"]["Condition"]["StringEquals"]
    assert all(t.startswith("m8i.") for t in launch["ec2:InstanceType"]) and launch["aws:RequestTag/Workload"] == "harvester"
    create_role = by_sid["VmImportRoleOnlyWithBoundary"]
    assert "iam:CreateRole" in create_role["Action"] and "iam:PutRolePolicy" in create_role["Action"]
    assert create_role["Condition"]["StringEquals"]["iam:PermissionsBoundary"].endswith(
        ":policy/" + load_settings({}).vmimport_boundary)
    other_iam = {a for st in policy["Statement"] if st["Sid"] != "VmImportRoleOnlyWithBoundary" and st["Effect"] == "Allow"
                 for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"]) if a.startswith("iam:")}
    assert not other_iam & {"iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:CreatePolicyVersion",
                            "iam:DeleteRolePermissionsBoundary", "iam:UpdateAssumeRolePolicy"}
    assert by_sid["NeverBecomeAnotherRole"]["Effect"] == "Deny" and "sts:AssumeRole" in by_sid["NeverBecomeAnotherRole"]["Action"]
    assert len(json.dumps(policy, separators=(",", ":"))) < 6144  # AWS limit for a managed policy

    boundary = json.loads((STATIC / "ep-studio-vmimport-boundary.json").read_text())
    actions = {a for st in boundary["Statement"] for a in st["Action"]}
    assert not any(a.startswith(("iam:", "sts:")) or a.endswith("*") and not a.startswith(("ec2:Describe", "s3:Get")) for a in actions)
    assert {r for st in boundary["Statement"] for r in ([st["Resource"]] if isinstance(st["Resource"], str) else st["Resource"])
            if r.startswith("arn:aws:s3")} == {"arn:aws:s3:::opensuse-vhd-*", "arn:aws:s3:::opensuse-vhd-*/*"}

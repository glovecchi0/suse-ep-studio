import subprocess
import sys
from datetime import UTC, timedelta

import pytest

from ep_studio.engine import Engine, StudioError
from ep_studio.storage import S3Storage, make_storage


def _all_storage_bytes(settings) -> bytes:
    storage = make_storage(settings)
    if isinstance(storage, S3Storage):
        pages = storage.client.get_paginator("list_objects_v2").paginate(Bucket=storage.bucket, Prefix=storage.prefix)
        keys = [obj["Key"] for page in pages for obj in page.get("Contents", [])]
        return b"".join(storage.client.get_object(Bucket=storage.bucket, Key=k)["Body"].read() for k in keys)
    return b"".join(p.read_bytes() for p in settings.storage_dir.rglob("*") if p.is_file())


def test_deploy_then_destroy_from_saved_workdir(engine, settings, tfvars):
    dep_id = engine.create_deployment(tfvars("lab1"))
    assert engine.apply(dep_id) == "active"

    dep = engine.get(dep_id)
    assert dep["status"] == "active"
    assert dep["lock_pid"] is None
    # Plaintext workdir is gone, only the encrypted archive remains.
    assert not (settings.runs_dir / dep_id).exists()
    assert dep["archive_key"] and engine.storage.exists(dep["archive_key"])
    raw = _all_storage_bytes(settings)
    for secret in (b"FAKE KEY", b"fake-secret-value", b"super-secret", b"Apply complete"):
        assert secret not in raw

    # Outputs and kubeconfig come back from the encrypted store.
    outputs = engine.outputs(dep_id)
    assert outputs["harvester_url"]["value"] == "https://lab1.1.2.3.4.sslip.io"
    assert b"clusters: [lab1]" in engine.kubeconfig(dep_id)

    # Destroy rebuilds the workdir from the archive: the fake terraform fails if the .pem is missing.
    assert engine.destroy(dep_id) == "destroyed"
    dep = engine.get(dep_id)
    assert dep["archive_key"] is None
    assert not engine.storage.exists(f"local/{dep_id}/workdir.tar.gz.enc")
    assert not engine.storage.exists(f"local/{dep_id}/terraform.tfvars.enc")
    assert "Destroy complete!" in engine.log(dep_id)
    assert engine.list() == []
    assert len(engine.list(include_destroyed=True)) == 1


def test_archive_excludes_provider_cache_and_docs(engine, tfvars):
    dep_id = engine.create_deployment(tfvars())
    engine.apply(dep_id)
    with engine._read_archive(engine.get(dep_id)) as tar:
        names = tar.getnames()
    assert any(n.endswith("projects/aws/terraform.tfstate") for n in names)
    assert any(n.endswith("projects/aws/lab1-ssh_private_key.pem") for n in names)
    assert any(n.endswith("modules/aws/ec2/main.tf") for n in names)
    assert any(n.endswith(".terraform.lock.hcl") for n in names)
    assert not any("/.terraform/" in n or n.endswith("/.terraform") for n in names)
    assert not any("docs/" in n for n in names)


def test_failed_apply_keeps_partial_state_and_can_be_destroyed(engine, tfvars, monkeypatch):
    dep_id = engine.create_deployment(tfvars())
    monkeypatch.setenv("FAKE_TF_FAIL_APPLY", "1")
    assert engine.apply(dep_id) == "failed"
    dep = engine.get(dep_id)
    assert dep["status"] == "failed"
    assert "exited with code 1" in dep["last_error"]
    assert dep["archive_key"]  # partial resources exist in AWS: state must be kept
    monkeypatch.delenv("FAKE_TF_FAIL_APPLY")
    assert engine.destroy(dep_id) == "destroyed"


def test_failed_apply_can_be_retried(engine, tfvars, monkeypatch):
    dep_id = engine.create_deployment(tfvars())
    monkeypatch.setenv("FAKE_TF_FAIL_APPLY", "1")
    engine.apply(dep_id)
    monkeypatch.delenv("FAKE_TF_FAIL_APPLY")
    assert engine.apply(dep_id) == "active"
    assert [r["status"] for r in engine.runs(dep_id)] == ["failed", "succeeded"]


def test_failed_destroy_keeps_archive_and_can_be_retried(engine, tfvars, monkeypatch):
    dep_id = engine.create_deployment(tfvars())
    engine.apply(dep_id)
    monkeypatch.setenv("FAKE_TF_FAIL_DESTROY", "1")
    assert engine.destroy(dep_id) == "destroy_failed"
    assert engine.storage.exists(engine.get(dep_id)["archive_key"])
    monkeypatch.delenv("FAKE_TF_FAIL_DESTROY")
    assert engine.destroy(dep_id) == "destroyed"


def test_destroy_of_never_applied_deployment(engine, tfvars):
    dep_id = engine.create_deployment(tfvars())
    assert engine.destroy(dep_id) == "destroyed"


def test_operation_refused_while_locked(engine, tfvars):
    dep_id = engine.create_deployment(tfvars())
    assert engine.db.try_lock(dep_id, 999999)
    with pytest.raises(StudioError, match="busy"):
        engine.apply(dep_id)


def test_recover_saves_workdir_of_dead_process(engine, settings, tfvars):
    dep_id = engine.create_deployment(tfvars())
    engine.apply(dep_id)
    # Simulate a process that crashed mid-destroy: workdir restored on disk, lock held by a dead pid.
    engine._restore_workdir(engine.get(dep_id), settings.runs_dir / dep_id)
    (settings.runs_dir / dep_id / "projects/aws/terraform.tfstate").write_text('{"resources": ["changed"]}')
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    engine.db.try_lock(dep_id, dead.pid)
    engine.db.update_deployment(dep_id, status="destroying")

    actions = engine.recover()
    assert any("saved leftover workdir" in a for a in actions)
    dep = engine.get(dep_id)
    assert dep["status"] == "interrupted" and dep["lock_pid"] is None
    assert not (settings.runs_dir / dep_id).exists()
    with engine._read_archive(dep) as tar:
        state = next(m for m in tar.getmembers() if m.name.endswith("terraform.tfstate"))
        assert b"changed" in tar.extractfile(state).read()
    assert engine.destroy(dep_id) == "destroyed"


def test_tfvars_with_external_ssh_key_is_rejected(engine, tfvars):
    bad = tfvars().replace("ssh_private_key_path = null", 'ssh_private_key_path = "/home/me/.ssh/id_rsa"')
    with pytest.raises(StudioError, match="ssh_private_key_path must be null"):
        engine.create_deployment(bad)


def test_same_prefix_and_region_is_rejected(engine, tfvars):
    engine.create_deployment(tfvars("lab1"))
    with pytest.raises(StudioError, match="already uses prefix"):
        engine.create_deployment(tfvars("lab1"))
    engine.create_deployment(tfvars("lab2"))


def test_temporary_credentials_require_session_token(settings):
    with Engine(settings) as e:
        with pytest.raises(StudioError, match="session token"):
            e.set_aws_credentials("ASIAFAKEFAKEFAKE", "secret")
        e.set_aws_credentials("ASIAFAKEFAKEFAKE", "secret", "token")


def test_credentials_kind(settings):
    with Engine(settings) as e:
        assert e.aws_credentials_kind() is None
        e.set_aws_credentials("ASIAFAKEFAKEFAKE", "secret", "token")
        assert e.aws_credentials_kind() == "temporary"
        e.set_aws_credentials("AKIAFAKEFAKEFAKE", "secret")
        assert e.aws_credentials_kind() == "long-lived"


def test_missing_credentials(settings, tfvars):
    with Engine(settings) as e, pytest.raises(StudioError, match="no AWS credentials"):
        e.create_deployment(tfvars())


def test_users_are_isolated(engine, settings, tfvars):
    dep_id = engine.create_deployment(tfvars())
    engine.db.conn.execute("INSERT INTO users (id, name, created_at) VALUES ('bob', 'Bob', 'now')")
    with Engine(settings, user_id="bob") as bob:
        assert bob.list() == []
        with pytest.raises(StudioError, match="not found"):
            bob.destroy(dep_id)


# --- AWS credentials check before Terraform (pre-flight) --------------------


def test_credentials_check_states(settings, fake_sts, monkeypatch):
    e = Engine(fake_sts)
    try:
        assert e.check_aws_credentials()[0] == "missing"
        e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
        assert e.check_aws_credentials() == ("valid", "arn:aws:sts::123456789012:assumed-role/lab/user@example.com")
        monkeypatch.setenv("FAKE_AWS_REJECT", "1")
        state, message = e.check_aws_credentials()
        assert state == "rejected" and "ExpiredToken" in message
    finally:
        e.close()
    # Check disabled (tests, demo mode): never calls AWS.
    off = Engine(settings)
    try:
        assert off.check_aws_credentials()[0] == "unchecked"
    finally:
        off.close()


def test_expired_credentials_stop_apply_and_destroy_before_terraform(fake_sts, tfvars, monkeypatch):
    e = Engine(fake_sts)
    try:
        e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
        dep_id = e.create_deployment(tfvars("lab1"))
        assert e.apply(dep_id) == "active"
        runs_before = len(e.runs(dep_id))

        monkeypatch.setenv("FAKE_AWS_REJECT", "1")
        for operation in (e.destroy, e.apply):
            with pytest.raises(StudioError, match="credentials rejected, probably expired"):
                operation(dep_id)
            dep = e.get(dep_id)
            # Nothing ran and nothing changed: same status, same archive, no new run, lock free.
            assert dep["status"] == "active" and dep["lock_pid"] is None
            assert e.storage.exists(dep["archive_key"])
            assert len(e.runs(dep_id)) == runs_before
            assert "ExpiredToken" in dep["last_error"]

        # Fresh credentials: the destroy works and the error is cleared.
        monkeypatch.delenv("FAKE_AWS_REJECT")
        assert e.destroy(dep_id) == "destroyed"
        assert e.get(dep_id)["last_error"] is None
    finally:
        e.close()


# --- TTL / auto-destroy -------------------------------------------------------


def _expire(engine, dep_id):
    engine.db.update_deployment(dep_id, expires_at="2020-01-01T00:00:00+00:00")


def test_new_deployment_gets_ttl_and_old_databases_are_migrated(engine, settings, tfvars):
    from datetime import datetime

    dep_id = engine.create_deployment(tfvars("lab1"))
    left = datetime.fromisoformat(engine.get(dep_id)["expires_at"]) - datetime.now(UTC)
    assert timedelta(hours=23, minutes=59) < left <= timedelta(hours=24)
    custom = engine.create_deployment(tfvars("lab2"), ttl_value="3d")
    left = datetime.fromisoformat(engine.get(custom)["expires_at"]) - datetime.now(UTC)
    assert timedelta(days=2, hours=23) < left <= timedelta(days=3)
    with pytest.raises(StudioError, match="invalid TTL"):
        engine.create_deployment(tfvars("lab3"), ttl_value="forever")

    # A database from before the TTL existed: the column is added, existing labs get no TTL.
    engine.db.conn.execute("ALTER TABLE deployments DROP COLUMN expires_at")
    Engine.init_home(settings)  # the Studio's start-up (on Postgres the only place the schema is updated)
    with Engine(settings) as e:
        assert all(r["expires_at"] is None for r in e.list())


def test_extend(engine, tfvars):
    dep_id = engine.create_deployment(tfvars("lab1"))
    before = engine.get(dep_id)["expires_at"]
    after = engine.extend(dep_id, "8h")
    assert after > before and engine.get(dep_id)["expires_at"] == after
    with pytest.raises(StudioError, match="invalid TTL"):
        engine.extend(dep_id, "nope")
    engine.destroy(dep_id)  # never applied: instant
    with pytest.raises(StudioError, match="destroyed"):
        engine.extend(dep_id, "8h")


def test_reap_destroys_only_expired_labs(engine, tfvars, monkeypatch):
    keep = engine.create_deployment(tfvars("keep"))
    gone = engine.create_deployment(tfvars("gone"))
    never_applied = engine.create_deployment(tfvars("pending"))
    broken = engine.create_deployment(tfvars("broken"))
    for dep_id in (keep, gone, broken):
        assert engine.apply(dep_id) == "active"
    monkeypatch.setenv("FAKE_TF_FAIL_DESTROY", "1")
    assert engine.destroy(broken) == "destroy_failed"
    monkeypatch.delenv("FAKE_TF_FAIL_DESTROY")
    for dep_id in (gone, never_applied, broken):
        _expire(engine, dep_id)

    started = []
    messages = engine.reap(lambda dep_id: started.append((dep_id, engine.destroy(dep_id))))
    # Expired active and pending labs are destroyed; destroy_failed is left to a human; the others are untouched.
    assert sorted(started) == sorted([(gone, "destroyed"), (never_applied, "destroyed")])
    assert len(messages) == 2 and all("TTL expired" in m for m in messages)
    assert engine.get(keep)["status"] == "active"
    assert engine.get(broken)["status"] == "destroy_failed"
    assert engine.reap(lambda dep_id: started.append(dep_id)) == []  # nothing left to do


def test_reap_waits_for_valid_credentials(fake_sts, tfvars, monkeypatch):
    with Engine(fake_sts) as e:
        e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
        dep_id = e.create_deployment(tfvars("lab1"))
        assert e.apply(dep_id) == "active"
        _expire(e, dep_id)

        monkeypatch.setenv("FAKE_AWS_REJECT", "1")
        started = []
        messages = e.reap(started.append)
        assert started == [] and "waiting for valid AWS credentials" in messages[0]
        dep = e.get(dep_id)
        assert dep["status"] == "active" and "TTL expired" in dep["last_error"]

        # Fresh credentials: the next reap destroys it.
        monkeypatch.delenv("FAKE_AWS_REJECT")
        e.reap(e.destroy)
        assert e.get(dep_id)["status"] == "destroyed"

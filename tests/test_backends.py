"""The Kubernetes backends: S3Storage (on moto, an in-memory S3), the switch between backends, and
the Terraform environment that must not carry the Studio's own secrets.

The whole suite can also run on a real Postgres and Garage: see docs/testing.md.
"""

import dataclasses

import boto3
import pytest
from moto import mock_aws

from ep_studio import runner
from ep_studio.storage import LocalStorage, S3Storage, make_storage


@pytest.fixture
def s3(monkeypatch):
    # moto needs some credentials in the environment for its own client; the Studio passes its own.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="studio")
        yield client


def test_s3_storage_put_get_delete(s3):
    storage = S3Storage(s3, "studio", prefix="prod/")
    assert not storage.exists("dep1/workdir.tar.enc")
    storage.put("dep1/workdir.tar.enc", b"ciphertext")
    assert storage.exists("dep1/workdir.tar.enc")
    assert storage.get("dep1/workdir.tar.enc") == b"ciphertext"
    # Stored under the prefix, so several Studios (or test runs) can share a bucket.
    assert [o["Key"] for o in s3.list_objects_v2(Bucket="studio")["Contents"]] == ["prod/dep1/workdir.tar.enc"]
    storage.delete("dep1/workdir.tar.enc")
    storage.delete("dep1/workdir.tar.enc")  # deleting twice is fine, as on disk
    assert not storage.exists("dep1/workdir.tar.enc")
    with pytest.raises(FileNotFoundError):
        storage.get("dep1/workdir.tar.enc")


@pytest.mark.parametrize("key", ["", "/abs", "a/../b"])
def test_s3_storage_refuses_bad_keys(s3, key):
    with pytest.raises(ValueError):
        S3Storage(s3, "studio").put(key, b"x")


def test_make_storage_picks_the_backend(settings):
    assert isinstance(make_storage(dataclasses.replace(settings, s3_endpoint=None)), LocalStorage)
    s3_settings = dataclasses.replace(settings, s3_endpoint="http://garage:3900", s3_bucket="studio",
                                      s3_access_key_id="GKtest", s3_secret_access_key="test-secret")
    assert isinstance(make_storage(s3_settings), S3Storage)
    with pytest.raises(ValueError, match="EP_STUDIO_S3_BUCKET"):
        make_storage(dataclasses.replace(s3_settings, s3_bucket=None))


def test_s3_credentials_are_the_studio_ones_not_the_machine_ones(settings, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAMACHINEIDENTITY")
    s3_settings = dataclasses.replace(settings, s3_endpoint="http://garage:3900", s3_bucket="studio",
                                      s3_access_key_id="GKtest", s3_secret_access_key="test-secret")
    creds = make_storage(s3_settings).client._request_signer._credentials
    assert creds.access_key == "GKtest"


def test_terraform_never_sees_the_studio_settings(settings, monkeypatch):
    monkeypatch.setenv("EP_STUDIO_MASTER_KEY", "not-for-terraform")
    monkeypatch.setenv("EP_STUDIO_DATABASE_URL", "postgresql://studio:pw@db/studio")
    monkeypatch.setenv("AWS_PROFILE", "machine")
    env = runner.build_env(settings, {"AWS_ACCESS_KEY_ID": "AKIAUSER"})
    assert not [k for k in env if k.startswith("EP_STUDIO_")]
    assert env["AWS_ACCESS_KEY_ID"] == "AKIAUSER"
    assert "AWS_PROFILE" not in env


def test_demo_always_uses_its_own_sqlite_and_folder(settings):
    from ep_studio.config import demo_settings

    k8s = dataclasses.replace(settings, database_url="postgresql://studio@db/studio", s3_endpoint="http://garage:3900")
    demo = demo_settings(k8s)
    assert demo.database == demo.db_path
    assert isinstance(make_storage(demo), LocalStorage)


def test_the_suite_runs_on_the_backends_asked_for(engine):
    """scripts/test-backends.sh: a typo must not silently run everything on SQLite and a folder."""
    import os

    assert engine.db.postgres == bool(os.environ.get("EP_STUDIO_TEST_DATABASE_URL"))
    assert isinstance(engine.storage, S3Storage) == bool(os.environ.get("EP_STUDIO_TEST_S3_ENDPOINT"))

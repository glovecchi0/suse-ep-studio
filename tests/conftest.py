import dataclasses
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest

from ep_studio.config import FAKE_TERRAFORM, load_settings
from ep_studio.engine import Engine

FAKE_TF = FAKE_TERRAFORM  # shipped with the Studio: the web demo uses it too

TFVARS = """\
prefix = "{prefix}"
region = "eu-west-1"
create_ssh_key_pair = true
ssh_private_key_path = null
ssh_public_key_path = null
harvester_version = "v1.9.0"
"""


# The suite runs on SQLite and a folder. To run it on the Kubernetes backends too, point it at a
# Postgres and an S3 bucket (Garage) made for tests (docs/testing.md): every test gets its own
# Postgres schema and its own key prefix in the bucket, removed when the test ends.
TEST_DATABASE_URL = os.environ.get("EP_STUDIO_TEST_DATABASE_URL")
TEST_S3 = {name: os.environ.get(f"EP_STUDIO_TEST_S3_{name}")
           for name in ("ENDPOINT", "BUCKET", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")}


@pytest.fixture
def backends(monkeypatch):
    """Point EP_STUDIO_DATABASE_URL / EP_STUDIO_S3_* at the test Postgres and Garage, if configured."""
    for var in ("DATABASE_URL", "S3_ENDPOINT", "S3_BUCKET", "S3_REGION", "S3_ACCESS_KEY_ID",
                "S3_SECRET_ACCESS_KEY", "S3_PREFIX"):
        monkeypatch.delenv(f"EP_STUDIO_{var}", raising=False)
    schema = None
    if TEST_DATABASE_URL:
        import psycopg

        schema = f"t_{uuid.uuid4().hex}"
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
            conn.execute(f"CREATE SCHEMA {schema}")
        sep = "&" if "?" in TEST_DATABASE_URL else "?"
        monkeypatch.setenv("EP_STUDIO_DATABASE_URL",
                           f"{TEST_DATABASE_URL}{sep}options={quote(f'-c search_path={schema}')}")
    if TEST_S3["ENDPOINT"]:
        for name, value in TEST_S3.items():
            if value:
                monkeypatch.setenv(f"EP_STUDIO_S3_{name}", value)
        monkeypatch.setenv("EP_STUDIO_S3_PREFIX", f"t-{uuid.uuid4().hex}")
    yield
    if schema:
        import psycopg

        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
def settings(tmp_path, monkeypatch, backends):
    # Fake harvester-cloud checkout with the same layout as upstream.
    src = tmp_path / "harvester-cloud"
    (src / "projects/aws").mkdir(parents=True)
    (src / "projects/aws/main.tf").write_text('module "x" { source = "../../modules/aws/ec2" }\n')
    (src / "modules/aws/ec2").mkdir(parents=True)
    (src / "modules/aws/ec2/main.tf").write_text('# module\nresource "aws_iam_role" "vmimport" {\n}\n')
    (src / "docs").mkdir()
    (src / "docs/big.md").write_text("not copied\n")

    wrapper = tmp_path / "terraform"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_TF}" "$@"\n')
    wrapper.chmod(0o755)

    monkeypatch.setenv("EP_STUDIO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("EP_STUDIO_TERRAFORM_BIN", str(wrapper))
    monkeypatch.setenv("EP_STUDIO_SOURCE", str(src))
    monkeypatch.delenv("EP_STUDIO_MASTER_KEY", raising=False)
    monkeypatch.delenv("FAKE_TF_FAIL_APPLY", raising=False)
    monkeypatch.delenv("FAKE_TF_FAIL_DESTROY", raising=False)
    # Local mode (no login) unless a test asks for the GitHub login (see test_auth.py).
    for var in ("CLIENT_ID", "CLIENT_SECRET", "ORG", "TEAM", "ADMIN_TEAM"):
        monkeypatch.delenv(f"EP_STUDIO_GITHUB_{var}", raising=False)
    monkeypatch.delenv("EP_STUDIO_FAKE_GITHUB", raising=False)
    monkeypatch.delenv("EP_STUDIO_PUBLIC_URL", raising=False)
    # Never the real ~/.ep-studio-dev: tests that need the demo settings get a temporary one.
    monkeypatch.setenv("EP_STUDIO_DEMO_HOME", str(tmp_path / "demo-home"))
    # Never ask the internet for the Studio's public IP: tests use a documentation address.
    monkeypatch.setenv("EP_STUDIO_EGRESS_IP", "198.51.100.7")
    # No STS calls by default: tests that check credentials use the `fake_sts` fixture.
    monkeypatch.setenv("EP_STUDIO_SKIP_CREDS_VERIFY", "1")
    s = load_settings()
    Engine.init_home(s)
    return s


@pytest.fixture
def web_settings(settings):
    """Settings for web tests without GitHub login: a demo (as `studio web` would run it), but keeping the
    temporary home and the fake terraform of `settings`, so tests can look at what was stored."""
    return dataclasses.replace(settings, demo=True)


@pytest.fixture
def engine(settings):
    e = Engine(settings)
    e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
    yield e
    e.close()


@pytest.fixture
def tfvars():
    return lambda prefix="lab1": TFVARS.format(prefix=prefix)


@pytest.fixture
def fake_sts(tmp_path, monkeypatch, settings):
    """Credentials checks ON, with a fake `aws` CLI first in PATH.

    It accepts any credentials, unless FAKE_AWS_REJECT is set (simulates expired SSO keys).
    Returns settings with verify_credentials=True.
    """
    bindir = tmp_path / "fake-aws-bin"
    bindir.mkdir()
    aws = bindir / "aws"
    aws.write_text(
        "#!/bin/sh\n"
        'if [ -n "$FAKE_AWS_REJECT" ]; then\n'
        '  echo "An error occurred (ExpiredToken) when calling the GetCallerIdentity operation: '
        'The security token included in the request is expired" >&2; exit 254\n'
        "fi\n"
        "echo arn:aws:sts::123456789012:assumed-role/lab/user@example.com\n"
    )
    aws.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("EP_STUDIO_SKIP_CREDS_VERIFY")
    # With the checks on, creating a lab also asks AWS whether its names are free (awscheck.py): never
    # from the tests. tests/test_awscheck.py checks that part against moto.
    monkeypatch.setattr("ep_studio.engine.find_name_clashes", lambda creds, prefix, region: [])
    monkeypatch.delenv("FAKE_AWS_REJECT", raising=False)
    return load_settings()

import dataclasses
import os
import sys
from pathlib import Path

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

TFVARS_DO = """\
prefix = "{prefix}"
region = "fra1"
create_ssh_key_pair = true
ssh_private_key_path = null
ssh_public_key_path = null
harvester_version = "v1.9.0"
do_token = "dop_v1_fake_token_123456789"
"""


@pytest.fixture
def settings(tmp_path, monkeypatch):
    # Fake harvester-cloud checkout with the same layout as upstream.
    src = tmp_path / "harvester-cloud"
    (src / "projects/aws").mkdir(parents=True)
    (src / "projects/aws/main.tf").write_text('module "x" { source = "../../modules/aws/ec2" }\n')
    (src / "modules/aws/ec2").mkdir(parents=True)
    (src / "modules/aws/ec2/main.tf").write_text("# module\n")
    (src / "projects/digitalocean").mkdir(parents=True)
    (src / "projects/digitalocean/main.tf").write_text('module "x" { source = "../../modules/digitalocean/droplet" }\n')
    (src / "modules/digitalocean/droplet").mkdir(parents=True)
    (src / "modules/digitalocean/droplet/main.tf").write_text("# module\n")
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
def tfvars_do():
    return lambda prefix="do-lab1": TFVARS_DO.format(prefix=prefix)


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
    monkeypatch.delenv("FAKE_AWS_REJECT", raising=False)
    return load_settings()


@pytest.fixture
def fake_doctl(tmp_path, monkeypatch, settings):
    """DigitalOcean (and AWS) credentials checks ON, with fake `doctl` and `aws` CLIs first in PATH.

    Returns settings with verify_credentials=True.
    """
    bindir = tmp_path / "fake-doctl-bin"
    bindir.mkdir()
    doctl = bindir / "doctl"
    doctl.write_text(
        "#!/bin/sh\n"
        'if [ -n "$FAKE_DO_REJECT" ]; then\n'
        '  echo "Error: Unable to authenticate you" >&2; exit 1\n'
        "fi\n"
        "echo user@example.com\n"
    )
    doctl.chmod(0o755)
    aws = bindir / "aws"
    aws.write_text(
        "#!/bin/sh\n"
        'if [ -n "$FAKE_AWS_REJECT" ]; then\n'
        '  echo "The security token included in the request is expired" >&2; exit 254\n'
        "fi\n"
        "echo arn:aws:sts::123456789012:assumed-role/lab/user@example.com\n"
    )
    aws.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("EP_STUDIO_SKIP_CREDS_VERIFY")
    monkeypatch.delenv("FAKE_DO_REJECT", raising=False)
    monkeypatch.delenv("FAKE_AWS_REJECT", raising=False)
    return load_settings()

import os
import sys
from pathlib import Path

import pytest

from ep_studio.config import load_settings
from ep_studio.engine import Engine

FAKE_TF = Path(__file__).parent / "fake_terraform.py"

TFVARS = """\
prefix = "{prefix}"
region = "eu-west-1"
create_ssh_key_pair = true
ssh_private_key_path = null
ssh_public_key_path = null
harvester_version = "v1.9.0"
"""


@pytest.fixture
def settings(tmp_path, monkeypatch):
    # Fake harvester-cloud checkout with the same layout as upstream.
    src = tmp_path / "harvester-cloud"
    (src / "projects/aws").mkdir(parents=True)
    (src / "projects/aws/main.tf").write_text('module "x" { source = "../../modules/aws/ec2" }\n')
    (src / "modules/aws/ec2").mkdir(parents=True)
    (src / "modules/aws/ec2/main.tf").write_text("# module\n")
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
    # No STS calls by default: tests that check credentials use the `fake_sts` fixture.
    monkeypatch.setenv("EP_STUDIO_SKIP_CREDS_VERIFY", "1")
    s = load_settings()
    Engine.init_home(s)
    return s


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
    monkeypatch.delenv("FAKE_AWS_REJECT", raising=False)
    return load_settings()

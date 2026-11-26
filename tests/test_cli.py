import pytest

from ep_studio.cli import main
from ep_studio.engine import Engine

LONG_TOKEN = "IQoJb3JpZ2luX2Vj" + "x" * 1500  # longer than the 1024-char macOS line limit


def _stored(settings):
    e = Engine(settings)
    try:
        return e._aws_env()
    finally:
        e.close()


@pytest.fixture
def fake_aws(tmp_path, monkeypatch):
    """A fake `aws` CLI on PATH: accepts only the long token."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    aws = bindir / "aws"
    aws.write_text(
        "#!/bin/sh\n"
        f'if [ "$AWS_SESSION_TOKEN" = "{LONG_TOKEN}" ]; then echo arn:aws:sts::123:assumed-role/x/me; exit 0; fi\n'
        'echo "An error occurred (InvalidClientTokenId)" >&2; exit 254\n'
    )
    aws.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")


def test_creds_from_env_keeps_long_session_token(settings, fake_aws, monkeypatch, capsys):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ASIAFAKE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", LONG_TOKEN)
    assert main(["creds", "set", "--from-env"]) == 0
    out = capsys.readouterr().out
    assert "verified: arn:aws:sts::123:assumed-role/x/me" in out
    assert "secret" not in out and LONG_TOKEN not in out
    assert _stored(settings)["AWS_SESSION_TOKEN"] == LONG_TOKEN


def test_rejected_credentials_are_not_saved(settings, fake_aws, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ASIAFAKE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", LONG_TOKEN[:1024])  # truncated
    assert main(["creds", "set", "--from-env"]) == 2
    e = Engine(settings)
    assert e.aws_credentials_info() is None


def test_creds_from_profile(settings, tmp_path, monkeypatch):
    path = tmp_path / "credentials"
    path.write_text(
        "[lab]\naws_access_key_id = ASIAFAKE\naws_secret_access_key = secret\n"
        f"aws_session_token = {LONG_TOKEN}\n"
    )
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(path))
    assert main(["creds", "set", "--profile", "lab", "--no-verify"]) == 0
    assert _stored(settings)["AWS_SESSION_TOKEN"] == LONG_TOKEN
    assert main(["creds", "set", "--profile", "missing", "--no-verify"]) == 2


def test_from_env_without_variables(settings, monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert main(["creds", "set", "--from-env", "--no-verify"]) == 2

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
    with Engine(settings) as e:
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


def test_kubeconfig_naming_convention(settings, tfvars, tmp_path, monkeypatch, capsys):
    e = Engine(settings)
    e.set_aws_credentials("AKIAFAKE", "secret")
    dep_id = e.create_deployment(tfvars("lab1"))
    e.apply(dep_id)
    e.close()
    monkeypatch.chdir(tmp_path)

    # Default: ./<prefix>-kubeconfig.yml
    assert main(["kubeconfig", dep_id]) == 0
    default = tmp_path / "lab1-kubeconfig.yml"
    assert default.exists() and default.stat().st_mode & 0o777 == 0o600
    assert str(default.resolve()) in capsys.readouterr().out

    # Custom names must keep the suffix.
    assert main(["kubeconfig", dep_id, "-o", str(tmp_path / "mine-kubeconfig.yml")]) == 0
    for bad in ("mine.yml", "mine-harvester.yml", "-kubeconfig.yml"):
        assert main(["kubeconfig", dep_id, "-o", str(tmp_path / bad)]) == 2
        assert not (tmp_path / bad).exists()

    # Existing file needs --force.
    assert main(["kubeconfig", dep_id]) == 2
    assert main(["kubeconfig", dep_id, "--force"]) == 0


def test_from_env_without_variables(settings, monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert main(["creds", "set", "--from-env", "--no-verify"]) == 2


def test_creds_status_and_deploy_with_expired_credentials(fake_sts, tfvars, tmp_path, monkeypatch, capsys):
    e = Engine(fake_sts)
    e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
    e.close()

    assert main(["creds", "status"]) == 0
    assert "valid (arn:aws:sts::123456789012:assumed-role/lab/user@example.com)" in capsys.readouterr().out

    monkeypatch.setenv("FAKE_AWS_REJECT", "1")
    assert main(["creds", "status"]) == 1
    out = capsys.readouterr().out
    assert "REJECTED" in out and "studio creds set --from-env" in out

    # deploy stops before creating anything.
    lab = tmp_path / "lab.tfvars"
    lab.write_text(tfvars("lab1"))
    assert main(["deploy", "--tfvars", str(lab)]) == 2
    assert "credentials rejected" in capsys.readouterr().err
    e = Engine(fake_sts)
    assert e.list(include_destroyed=True) == []
    e.close()


def test_ttl_commands(settings, tfvars, tmp_path, capsys):
    with Engine(settings) as e:
        e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
    lab = tmp_path / "lab.tfvars"
    lab.write_text(tfvars("lab1"))
    assert main(["deploy", "--tfvars", str(lab), "--ttl", "8h"]) == 0
    out = capsys.readouterr().out
    dep_id = out.split("Deployment ")[1].split()[0]
    assert "auto-destroy at" in out and "studio extend" in out

    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "EXPIRES IN" in out and ("7h 59m" in out or "8h 0m" in out)

    assert main(["extend", dep_id, "--ttl", "1d"]) == 0
    out = capsys.readouterr().out
    assert "(in 1d 7h" in out or "(in 1d 8h" in out  # 8h left + 1d, give or take a second
    assert main(["extend", dep_id, "--ttl", "forever"]) == 2
    assert "invalid TTL" in capsys.readouterr().err

    assert main(["reap"]) == 0
    assert "No expired labs." in capsys.readouterr().out
    with Engine(settings) as e:
        e.db.update_deployment(dep_id, expires_at="2020-01-01T00:00:00+00:00")
    assert main(["reap"]) == 0
    out = capsys.readouterr().out
    assert f"{dep_id}: TTL expired" in out and f"{dep_id}: destroyed" in out
    assert main(["deploy", "--tfvars", str(lab), "--ttl", "31d"]) == 2
    assert "longer than the maximum" in capsys.readouterr().err


def test_allowed_ips_command(settings, tfvars, capsys):
    e = Engine(settings)
    e.set_aws_credentials("AKIAFAKE", "secret")
    dep_id = e.create_deployment(tfvars("lab1"))
    e.apply(dep_id)
    e.close()
    assert main(["allowed-ips", dep_id, "192.0.2.1", "198.51.100.0/24"]) == 0
    out = capsys.readouterr().out
    assert "Allowed IPs: 192.0.2.1/32, 198.51.100.0/24 (+ this Studio)" in out and "-target=" in out
    assert main(["allowed-ips", dep_id]) == 0  # none: this Studio only
    assert "Allowed IPs: none" in capsys.readouterr().out
    assert main(["allowed-ips", dep_id, "2001:db8::1"]) == 2


def test_temporary_keys_get_a_warning(settings, capsys, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ASIAFAKE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "token")
    assert main(["creds", "set", "--from-env", "--no-verify"]) == 0
    assert "temporary keys" in capsys.readouterr().out
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFAKE")
    monkeypatch.delenv("AWS_SESSION_TOKEN")
    assert main(["creds", "set", "--from-env", "--no-verify"]) == 0
    assert "temporary keys" not in capsys.readouterr().out

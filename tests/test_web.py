import dataclasses
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ep_studio.credentials import parse_credentials_text
from ep_studio.lab import LabError, LabSpec, build_tfvars
from ep_studio.web import create_app

LAB = {"prefix": "lab1", "region": "eu-central-1", "spot_instance": False, "harvester_node_count": 1}


@pytest.fixture
def client(web_settings, monkeypatch):
    monkeypatch.setenv("EP_STUDIO_SKIP_CREDS_VERIFY", "1")
    app = create_app(web_settings)
    with TestClient(app) as c:
        c.app_jobs = app.state.jobs
        yield c


def _with_creds(client):
    r = client.put("/api/credentials", json={"access_key_id": "AKIAFAKE", "secret_access_key": "s"})
    assert r.status_code == 200


def _wait(client):
    client.app_jobs.wait_all()


# --- pure helpers ---------------------------------------------------------


def test_parse_portal_exports_and_credentials_file():
    exports = 'export AWS_ACCESS_KEY_ID="ASIAX"\nexport AWS_SECRET_ACCESS_KEY="sec"\nexport AWS_SESSION_TOKEN="tok/+=="\n'
    assert parse_credentials_text(exports) == {"access_key_id": "ASIAX", "secret_access_key": "sec", "session_token": "tok/+=="}
    block = "[123_Admin]\naws_access_key_id=ASIAY\naws_secret_access_key=sec2\naws_session_token=tok2\n"
    assert parse_credentials_text(block)["access_key_id"] == "ASIAY"
    powershell = '$Env:AWS_ACCESS_KEY_ID="ASIAZ"\n$Env:AWS_SECRET_ACCESS_KEY="s3"\n'
    assert parse_credentials_text(powershell)["access_key_id"] == "ASIAZ"


@pytest.mark.parametrize("prefix", ["ab", "Lab1", "1lab", "lab-", "la--b", "a" * 21, 'x"; rm'])
def test_invalid_prefixes(prefix):
    with pytest.raises(LabError):
        LabSpec(prefix, "eu-central-1", False, 1).validate()


def test_tfvars_has_only_the_4_inputs_plus_generated_secrets():
    text = build_tfvars(LabSpec("lab1", "eu-central-1", True, 3), "Pw1aaaaaaaaaaaaaaaaa", "Tk1aaaaaaaaaaaaaaaaa")
    keys = [line.split("=")[0].strip() for line in text.splitlines()]
    assert keys == ["prefix", "region", "spot_instance", "harvester_node_count", "harvester_password", "harvester_first_node_token"]
    assert "spot_instance              = true" in text


# --- API ------------------------------------------------------------------


def test_credentials_flow(client):
    assert client.get("/api/credentials").json()["configured"] is False
    r = client.put("/api/credentials", json={"text": 'export AWS_ACCESS_KEY_ID="ASIAX"\nexport AWS_SECRET_ACCESS_KEY="s"\nexport AWS_SESSION_TOKEN="t"'})
    assert r.status_code == 200 and r.json()["configured"] is True
    assert "s" not in r.json().values()
    assert client.put("/api/credentials", json={"text": "nothing useful"}).status_code == 400


def test_create_requires_credentials(client):
    r = client.post("/api/deployments", json=LAB)
    assert r.status_code == 400 and "credentials" in r.json()["detail"]


def test_validation_errors(client):
    _with_creds(client)
    r = client.post("/api/deployments", json={**LAB, "prefix": "BAD"})
    assert r.status_code == 400 and "prefix" in r.json()["detail"]
    r = client.post("/api/deployments", json={**LAB, "harvester_node_count": 2})
    assert r.status_code == 400


def test_full_lifecycle_with_log_stream(client):
    _with_creds(client)
    r = client.post("/api/deployments", json={**LAB, "name": "demo"})
    assert r.status_code == 202
    dep_id = r.json()["id"]

    # The stream follows the run to its end.
    with client.stream("GET", f"/api/deployments/{dep_id}/logs/stream") as s:
        body = "".join(s.iter_text())
    assert "event: run" in body
    assert "Apply complete!" in body
    assert 'event: end\ndata: {"run_status": "succeeded", "status": "active"' in body
    _wait(client)

    # The page's timer counts from the run's own times, not from when the page was opened.
    run = client.get(f"/api/deployments/{dep_id}").json()["runs"][0]
    events = {e.split("\n")[0]: json.loads(e.split("data: ", 1)[1]) for e in body.split("\n\n")
              if e.startswith("event: ")}
    assert events["event: run"]["started_at"] == run["started_at"]
    assert events["event: end"]["started_at"] == run["started_at"]
    assert events["event: end"]["finished_at"] == run["finished_at"] is not None

    dep = client.get(f"/api/deployments/{dep_id}").json()
    assert dep["status"] == "active" and dep["name"] == "demo"
    assert dep["outputs"]["harvester_url"] == "https://lab1.1.2.3.4.sslip.io"
    assert dep["outputs"]["harvester_password"] is None  # sensitive outputs are never sent
    assert [r["action"] for r in dep["runs"]] == ["apply"]

    secrets = client.get(f"/api/deployments/{dep_id}/secrets").json()
    assert len(secrets["harvester_password"]) == 20 and secrets["harvester_password"] != "SecretPassword.123"

    kc = client.get(f"/api/deployments/{dep_id}/kubeconfig")
    assert kc.status_code == 200 and b"clusters: [lab1]" in kc.content
    assert 'filename="lab1-kubeconfig.yml"' in kc.headers["content-disposition"]

    assert [d["id"] for d in client.get("/api/deployments").json()] == [dep_id]

    assert client.post(f"/api/deployments/{dep_id}/destroy").status_code == 202
    _wait(client)
    assert client.get(f"/api/deployments/{dep_id}").json()["status"] == "destroyed"
    assert client.get("/api/deployments").json() == []
    assert len(client.get("/api/deployments?all=true").json()) == 1
    assert client.get(f"/api/deployments/{dep_id}/secrets").json() == {}
    assert client.post(f"/api/deployments/{dep_id}/destroy").status_code == 409


def test_two_labs_in_parallel(client):
    _with_creds(client)
    a = client.post("/api/deployments", json={**LAB, "prefix": "lab-a"}).json()["id"]
    b = client.post("/api/deployments", json={**LAB, "prefix": "lab-b"}).json()["id"]
    _wait(client)
    assert {client.get(f"/api/deployments/{x}").json()["status"] for x in (a, b)} == {"active"}
    # Same prefix again is refused while lab-a is live.
    assert client.post("/api/deployments", json={**LAB, "prefix": "lab-a"}).status_code == 409


def test_failed_apply_then_retry(client, monkeypatch):
    _with_creds(client)
    monkeypatch.setenv("FAKE_TF_FAIL_APPLY", "1")
    dep_id = client.post("/api/deployments", json=LAB).json()["id"]
    _wait(client)
    dep = client.get(f"/api/deployments/{dep_id}").json()
    assert dep["status"] == "failed" and "exited with code 1" in dep["last_error"]
    assert "Error: timeout" in client.get(f"/api/deployments/{dep_id}/logs").text
    monkeypatch.delenv("FAKE_TF_FAIL_APPLY")
    assert client.post(f"/api/deployments/{dep_id}/apply").status_code == 202
    _wait(client)
    assert client.get(f"/api/deployments/{dep_id}").json()["status"] == "active"


def test_unknown_deployment(client):
    assert client.get("/api/deployments/hc-nope").status_code == 404
    assert client.get("/api/deployments/hc-nope/logs/stream").status_code == 404


def test_expired_credentials_are_refused_before_terraform(fake_sts, monkeypatch):
    app = create_app(dataclasses.replace(fake_sts, demo=True))  # local UI, but with the STS check on
    with TestClient(app) as client:
        _with_creds(client)
        assert client.get("/api/credentials?check=true").json()["state"] == "valid"
        r = client.post("/api/deployments", json=LAB)
        assert r.status_code == 202
        dep_id = r.json()["id"]
        app.state.jobs.wait_all()

        monkeypatch.setenv("FAKE_AWS_REJECT", "1")
        assert client.get("/api/credentials?check=true").json()["state"] == "rejected"
        r = client.post("/api/deployments", json={**LAB, "prefix": "lab2"})
        assert r.status_code == 400 and "credentials rejected" in r.json()["detail"]
        assert len(client.get("/api/deployments").json()) == 1  # no lab2 created
        for action in ("destroy", "apply"):
            r = client.post(f"/api/deployments/{dep_id}/{action}")
            assert r.status_code == 400 and "credentials rejected" in r.json()["detail"]
        assert client.get(f"/api/deployments/{dep_id}").json()["status"] == "active"


def test_ttl_create_extend_and_reaper(client):
    _with_creds(client)
    assert client.get("/api/options").json()["defaults"]["ttl"] == "24h"
    assert client.post("/api/deployments", json={**LAB, "ttl": "never"}).status_code == 400
    r = client.post("/api/deployments", json={**LAB, "ttl": "8h"})
    dep_id = r.json()["id"]
    _wait(client)
    dep = client.get(f"/api/deployments/{dep_id}").json()
    assert dep["status"] == "active" and dep["expires_at"]

    r = client.post(f"/api/deployments/{dep_id}/extend", json={"ttl": "24h"})
    assert r.status_code == 200 and r.json()["expires_at"] > dep["expires_at"]

    # The reaper leaves it alone until it expires, then destroys it as a normal job.
    reaper = client.app.state.reaper
    assert reaper.run_once() == []
    from ep_studio.engine import Engine
    with Engine(client.app.state.jobs.settings) as e:
        e.db.update_deployment(dep_id, expires_at="2020-01-01T00:00:00+00:00")
    assert "TTL expired" in reaper.run_once()[0]
    _wait(client)
    assert client.get(f"/api/deployments/{dep_id}").json()["status"] == "destroyed"


# --- without GitHub login the web UI is only a demo -------------------------


def test_web_without_login_is_only_a_demo(settings, monkeypatch, tmp_path):
    from ep_studio.config import FAKE_TERRAFORM
    from ep_studio.engine import Engine
    from ep_studio.web import web_settings

    # Never with the real settings: real Terraform and the real data folder.
    with pytest.raises(ValueError, match="demo only"):
        create_app(settings)

    demo = web_settings(settings)
    assert demo.demo and not demo.verify_credentials
    assert demo.home == tmp_path / "demo-home" and demo.home != settings.home
    assert demo.terraform_bin == str(demo.home / "fake-terraform") != settings.terraform_bin
    assert str(FAKE_TERRAFORM) in Path(demo.terraform_bin).read_text()

    # A full lab in the demo: created by the fake terraform, stored in the demo folder only.
    with TestClient(create_app(demo)) as c:
        assert "nothing real is created" in c.get("/instances").text
        _with_creds(c)
        dep_id = c.post("/api/deployments", json=LAB).json()["id"]
        c.app.state.jobs.wait_all()
        assert c.get(f"/api/deployments/{dep_id}").json()["status"] == "active"
    with Engine(settings) as real:
        assert real.list(include_destroyed=True) == []

    # The demo never shares the real data folder; with GitHub login nothing is changed.
    monkeypatch.setenv("EP_STUDIO_DEMO_HOME", str(settings.home))
    with pytest.raises(ValueError, match="its own data folder"):
        web_settings(settings)
    real = dataclasses.replace(settings, github_client_id="id", github_client_secret="secret", github_org="my-org")
    assert web_settings(real) is real

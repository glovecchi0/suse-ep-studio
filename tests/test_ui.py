"""Server-rendered UI: pages render, forms work, actions start the right jobs."""

import dataclasses

import pytest
from fastapi.testclient import TestClient

from ep_studio.web import create_app

PORTAL = 'export AWS_ACCESS_KEY_ID="ASIAX"\nexport AWS_SECRET_ACCESS_KEY="sec"\nexport AWS_SESSION_TOKEN="tok"\n'
FORM = {"prefix": "lab1", "region": "eu-central-1", "harvester_node_count": "1"}


@pytest.fixture
def client(web_settings, monkeypatch):
    monkeypatch.setenv("EP_STUDIO_SKIP_CREDS_VERIFY", "1")
    app = create_app(web_settings)
    with TestClient(app) as c:
        c.jobs = app.state.jobs
        yield c


def _create(client, **extra) -> str:
    client.post("/credentials", data={"text": PORTAL})
    r = client.post("/create", data={**FORM, **extra})
    assert r.status_code == 200 and "data-stream" in r.text, r.text
    dep_id = r.text.split("/instances/")[1].split('"')[0]
    client.jobs.wait_all()
    return dep_id


def test_pages_render(client):
    assert client.get("/", follow_redirects=False).headers["location"] == "/instances"
    for path, text in (("/instances", "No active labs"), ("/create", "Create a Harvester lab"), ("/credentials", "not configured")):
        r = client.get(path)
        assert r.status_code == 200 and text in r.text
    assert "No lab <code>hc-nope</code>" in client.get("/instances/hc-nope").text


def test_credentials_form(client):
    r = client.post("/credentials", data={"text": PORTAL})
    assert "Saved." in r.text and "Key in use for your labs" in r.text
    assert "sec" not in r.text and "tok" not in r.text
    r = client.post("/credentials", data={"text": "hello"})
    assert "No AWS_ACCESS_KEY_ID" in r.text


def test_create_disabled_without_credentials(client):
    assert "add them first" in client.get("/create").text


def test_create_form_validation_keeps_values(client):
    client.post("/credentials", data={"text": PORTAL})
    r = client.post("/create", data={**FORM, "prefix": "Bad_Prefix", "name": "my lab"})
    assert "prefix: 3-20 chars" in r.text
    assert 'value="Bad_Prefix"' in r.text and 'value="my lab"' in r.text


def test_create_follow_and_destroy(client):
    dep_id = _create(client, name="demo", spot_instance="true")

    page = client.get(f"/instances/{dep_id}").text
    assert "demo" in page and ">active<" in page
    assert "https://lab1.1.2.3.4.sslip.io" in page
    assert "Download kubeconfig" in page and "lab1-kubeconfig.yml" in page

    table = client.get("/instances/table").text
    assert dep_id in table and "open ↗" in table

    assert "Node password" in client.get(f"/instances/{dep_id}/secrets").text

    # Destroy needs the id typed in the prompt.
    r = client.post(f"/instances/{dep_id}/destroy", headers={"HX-Prompt": "wrong"})
    assert r.status_code == 422
    r = client.post(f"/instances/{dep_id}/destroy", headers={"HX-Prompt": dep_id})
    assert r.status_code == 204 and r.headers["HX-Redirect"].startswith(f"/instances/{dep_id}?follow=")
    client.jobs.wait_all()
    assert ">destroyed<" in client.get(f"/instances/{dep_id}/summary").text
    assert "Show node password" not in client.get(f"/instances/{dep_id}/summary").text


def test_retry_button_after_failure(client, monkeypatch):
    monkeypatch.setenv("FAKE_TF_FAIL_APPLY", "1")
    dep_id = _create(client)
    summary = client.get(f"/instances/{dep_id}/summary").text
    assert ">failed<" in summary and "Retry apply" in summary
    monkeypatch.delenv("FAKE_TF_FAIL_APPLY")
    assert client.post(f"/instances/{dep_id}/apply").status_code == 204
    client.jobs.wait_all()
    assert ">active<" in client.get(f"/instances/{dep_id}/summary").text


def test_stream_after_waits_for_the_new_run(client):
    dep_id = _create(client)
    first = client.get(f"/api/deployments/{dep_id}").json()["runs"][-1]["id"]
    client.post(f"/instances/{dep_id}/destroy", headers={"HX-Prompt": dep_id})
    with client.stream("GET", f"/api/deployments/{dep_id}/logs/stream?after={first}") as s:
        body = "".join(s.iter_text())
    assert '"action": "destroy"' in body and "Destroy complete!" in body


def test_credentials_badge_and_expired_credentials(fake_sts, monkeypatch):
    app = create_app(dataclasses.replace(fake_sts, demo=True))  # local UI, but with the STS check on
    with TestClient(app) as client:
        client.jobs = app.state.jobs
        # No credentials yet (empty cache): the badge must render, not fail.
        r = client.get("/credentials/badge")
        assert r.status_code == 200 and "no credentials" in r.text
        client.post("/credentials", data={"text": PORTAL})
        assert "credentials valid" in client.get("/credentials/badge").text
        assert "AWS accepts it now" in client.get("/credentials/badge?long=1").text
        assert 'hx-get="/credentials/badge"' in client.get("/instances").text
        dep_id = _create(client)

        monkeypatch.setenv("FAKE_AWS_REJECT", "1")
        # Create: the form shows the error, no lab is created.
        r = client.post("/create", data={**FORM, "prefix": "lab2"})
        assert "credentials rejected" in r.text and "data-stream" not in r.text
        # Destroy: refused with the message, nothing started.
        r = client.post(f"/instances/{dep_id}/destroy", headers={"HX-Prompt": dep_id})
        assert r.status_code == 409 and "credentials rejected" in r.text
        # The badge is re-checked after the failure (cache cleared) and now shows the problem.
        assert "credentials expired" in client.get("/credentials/badge").text
        assert "AWS rejects them" in client.get("/credentials/badge?long=1").text
        assert ">active<" in client.get(f"/instances/{dep_id}/summary").text


def test_ttl_in_pages(client):
    page = client.get("/create").text
    assert 'name="ttl"' in page and "24h (default)" in page
    dep_id = _create(client, ttl="4h")

    table = client.get("/instances/table").text
    assert "Auto-destroy" in table and ("in 3h 59m" in table or "in 4h 0m" in table)
    assert f'hx-post="/instances/{dep_id}/extend"' in table

    summary = client.get(f"/instances/{dep_id}/summary").text
    assert "Auto-destroy in" in summary and "Extend" in summary
    r = client.post(f"/instances/{dep_id}/extend", data={"ttl": "24h"})
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "lab-extended"
    assert "in <strong>1d 3h" in r.text or "in <strong>1d 4h" in r.text  # 4h + 24h, give or take a second

    from ep_studio.engine import Engine
    with Engine(client.jobs.settings) as e:
        e.db.update_deployment(dep_id, expires_at="2020-01-01T00:00:00+00:00")
    summary = client.get(f"/instances/{dep_id}/summary").text
    assert "destroyed automatically within a minute" in summary
    assert "expired</span>" in client.get("/instances/table").text


def test_credentials_page_recommends_a_technical_iam_user(client):
    """Both kinds of key are accepted; the page says which one is saved and why an IAM user is better."""
    page = client.get("/credentials").text
    assert "technical IAM user" in page and "SSO keys" in page and "/static/ep-studio-key-policy.json" in page
    assert "/static/ep-studio-vmimport-boundary.json" in page and "ep-studio-vmimport-boundary" in page
    assert client.get("/static/ep-studio-vmimport-boundary.json").status_code == 200
    r = client.post("/credentials", data={"text": PORTAL})
    assert "Temporary keys" in r.text and "strongly recommended" in r.text
    assert client.get("/api/credentials").json()["kind"] == "temporary"
    r = client.post("/credentials", data={"text": 'export AWS_ACCESS_KEY_ID="AKIAX"\nexport AWS_SECRET_ACCESS_KEY="sec"'})
    assert "IAM user key" in r.text and "Temporary keys" not in r.text
    page = client.get("/credentials").text
    assert "IAM user key" in page and "Replace it" in page and "one key per user" in page
    assert client.get("/api/credentials").json()["kind"] == "long-lived"

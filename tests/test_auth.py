"""GitHub login, sessions and who may see / do what. GitHub is faked: no network."""

import dataclasses
import io
import json
import urllib.error
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from ep_studio import auth, ttl
from ep_studio.auth import AuthError, FakeGitHub, GitHubOAuth
from ep_studio.cli import main
from ep_studio.db import Database
from ep_studio.engine import REAPER_ACTOR, Engine, StudioError
from ep_studio.web import check_listen_address, create_app

LAB = {"prefix": "lab1", "region": "eu-central-1", "spot_instance": False, "harvester_node_count": 1}
CREDS = {"access_key_id": "AKIAFAKE", "secret_access_key": "s"}


@pytest.fixture
def github_settings(settings):
    """Settings with the login on, against the fake GitHub (alice, bob: users; carol: admin; mallory: no team)."""
    return dataclasses.replace(settings, fake_github=True, demo=True)


@pytest.fixture
def client(github_settings):
    app = create_app(github_settings)
    with TestClient(app) as c:
        c.jobs = app.state.jobs
        c.github = app.state.github
        yield c


def login(client, who: str, next_url: str = "/instances"):
    """Do the whole browser dance: /auth/login -> (fake) GitHub -> /auth/callback. Returns the callback response."""
    client.cookies.clear()
    r = client.get("/auth/login", params={"next": next_url}, follow_redirects=False)
    assert r.status_code == 303
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    return client.get("/auth/callback", params={"code": f"fake-code-{who}", "state": state}, follow_redirects=False)


def create_lab(client, prefix="lab1") -> str:
    assert client.put("/api/credentials", json=CREDS).status_code == 200
    r = client.post("/api/deployments", json={**LAB, "prefix": prefix})
    assert r.status_code == 202, r.text
    client.jobs.wait_all()
    return r.json()["id"]


# --- login ------------------------------------------------------------------


def test_every_page_and_endpoint_needs_a_session(client):
    r = client.get("/instances/hc-x?follow=1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Finstances%2Fhc-x%3Ffollow%3D1"
    for path in ("/", "/create", "/credentials", "/docs", "/openapi.json"):
        assert client.get(path, follow_redirects=False).status_code in (303, 307), path
    for path in ("/api/deployments", "/api/credentials", "/api/options", "/api/deployments/x/logs/stream"):
        r = client.get(path)
        assert r.status_code == 401 and r.json()["detail"] == "login required", path
    assert client.post("/api/deployments", json=LAB).status_code == 401
    r = client.post("/instances/hc-x/destroy", headers={"HX-Request": "true"})  # HTMX after the session expired
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"
    # Only the login itself and the static files are public.
    r = client.get("/login")
    assert r.status_code == 200 and "Log in with GitHub" in r.text and "Cloud credentials" not in r.text
    assert client.get("/static/app.js").status_code == 200


def test_login_flow_opens_a_session_and_keeps_no_token(client, github_settings):
    r = login(client, "alice", next_url="/create")
    assert r.status_code == 303 and r.headers["location"] == "/create"
    cookie = client.cookies[auth.SESSION_COOKIE]
    page = client.get("/instances").text
    assert "@alice" in page and "Log out" in page and ">admin<" not in page
    assert client.github.revoked == ["fake-token-1-alice"]  # GitHub token revoked right after the check
    # Only the hash of the cookie is stored.
    db = Database(github_settings.database)
    try:
        rows = db.conn.execute("SELECT * FROM sessions").fetchall()
        user = db.conn.execute("SELECT * FROM users WHERE id = 'gh-1001'").fetchone()
    finally:
        db.close()
    assert len(rows) == 1 and rows[0]["token_hash"] != cookie and cookie not in rows[0]["token_hash"]
    assert user["login"] == "alice"


def test_login_refusals(client):
    # Not in any of the two teams.
    r = login(client, "mallory")
    assert r.status_code == 403 and "@mallory is not a member" in r.text
    assert auth.SESSION_COOKIE not in client.cookies
    # Callback without the state cookie of this browser (forged link, or expired).
    client.cookies.clear()
    r = client.get("/auth/callback", params={"code": "fake-code-alice", "state": "guess"}, follow_redirects=False)
    assert r.status_code == 400 and "try again" in r.text
    # User pressed "Cancel" on GitHub.
    assert client.get("/auth/callback", params={"error": "access_denied"}).status_code == 400
    # After the login, never redirect to another site.
    for evil in ("//evil.example.com", "/\t/evil.example.com", "https://evil.example.com", "/\\evil.example.com"):
        assert login(client, "alice", next_url=evil).headers["location"] == "/instances", evil


def test_logout_and_expiry_end_the_session(client, github_settings):
    login(client, "alice")
    cookie = client.cookies[auth.SESSION_COOKIE]
    assert client.post("/logout", follow_redirects=False).headers["location"] == "/login"
    client.cookies.set(auth.SESSION_COOKIE, cookie)  # an old copy of the cookie is useless after logout
    assert client.get("/api/deployments").status_code == 401

    login(client, "alice")
    assert client.get("/api/deployments").status_code == 200
    db = Database(github_settings.database)
    try:
        db.conn.execute("UPDATE sessions SET expires_at = ?", ((ttl.now() - timedelta(minutes=1)).isoformat(),))
    finally:
        db.close()
    assert client.get("/api/deployments").status_code == 401


def test_cross_site_posts_are_refused(client):
    login(client, "alice")
    r = client.put("/api/credentials", json=CREDS, headers={"Origin": "https://evil.example.com"})
    assert r.status_code == 403 and "cross-site" in r.text
    assert client.post("/logout", headers={"Origin": "https://evil.example.com"}).status_code == 403
    assert client.put("/api/credentials", json=CREDS, headers={"Origin": "http://testserver"}).status_code == 200


def test_cross_site_posts_are_refused_in_local_mode_too(web_settings):
    with TestClient(create_app(web_settings)) as c:
        assert c.post("/api/deployments", json=LAB, headers={"Origin": "https://evil.example.com"}).status_code == 403
        assert c.get("/login", follow_redirects=False).headers["location"] == "/instances"  # nothing to log in to


# --- who sees what ----------------------------------------------------------


def test_users_see_only_their_own_labs_and_credentials(client):
    login(client, "alice")
    dep_id = create_lab(client)

    login(client, "bob")
    assert client.get("/api/credentials").json()["configured"] is False
    assert client.get("/api/deployments").json() == []
    assert client.get("/api/deployments", params={"scope": "all"}).status_code == 403
    for path in ("", "/logs", "/logs/stream", "/secrets", "/kubeconfig"):
        assert client.get(f"/api/deployments/{dep_id}{path}").status_code == 404, path
    for path in ("/destroy", "/apply"):
        assert client.post(f"/api/deployments/{dep_id}{path}").status_code == 404, path
    assert client.post(f"/api/deployments/{dep_id}/extend", json={"ttl": "1h"}).status_code == 404
    assert "No lab" in client.get(f"/instances/{dep_id}").text
    assert client.post(f"/instances/{dep_id}/destroy", headers={"HX-Prompt": dep_id}).status_code == 404
    assert client.get(f"/instances/{dep_id}/secrets").status_code == 404
    assert "all users (admin)" not in client.get("/instances").text
    # The same prefix is free for bob: prefixes are unique per user.
    create_lab(client)

    login(client, "alice")
    assert [d["id"] for d in client.get("/api/deployments").json()] == [dep_id]


def test_admin_only_views_other_users_labs(client):
    login(client, "alice")
    dep_id = create_lab(client)

    r = login(client, "carol")  # admin
    assert r.status_code == 303 and ">admin<" in client.get("/instances").text
    assert client.get("/api/deployments").json() == []  # her own labs by default
    everyone = client.get("/api/deployments", params={"scope": "all"}).json()
    assert [(d["id"], d["owner"]) for d in everyone] == [(dep_id, "alice")]
    table = client.get("/instances/table", params={"everyone": "true"}).text
    assert 'href="https://github.com/alice"' in table and "+24h" not in table
    # She sees the lab, its status and its log...
    assert client.get(f"/api/deployments/{dep_id}").json()["status"] == "active"
    assert client.get(f"/api/deployments/{dep_id}/logs").status_code == 200
    page = client.get(f"/instances/{dep_id}").text
    assert "Admin view, read only" in page and 'href="https://github.com/alice"' in page
    for button in ("Destroy", "Extend", "Retry apply", "Show node password", "Download kubeconfig"):
        assert f">{button}<" not in page, button
    # ...and nothing more: no secrets, no action, from the API or from the pages.
    for path in ("/secrets", "/kubeconfig"):
        r = client.get(f"/api/deployments/{dep_id}{path}")
        assert r.status_code == 403 and "only the owner" in r.json()["detail"], path
    assert client.get(f"/instances/{dep_id}/secrets").status_code == 403
    for path in ("/destroy", "/apply"):
        r = client.post(f"/api/deployments/{dep_id}{path}")
        assert r.status_code == 403 and "ask the owner (@alice)" in r.json()["detail"], path
    assert client.post(f"/api/deployments/{dep_id}/extend", json={"ttl": "1h"}).status_code == 403
    assert client.post(f"/instances/{dep_id}/destroy", headers={"HX-Prompt": dep_id}).status_code == 403
    assert client.post(f"/instances/{dep_id}/apply").status_code == 403
    assert client.post(f"/instances/{dep_id}/extend", data={"ttl": "1h"}).status_code == 403
    assert client.put(f"/api/deployments/{dep_id}/allowed-ips", json={"allowed_ips": ["192.0.2.1"]}).status_code == 403
    assert client.post(f"/instances/{dep_id}/allowed-ips", data={"allowed_ips": "192.0.2.1"}).status_code == 403
    client.jobs.wait_all()
    dep = client.get(f"/api/deployments/{dep_id}").json()
    assert dep["status"] == "active" and [r["action"] for r in dep["runs"]] == ["apply"]

    # The owner still manages it; the run records who started it.
    login(client, "alice")
    assert client.post(f"/api/deployments/{dep_id}/destroy").status_code == 202
    client.jobs.wait_all()
    dep = client.get(f"/api/deployments/{dep_id}").json()
    assert dep["status"] == "destroyed"
    assert [(r["action"], r["started_by"]) for r in dep["runs"]] == [("apply", "alice"), ("destroy", "alice")]


def test_reaper_serves_every_user(settings, tfvars):
    with Engine(settings, user_id="gh-1") as e:
        e.db.upsert_user("gh-1", "Alice", "alice")
        e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
        dep_id = e.create_deployment(tfvars(), ttl_value="1h")
        e.apply(dep_id)
        expired = (ttl.now() - timedelta(minutes=1)).isoformat()
        e.db.update_deployment(dep_id, expires_at=expired)

    started = []

    def destroy(owner, dep):
        started.append((owner, dep))
        with Engine(settings, owner, actor=REAPER_ACTOR) as e:
            e.destroy(dep)

    assert Engine.reap_all(settings, destroy) == [f"{dep_id}: TTL expired ({expired}), destroying"]
    assert started == [("gh-1", dep_id)]
    with Engine(settings, user_id="gh-1") as e:
        assert e.get(dep_id)["status"] == "destroyed"
        assert [r["started_by"] for r in e.runs(dep_id)] == ["gh-1", REAPER_ACTOR]


# --- configuration and CLI --------------------------------------------------


def test_listen_address_and_settings_rules(settings, github_settings):
    assert check_listen_address(settings, "127.0.0.1") is None
    with pytest.raises(StudioError, match="the web UI is a demo for this machine only"):
        check_listen_address(settings, "0.0.0.0")
    with pytest.raises(StudioError, match="localhost only"):
        check_listen_address(github_settings, "0.0.0.0")
    real = dataclasses.replace(settings, github_client_id="id", github_client_secret="secret", github_org="my-org")
    assert "without HTTPS" in check_listen_address(real, "0.0.0.0")
    assert check_listen_address(dataclasses.replace(real, public_url="https://studio.example.com"), "0.0.0.0") is None
    with pytest.raises(ValueError, match="EP_STUDIO_GITHUB_CLIENT_SECRET, EP_STUDIO_GITHUB_ORG"):
        dataclasses.replace(settings, github_client_id="id").check_auth()
    with pytest.raises(ValueError, match="half configured"):
        create_app(dataclasses.replace(settings, github_org="my-org"))
    with pytest.raises(ValueError, match="for the demo"):
        dataclasses.replace(real, fake_github=True).check_auth()


def test_sessions_command(client, capsys):
    login(client, "alice")
    login(client, "carol")
    assert main(["sessions"]) == 0
    out = capsys.readouterr().out
    assert "alice" in out and "carol" in out and "admin" in out
    assert main(["sessions", "--revoke", "alice"]) == 0
    assert "1 session(s) closed" in capsys.readouterr().out
    assert client.get("/api/deployments").status_code == 200  # carol is still in
    assert main(["sessions", "--all"]) == 0
    assert client.get("/api/deployments").status_code == 401


# --- the real GitHub client, against canned responses -----------------------


class _Resp(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(json.dumps(body).encode())
        self.status = status


def test_github_client(monkeypatch):
    calls = []
    replies = {}

    def fake_urlopen(req, timeout):
        calls.append((req.get_method(), req.full_url, dict(req.header_items())))
        status, body = replies[req.full_url]
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "error", {}, io.BytesIO(b"{}"))
        return _Resp(status, body)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    gh = GitHubOAuth("client-id", "client-secret")

    url = gh.authorize_url("st4te", "http://127.0.0.1:8080/auth/callback")
    query = parse_qs(urlsplit(url).query)
    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert query["scope"] == ["read:org"] and query["state"] == ["st4te"] and query["client_id"] == ["client-id"]

    replies["https://github.com/login/oauth/access_token"] = (200, {"access_token": "tok"})
    assert gh.exchange_code("c0de", "http://x/auth/callback") == "tok"
    replies["https://github.com/login/oauth/access_token"] = (200, {"error": "bad_verification_code"})
    with pytest.raises(AuthError, match="bad_verification_code"):
        gh.exchange_code("c0de", "http://x/auth/callback")

    replies["https://api.github.com/user"] = (200, {"id": 42, "login": "octo", "name": None})
    assert gh.get_user("tok") == auth.GitHubUser(42, "octo", "octo")
    assert calls[-1][2]["Authorization"] == "Bearer tok"

    team = "https://api.github.com/orgs/my-org/teams/studio-admins/memberships/octo"
    for status, body, expected in ((200, {"state": "active"}, True), (200, {"state": "pending"}, False),
                                   (404, {}, False)):
        replies[team] = (status, body)
        assert gh.is_team_member("tok", "my-org", "studio-admins", "octo") is expected
    replies[team] = (500, {})
    with pytest.raises(AuthError, match="HTTP 500"):
        gh.is_team_member("tok", "my-org", "studio-admins", "octo")

    replies["https://api.github.com/applications/client-id/token"] = (204, {})
    gh.revoke("tok")
    method, _url, headers = calls[-1]
    assert method == "DELETE" and headers["Authorization"].startswith("Basic ")


def test_fake_github_refuses_unknown_users():
    gh = FakeGitHub()
    with pytest.raises(AuthError):
        gh.exchange_code("fake-code-nobody", "/auth/callback")

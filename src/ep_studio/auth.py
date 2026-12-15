"""Web UI login with GitHub (OAuth App) and who may do what.

How a login works:

1. `/auth/login` sends the browser to GitHub with a random `state` (also kept in a short-lived cookie).
2. GitHub sends the browser back to `/auth/callback` with a one-time `code` and the same `state`.
3. The Studio exchanges the code for a GitHub token, asks who the user is and whether they are in the
   admin team or the users team of the configured organisation, then revokes the token: it is never
   stored, the Studio only needs to know who you are, once.
4. A session is created: a random value in an HttpOnly cookie, its SHA-256 hash in the database,
   valid for SESSION_HOURS. Team membership is checked again only at the next login.

Access rules (`resolve_owner`): a user works only on their own labs and credentials. An admin also
SEES every lab (status, log, owner's GitHub account, to contact them) and nothing more: no destroy,
extend or retry on another user's lab, because that would act in the owner's AWS account with the
owner's credentials. Another user's lab password and kubeconfig stay with the owner too. The only
thing acting on every lab is the TTL reaper, with each owner's own credentials.

Without GitHub settings the Studio runs in local mode: no login, everybody is the `local` user, and
`studio web` refuses to listen on anything but localhost.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from . import ttl
from .config import Settings
from .db import LOCAL_USER_ID, Database
from .engine import StudioError

SESSION_COOKIE = "ep_studio_session"
STATE_COOKIE = "ep_studio_oauth_state"
SESSION_HOURS = 12
STATE_MINUTES = 10
# Enough to read your own team memberships; nothing else on GitHub.
OAUTH_SCOPE = "read:org"
HTTP_TIMEOUT = 10


@dataclass(frozen=True)
class CurrentUser:
    id: str
    login: str
    name: str
    is_admin: bool = False

    @property
    def is_local(self) -> bool:
        return self.id == LOCAL_USER_ID


LOCAL_USER = CurrentUser(LOCAL_USER_ID, "local", "Local user")


class AuthError(Exception):
    """Login refused or GitHub unreachable: the message is shown on the login page."""


class AccessDenied(StudioError):
    """The lab exists and the user may see it, but not do this (an admin asking for another user's secrets)."""


# --- GitHub ---------------------------------------------------------------


@dataclass(frozen=True)
class GitHubUser:
    id: int
    login: str
    name: str


class GitHub(Protocol):
    def authorize_url(self, state: str, redirect_uri: str) -> str: ...
    def exchange_code(self, code: str, redirect_uri: str) -> str: ...
    def get_user(self, token: str) -> GitHubUser: ...
    def is_team_member(self, token: str, org: str, team: str, login: str) -> bool: ...
    def revoke(self, token: str) -> None: ...


class GitHubOAuth:
    """The real github.com, through the standard library (no extra dependency)."""

    WEB = "https://github.com"
    API = "https://api.github.com"

    def __init__(self, client_id: str, client_secret: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret

    def _request(self, method: str, url: str, token: str | None = None, data: dict | None = None,
                 basic: bool = False) -> tuple[int, dict]:
        headers = {"Accept": "application/json", "User-Agent": "suse-ep-studio"}
        if url.startswith(self.API):
            headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if basic:
            pair = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
            headers["Authorization"] = f"Basic {pair}"
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, {}
        except (urllib.error.URLError, TimeoutError) as exc:
            raise AuthError(f"GitHub is not reachable: {exc}") from exc

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        query = urllib.parse.urlencode({"client_id": self.client_id, "redirect_uri": redirect_uri,
                                        "scope": OAUTH_SCOPE, "state": state, "allow_signup": "false"})
        return f"{self.WEB}/login/oauth/authorize?{query}"

    def exchange_code(self, code: str, redirect_uri: str) -> str:
        status, data = self._request("POST", f"{self.WEB}/login/oauth/access_token", data={
            "client_id": self.client_id, "client_secret": self.client_secret, "code": code,
            "redirect_uri": redirect_uri})
        if status != 200 or "access_token" not in data:
            raise AuthError(f"GitHub refused the login ({data.get('error_description') or data.get('error') or status})")
        return data["access_token"]

    def get_user(self, token: str) -> GitHubUser:
        status, data = self._request("GET", f"{self.API}/user", token=token)
        if status != 200:
            raise AuthError(f"could not read your GitHub profile (HTTP {status})")
        return GitHubUser(int(data["id"]), data["login"], data.get("name") or data["login"])

    def is_team_member(self, token: str, org: str, team: str, login: str) -> bool:
        org_q, team_q, login_q = (urllib.parse.quote(v, safe="") for v in (org, team, login))
        status, data = self._request("GET", f"{self.API}/orgs/{org_q}/teams/{team_q}/memberships/{login_q}", token=token)
        if status == 200:
            return data.get("state") == "active"  # "pending" = invited, not accepted yet
        if status in (403, 404):
            return False
        raise AuthError(f"could not check the GitHub team membership (HTTP {status})")

    def revoke(self, token: str) -> None:
        """Best effort: the token is not stored anyway, this also invalidates it on GitHub's side."""
        try:
            self._request("DELETE", f"{self.API}/applications/{self.client_id}/token",
                          data={"access_token": token}, basic=True)
        except AuthError:
            pass


class FakeGitHub:
    """A GitHub stand-in for the demo mode and the tests: no network.

    `users` maps login -> (numeric id, display name, set of teams). The "authorize" page is served by
    the Studio itself (`/auth/fake-github/authorize`) and lets you pick who to log in as.
    """

    DEMO_USERS = {
        "alice": (1001, "Alice (user)", {"studio-users"}),
        "bob": (1002, "Bob (user)", {"studio-users"}),
        "carol": (1003, "Carol (admin)", {"studio-admins"}),
        "mallory": (1004, "Mallory (not in a team)", set()),
    }

    def __init__(self, users: dict[str, tuple[int, str, set[str]]] | None = None, org: str = "demo-org") -> None:
        self.users = dict(self.DEMO_USERS if users is None else users)
        self.org = org
        self.revoked: list[str] = []
        self._issued = 0

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        query = urllib.parse.urlencode({"state": state, "redirect_uri": redirect_uri})
        return f"/auth/fake-github/authorize?{query}"

    def exchange_code(self, code: str, redirect_uri: str) -> str:
        login = code.removeprefix("fake-code-")
        if login not in self.users:
            raise AuthError("GitHub refused the login (bad_verification_code)")
        self._issued += 1
        return f"fake-token-{self._issued}-{login}"  # a new token at every login, like GitHub

    def _login(self, token: str) -> str:
        login = token.removeprefix("fake-token-").partition("-")[2]
        if login not in self.users or token in self.revoked:
            raise AuthError("could not read your GitHub profile (HTTP 401)")
        return login

    def get_user(self, token: str) -> GitHubUser:
        login = self._login(token)
        uid, name, _teams = self.users[login]
        return GitHubUser(uid, login, name)

    def is_team_member(self, token: str, org: str, team: str, login: str) -> bool:
        self._login(token)
        return org == self.org and team in self.users.get(login, (0, "", set()))[2]

    def revoke(self, token: str) -> None:
        self.revoked.append(token)


def make_github(settings: Settings) -> GitHub | None:
    if settings.auth_mode == "fake":
        return FakeGitHub(org=settings.github_org or "demo-org")
    if settings.auth_mode == "github":
        assert settings.github_client_id and settings.github_client_secret
        return GitHubOAuth(settings.github_client_id, settings.github_client_secret)
    return None


# --- login ----------------------------------------------------------------


def github_user_id(gh: GitHubUser) -> str:
    """Users are keyed by GitHub's numeric id: a login can be renamed (and then reused by someone else)."""
    return f"gh-{gh.id}"


def login_with_code(settings: Settings, github: GitHub, code: str, redirect_uri: str) -> CurrentUser:
    """Steps 3 of the login: who is this, and may they come in? Raises AuthError if not."""
    org = settings.github_org or "demo-org"
    token = github.exchange_code(code, redirect_uri)
    try:
        gh = github.get_user(token)
        is_admin = github.is_team_member(token, org, settings.github_admin_team, gh.login)
        allowed = is_admin or github.is_team_member(token, org, settings.github_team, gh.login)
    finally:
        github.revoke(token)
    if not allowed:
        raise AuthError(
            f"@{gh.login} is not a member of the {settings.github_team} or {settings.github_admin_team} team "
            f"of the {org} GitHub organisation. Ask an admin to add you, then log in again."
        )
    return CurrentUser(github_user_id(gh), gh.login, gh.name, is_admin)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(settings: Settings, user: CurrentUser) -> str:
    """Store the user and a new session; returns the cookie value (only its hash is stored)."""
    token = secrets.token_urlsafe(32)
    expires = (ttl.now() + timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")
    db = Database(settings.database)
    try:
        db.upsert_user(user.id, user.name, user.login)
        db.create_session(_hash(token), user.id, user.is_admin, expires)
    finally:
        db.close()
    return token


def session_user(settings: Settings, token: str | None) -> CurrentUser | None:
    if not token:
        return None
    db = Database(settings.database)
    try:
        row = db.get_session(_hash(token))
    finally:
        db.close()
    if row is None:
        return None
    return CurrentUser(row["user_id"], row["login"] or row["user_id"], row["name"], bool(row["is_admin"]))


def end_session(settings: Settings, token: str | None) -> None:
    if not token:
        return
    db = Database(settings.database)
    try:
        db.delete_session(_hash(token))
    finally:
        db.close()


def safe_next(value: str | None) -> str:
    """Where to go after the login: only a path of this site (no open redirect to another one)."""
    # Browsers drop tabs/newlines in URLs ("/\t/evil.com" becomes "//evil.com"): refuse any whitespace.
    if (value and value.startswith("/") and not value.startswith("//") and "\\" not in value
            and value.isprintable() and not any(c.isspace() for c in value)):
        return value
    return "/instances"


# --- access rules ---------------------------------------------------------

VIEW, MANAGE, SECRETS = "view", "manage", "secrets"


def resolve_owner(settings: Settings, user: CurrentUser, deployment_id: str, need: str = VIEW) -> str:
    """The owner of a lab `user` may act on, for `need` (view / manage / secrets).

    A lab of another user is reported as "not found" to non-admins, so they cannot even learn it
    exists. Admins may only VIEW other users' labs: managing them or reading their secrets (lab
    password, kubeconfig) is for the owner alone.
    """
    db = Database(settings.database)
    try:
        owner = db.deployment_owner(deployment_id)
        owner_login = db.user_login(owner) if owner else None
    finally:
        db.close()
    if owner is None or (owner != user.id and not user.is_admin):
        raise StudioError(f"deployment {deployment_id} not found")
    if owner != user.id and need == SECRETS:
        raise AccessDenied("only the owner of a lab can see its Harvester password and kubeconfig")
    if owner != user.id and need == MANAGE:
        raise AccessDenied(f"admins can only view other users' labs: ask the owner (@{owner_login}) to act on it")
    return owner

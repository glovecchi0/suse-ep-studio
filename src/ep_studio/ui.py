"""Server-rendered web UI (Jinja2 templates + HTMX).

Three sections, as agreed:
- Cloud credentials: paste the block from the AWS access portal;
- Instances: list + detail page (outputs, password, kubeconfig, destroy, live log);
- Create: the 4-input form, then the deploy followed live on the same page.

Pages call the Engine directly (same process as the JSON API). Long operations
are started through the shared `Jobs` and followed with the SSE log stream.

Also the login pages (`/login`, `/auth/...`, `/logout`): see auth.py for how the GitHub login works.
Every page works on the logged-in user's labs; admins can also open and manage other users' labs.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import ttl
from .auth import (MANAGE, SECRETS, SESSION_COOKIE, SESSION_HOURS, STATE_COOKIE, STATE_MINUTES, VIEW,
                   AccessDenied, AuthError, FakeGitHub, GitHub, end_session, login_with_code, resolve_owner,
                   safe_next, session_user, start_session)
from .config import Settings
from .credentials import parse_credentials_text, parse_do_token
from .engine import PROVIDER_AWS, PROVIDER_DO, Engine, StudioError
from .lab import (CLUSTER_SIZES, DEFAULT_HARVESTER_VERSION, NODE_COUNTS,
                  PROVIDER_REGIONS, REGIONS, LabError, LabSpec)

RUNNING = ("pending", "applying", "destroying")
# How long the result of the credentials check (shown in the top bar) is reused before asking cloud again.
CREDS_CHECK_CACHE_SECONDS = 300
BADGE = {
    "active": "ok",
    "destroyed": "muted",
    "pending": "busy",
    "applying": "busy",
    "destroying": "busy",
    "failed": "bad",
    "destroy_failed": "bad",
    "interrupted": "bad",
}


def _ago(iso: str | None) -> str:
    """'5 min ago' style for ISO timestamps stored in UTC."""
    if not iso:
        return "-"
    seconds = int((datetime.now(UTC) - datetime.fromisoformat(iso)).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def register_ui(app: FastAPI, settings: Settings, jobs, github: GitHub | None = None) -> None:
    from .web import current_user

    templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
    templates.env.filters["ago"] = _ago
    home = str(settings.home).replace(str(Path.home()), "~", 1)
    demo = settings.demo
    # Appended to /static URLs: changes when app.js or style.css change, so browsers do not keep an old copy.
    static_dir = Path(__file__).parent / "static"
    asset_version = str(int(max(f.stat().st_mtime for f in static_dir.iterdir())))
    templates.env.globals.update(badge=lambda s: BADGE.get(s, "muted"), RUNNING=RUNNING, studio_home=home, demo_mode=demo,
                                 ttl_remaining=ttl.remaining, ttl_soon=ttl.expires_soon, ttl_expired=ttl.is_expired,
                                 ttl_choices=ttl.UI_CHOICES, ttl_default=ttl.DEFAULT_TTL,
                                 asset_version=asset_version, auth_mode=settings.auth_mode)

    @contextmanager
    def _engine(user_id: str, actor: str | None = None) -> Iterator[Engine]:
        e = Engine(settings, user_id, actor=actor)
        try:
            yield e
        finally:
            e.close()

    def own(request: Request):
        """Engine on the logged-in user's own labs and credentials."""
        return _engine(current_user(request).id)

    def lab(request: Request, dep_id: str, need: str = VIEW):
        """Engine on the owner of `dep_id`. Raises StudioError ("not found") or AccessDenied."""
        user = current_user(request)
        return _engine(resolve_owner(settings, user, dep_id, need), actor=user.id)

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        ctx.setdefault("user", getattr(request.state, "user", None))
        return templates.TemplateResponse(request, name, ctx)

    # Last credentials check, per user: {user_id: {"key": updated_at of the credentials, "at", "state", "message"}}.
    creds_cache: dict[str, dict] = {}

    def creds_check(e: Engine, provider: str | None = None) -> tuple[str, str]:
        """Engine.check_credentials, cached for a few minutes."""
        if provider == "digitalocean":
            info = e.do_credentials_info()
            key = f"do:{info['updated_at'] if info else None}"
            cache = creds_cache.setdefault(e.user_id, {})
            if cache.get(f"{provider}_at") and cache.get(f"{provider}_key") == key:
                if time.monotonic() - cache[f"{provider}_at"] < CREDS_CHECK_CACHE_SECONDS:
                    return cache[f"{provider}_state"], cache[f"{provider}_message"]
            state, message = e.check_do_credentials()
            cache.update({f"{provider}_key": key, f"{provider}_at": time.monotonic(),
                          f"{provider}_state": state, f"{provider}_message": message})
            return state, message

        if provider == "aws" or provider == PROVIDER_AWS:
            info = e.aws_credentials_info()
            key = f"aws:{info['updated_at'] if info else None}"
            cache = creds_cache.setdefault(e.user_id, {})
            if cache.get("aws_at") and cache.get("aws_key") == key:
                if time.monotonic() - cache["aws_at"] < CREDS_CHECK_CACHE_SECONDS:
                    return cache["aws_state"], cache["aws_message"]
            state, message = e.check_aws_credentials()
            cache.update({"aws_key": key, "aws_at": time.monotonic(),
                          "aws_state": state, "aws_message": message})
            return state, message

        # Top bar badge (provider is None): check AWS, then DO
        aws_state, aws_msg = creds_check(e, "aws")
        do_state, do_msg = creds_check(e, "digitalocean")
        if aws_state == "rejected":
            return aws_state, aws_msg
        if do_state == "rejected":
            return do_state, do_msg
        if aws_state == "valid":
            return aws_state, aws_msg
        if do_state == "valid":
            return do_state, do_msg
        if aws_state == "unchecked" and e.aws_credentials_info() is not None:
            return aws_state, aws_msg
        if do_state == "unchecked" and e.do_credentials_info() is not None:
            return do_state, do_msg
        return "missing", "no credentials configured"

    def require_creds(e: Engine, request: Request, provider: str = "aws") -> None:
        """Fresh check before starting Terraform; on failure the cached badge is refreshed too."""
        try:
            if provider == "digitalocean":
                e.require_valid_do_credentials()
            else:
                e.require_valid_aws_credentials()
        except StudioError:
            creds_cache.pop(e.user_id, None)
            raise

    def last_run_id(e: Engine, dep_id: str) -> int:
        runs = e.runs(dep_id)
        return runs[-1]["id"] if runs else 0

    # --- navigation -------------------------------------------------------

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/instances")

    # --- login (GitHub) -----------------------------------------------------

    def _secure(request: Request) -> bool:
        return request.url.scheme == "https" or (settings.public_url or "").startswith("https://")

    def _callback_url(request: Request) -> str:
        if settings.public_url:
            return f"{settings.public_url}/auth/callback"
        return str(request.url_for("auth_callback"))

    def _login_page(request: Request, error: str | None = None, next_url: str = "/instances", status: int = 200):
        response = render(request, "login.html", user=None, error=error, next_url=next_url,
                          org=settings.github_org or "demo-org", team=settings.github_team,
                          admin_team=settings.github_admin_team)
        response.status_code = status
        return response

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request, next: str | None = None):
        if github is None:  # local mode: nobody logs in
            return RedirectResponse("/instances")
        if session_user(settings, request.cookies.get(SESSION_COOKIE)):
            return RedirectResponse(safe_next(next), status_code=303)
        return _login_page(request, next_url=safe_next(next))

    @app.get("/auth/login", include_in_schema=False)
    def auth_login(request: Request, next: str | None = None):
        """Step 1: off to GitHub, with a random state also kept in a short-lived cookie."""
        if github is None:
            return RedirectResponse("/instances")
        state = secrets.token_urlsafe(24)
        response = RedirectResponse(github.authorize_url(state, _callback_url(request)), status_code=303)
        response.set_cookie(STATE_COOKIE, f"{state}|{safe_next(next)}", max_age=STATE_MINUTES * 60,
                            httponly=True, samesite="lax", secure=_secure(request))
        return response

    @app.get("/auth/callback", include_in_schema=False, name="auth_callback")
    def auth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        """Steps 2-4: GitHub sent the browser back; check state, ask GitHub who this is, open a session."""
        if github is None:
            return RedirectResponse("/instances")
        expected, _, next_url = (request.cookies.get(STATE_COOKIE) or "").partition("|")
        if error:
            return _login_page(request, f"GitHub login cancelled ({error}).", status=400)
        if not code or not expected or not secrets.compare_digest(state, expected):
            return _login_page(request, "The login link expired or was not started here: try again.", status=400)
        try:
            user = login_with_code(settings, github, code, _callback_url(request))
        except AuthError as exc:
            response = _login_page(request, str(exc), status=403)
            response.delete_cookie(STATE_COOKIE)
            return response
        response = RedirectResponse(safe_next(next_url), status_code=303)
        response.delete_cookie(STATE_COOKIE)
        response.set_cookie(SESSION_COOKIE, start_session(settings, user), max_age=SESSION_HOURS * 3600,
                            httponly=True, samesite="lax", secure=_secure(request))
        return response

    @app.post("/logout", include_in_schema=False)
    def logout(request: Request):
        end_session(settings, request.cookies.get(SESSION_COOKIE))
        response = RedirectResponse("/login" if github else "/instances", status_code=303)
        response.delete_cookie(SESSION_COOKIE)
        return response

    if isinstance(github, FakeGitHub):

        @app.get("/auth/fake-github/authorize", include_in_schema=False)
        def fake_github_authorize(request: Request, state: str = ""):
            """DEMO only: stands in for github.com's "Authorize" page; pick who you are."""
            users = [(login, name, sorted(teams)) for login, (_id, name, teams) in github.users.items()]
            return render(request, "fake_github.html", user=None, users=users, state=state, org=github.org)

    # --- cloud credentials --------------------------------------------------

    @app.get("/credentials", include_in_schema=False)
    def credentials_page(request: Request):
        with own(request) as e:
            info = e.aws_credentials_info()
            do_info = e.do_credentials_info()
        return render(request, "credentials.html", nav="credentials", info=info, do_info=do_info)

    @app.post("/credentials/digitalocean", include_in_schema=False)
    def credentials_save_digitalocean(request: Request, text: str = Form("")):
        token = parse_do_token(text) or text.strip()
        error = identity = None
        if not token:
            error = "No DigitalOcean token found in the pasted text."
        elif settings.verify_credentials:
            ok, message = Engine.verify_do_credentials(token)
            if ok:
                identity = message.removeprefix("verified: ") if message.startswith("verified: ") else None
            else:
                error = f"DigitalOcean rejected the token: {message}"
        do_info = None
        if error is None:
            with own(request) as e:
                try:
                    e.set_do_credentials(token)
                except StudioError as exc:
                    error = str(exc)
                do_info = e.do_credentials_info()
            creds_cache.pop(current_user(request).id, None)
        response = render(request, "_do_credentials_status.html", do_info=do_info, do_identity=identity, do_error=error, do_saved=error is None)
        if error is None:
            response.headers["HX-Trigger"] = "credentials-changed"
        return response

    @app.post("/credentials", include_in_schema=False)
    def credentials_save(request: Request, text: str = Form(""), provider: str = Form("aws")):
        if provider == "digitalocean":
            return credentials_save_digitalocean(request, text)
        values = parse_credentials_text(text)
        access_key_id = values.get("access_key_id", "")
        secret = values.get("secret_access_key", "")
        token = values.get("session_token")
        error = identity = None
        if not access_key_id or not secret:
            error = "No AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY found in the pasted text."
        elif settings.verify_credentials:
            ok, message = Engine.verify_aws_credentials(access_key_id, secret, token)
            if ok:
                identity = message.removeprefix("verified: ") if message.startswith("verified: ") else None
            else:
                error = f"AWS rejected the credentials: {message}"
        info = None
        if error is None:
            with own(request) as e:
                try:
                    e.set_aws_credentials(access_key_id, secret, token)
                except StudioError as exc:
                    error = str(exc)
                info = e.aws_credentials_info()
            creds_cache.pop(current_user(request).id, None)
        response = render(request, "_credentials_status.html", info=info, identity=identity, error=error, saved=error is None)
        if error is None:
            response.headers["HX-Trigger"] = "credentials-changed"  # refresh the top bar badge
        return response

    @app.get("/credentials/badge", include_in_schema=False)
    def credentials_badge(request: Request, long: bool = False, provider: str | None = None):
        """Credentials validity: a small badge for the top bar, or (long=1) a sentence for the credentials page."""
        with own(request) as e:
            state, message = creds_check(e, provider=provider)
        return render(request, "_credentials_badge.html", state=state, message=message, long=long, provider=provider or "aws")

    # --- instances ----------------------------------------------------------

    @app.get("/instances", include_in_schema=False)
    def instances_page(request: Request):
        return render(request, "instances.html", nav="instances", **_instances_ctx(request))

    @app.get("/instances/table", include_in_schema=False)
    def instances_table(request: Request, all: bool = False, everyone: bool = False):
        return render(request, "_instances_table.html", **_instances_ctx(request, all, everyone))

    def _instances_ctx(request: Request, include_destroyed: bool = False, everyone: bool = False) -> dict:
        """Your labs; with `everyone` (admins only) every user's labs, with an Owner column."""
        everyone = everyone and current_user(request).is_admin
        with own(request) as e:
            if everyone:
                rows = [dict(r) for r in e.db.list_all_deployments(include_destroyed=include_destroyed)]
            else:
                rows = [dict(r) for r in e.list(include_destroyed=include_destroyed)]
        for r in rows:
            with _engine(r["user_id"]) as e:  # outputs are read with the owner's engine
                r["outputs"] = {k: v.get("value") for k, v in e.outputs(r["id"]).items() if not v.get("sensitive")}
        return {"deployments": rows, "show_all": include_destroyed, "everyone": everyone}

    @app.get("/instances/{dep_id}", include_in_schema=False)
    def instance_page(request: Request, dep_id: str, follow: int | None = None):
        try:
            ctx = _instance_ctx(request, dep_id)
        except StudioError:
            return render(request, "not_found.html", nav="instances", dep_id=dep_id)
        return render(request, "instance.html", nav="instances", follow=follow, **ctx)

    @app.get("/instances/{dep_id}/summary", include_in_schema=False)
    def instance_summary(request: Request, dep_id: str):
        try:
            ctx = _instance_ctx(request, dep_id)
        except StudioError as exc:
            return Response(str(exc), status_code=404)
        return render(request, "_instance_summary.html", **ctx)

    def _instance_ctx(request: Request, dep_id: str) -> dict:
        with lab(request, dep_id) as e:
            dep = dict(e.get(dep_id))
            outputs = {k: v.get("value") for k, v in e.outputs(dep_id).items() if not v.get("sensitive")}
            runs = [dict(r) for r in e.runs(dep_id)]
            has_kubeconfig = dep["status"] == "active" and dep["archive_key"] is not None
            is_owner = e.user_id == current_user(request).id
            owner_login = None if is_owner else e.db.user_login(e.user_id)
        return {"dep": dep, "outputs": outputs, "runs": runs, "has_kubeconfig": has_kubeconfig and is_owner,
                "is_owner": is_owner, "owner_login": owner_login,
                "busy": dep["status"] in RUNNING or jobs.running(dep_id)}

    @app.get("/instances/{dep_id}/secrets", include_in_schema=False)
    def instance_secrets(request: Request, dep_id: str):
        try:
            with lab(request, dep_id, SECRETS) as e:
                lab_secrets = e.lab_secrets(dep_id)
        except AccessDenied as exc:
            return Response(str(exc), status_code=403)
        except StudioError as exc:
            return Response(str(exc), status_code=404)
        return render(request, "_secrets.html", secrets=lab_secrets)

    def _start(request: Request, dep_id: str, action: str) -> Response:
        try:
            manage = lab(request, dep_id, MANAGE)
        except AccessDenied as exc:
            return Response(str(exc), status_code=403)
        except StudioError as exc:
            return Response(str(exc), status_code=404)
        with manage as e:
            owner = e.user_id
            dep = e.get(dep_id)
            if action == "destroy" and request.headers.get("HX-Prompt", "").strip() != dep_id:
                return Response("Confirmation did not match the deployment id: nothing was done.", status_code=422)
            if dep["status"] in RUNNING or dep["lock_pid"] or dep["status"] == "destroyed":
                return Response(f"Cannot {action}: deployment is {dep['status']}.", status_code=409)
            after = last_run_id(e, dep_id)
            if action == "apply" or dep["archive_key"]:  # a never-applied destroy needs no cloud call
                try:
                    require_creds(e, request, provider=dep["provider"] or "aws")
                except StudioError as exc:
                    return Response(str(exc), status_code=409)
        try:
            jobs.start(dep_id, action, owner, current_user(request).id)
        except StudioError as exc:
            return Response(str(exc), status_code=409)
        # Reload the page following the new run's live log.
        return Response(status_code=204, headers={"HX-Redirect": f"/instances/{dep_id}?follow={after}"})

    @app.post("/instances/{dep_id}/destroy", include_in_schema=False)
    def instance_destroy(request: Request, dep_id: str):
        return _start(request, dep_id, "destroy")

    @app.post("/instances/{dep_id}/extend", include_in_schema=False)
    def instance_extend(request: Request, dep_id: str, ttl_value: str = Form(ttl.DEFAULT_TTL, alias="ttl")):
        """Postpone the automatic destroy; returns the refreshed lab summary."""
        try:
            with lab(request, dep_id, MANAGE) as e:
                e.extend(dep_id, ttl_value)
        except AccessDenied as exc:
            return Response(str(exc), status_code=403)
        except StudioError as exc:
            return Response(str(exc), status_code=404 if "not found" in str(exc) else 409)
        response = render(request, "_instance_summary.html", **_instance_ctx(request, dep_id))
        response.headers["HX-Trigger"] = "lab-extended"  # refresh the instances table, if shown
        return response

    @app.post("/instances/{dep_id}/apply", include_in_schema=False)
    def instance_apply(request: Request, dep_id: str):
        return _start(request, dep_id, "apply")

    # --- create -------------------------------------------------------------

    def _form_ctx(request: Request, **kw) -> dict:
        with own(request) as e:
            has_aws_creds = e.aws_credentials_info() is not None
            has_do_creds = e.do_credentials_info() is not None
        default_prov = "digitalocean" if (has_do_creds and not has_aws_creds) else "aws"
        values = {
            "provider": default_prov,
            "name": "",
            "prefix": "",
            "region": "fra1" if default_prov == "digitalocean" else "eu-central-1",
            "spot_instance": False,
            "harvester_node_count": 1,
            "harvester_cluster_size": "small",
            "data_disk_count": 1,
            "data_disk_size": 350,
            "harvester_version": DEFAULT_HARVESTER_VERSION,
            "harvester_airgapped": False,
            "harvester_witness_node": False,
            "ttl": ttl.DEFAULT_TTL,
        }
        values.update(kw.pop("values", {}))
        selected_provider = values.get("provider") or default_prov
        has_creds = has_do_creds if selected_provider == "digitalocean" else has_aws_creds
        regions = list(PROVIDER_REGIONS.get(selected_provider, REGIONS))
        return {
            "regions": regions,
            "provider_regions": {k: list(v) for k, v in PROVIDER_REGIONS.items()},
            "node_counts": NODE_COUNTS,
            "cluster_sizes": CLUSTER_SIZES,
            "has_creds": has_creds,
            "has_aws_creds": has_aws_creds,
            "has_do_creds": has_do_creds,
            "values": values,
            **kw,
        }

    @app.get("/create", include_in_schema=False)
    def create_page(request: Request):
        return render(request, "create.html", nav="create", **_form_ctx(request))

    @app.post("/create", include_in_schema=False)
    def create_submit(
        request: Request,
        provider: str = Form("aws"),
        prefix: str = Form(...),
        region: str = Form(...),
        harvester_node_count: int = Form(1),
        spot_instance: bool = Form(False),
        harvester_cluster_size: str = Form("small"),
        data_disk_count: int = Form(1),
        data_disk_size: int = Form(350),
        harvester_version: str = Form(DEFAULT_HARVESTER_VERSION),
        harvester_airgapped: bool = Form(False),
        harvester_witness_node: bool = Form(False),
        name: str = Form(""),
        ttl_value: str = Form(ttl.DEFAULT_TTL, alias="ttl"),
    ):
        provider = provider.lower()
        values = {
            "provider": provider,
            "name": name,
            "prefix": prefix.strip(),
            "region": region,
            "spot_instance": spot_instance,
            "harvester_node_count": harvester_node_count,
            "harvester_cluster_size": harvester_cluster_size,
            "data_disk_count": data_disk_count,
            "data_disk_size": data_disk_size,
            "harvester_version": harvester_version.strip(),
            "harvester_airgapped": harvester_airgapped,
            "harvester_witness_node": harvester_witness_node,
            "ttl": ttl_value,
        }
        user = current_user(request)
        try:
            with own(request) as e:
                require_creds(e, request, provider=provider)  # fail before creating a deployment
                dep_id = e.create_lab(
                    LabSpec(
                        prefix=values["prefix"],
                        region=region,
                        spot_instance=spot_instance if provider == "aws" else False,
                        harvester_node_count=harvester_node_count,
                        provider=provider,
                        harvester_cluster_size=harvester_cluster_size,
                        data_disk_count=data_disk_count,
                        data_disk_size=data_disk_size,
                        harvester_version=harvester_version.strip(),
                        harvester_airgapped=harvester_airgapped,
                        harvester_witness_node=harvester_witness_node,
                    ),
                    name=name.strip() or None,
                    ttl_value=ttl_value,
                )
            jobs.start(dep_id, "apply", user.id)
        except (StudioError, LabError) as exc:
            return render(request, "_create_form.html", **_form_ctx(request, values=values, error=str(exc)))
        return render(request, "_create_progress.html", dep_id=dep_id, values=values)

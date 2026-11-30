"""Server-rendered web UI (Jinja2 templates + HTMX).

Three sections, as agreed:
- Cloud credentials: paste the block from the AWS access portal;
- Instances: list + detail page (outputs, password, kubeconfig, destroy, live log);
- Create: the 4-input form, then the deploy followed live on the same page.

Pages call the Engine directly (same process as the JSON API). Long operations
are started through the shared `Jobs` and followed with the SSE log stream.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import ttl
from .config import Settings
from .credentials import parse_credentials_text
from .engine import Engine, StudioError
from .lab import NODE_COUNTS, REGIONS, LabError, LabSpec

RUNNING = ("pending", "applying", "destroying")
# How long the result of the credentials check (shown in the top bar) is reused before asking AWS again.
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


def register_ui(app: FastAPI, settings: Settings, jobs) -> None:
    templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
    templates.env.filters["ago"] = _ago
    home = str(settings.home).replace(str(Path.home()), "~", 1)
    demo = not settings.verify_credentials
    # Appended to /static URLs: changes when app.js or style.css change, so browsers do not keep an old copy.
    static_dir = Path(__file__).parent / "static"
    asset_version = str(int(max(f.stat().st_mtime for f in static_dir.iterdir())))
    templates.env.globals.update(badge=lambda s: BADGE.get(s, "muted"), RUNNING=RUNNING, studio_home=home, demo_mode=demo,
                                 ttl_remaining=ttl.remaining, ttl_soon=ttl.expires_soon, ttl_expired=ttl.is_expired,
                                 ttl_choices=ttl.UI_CHOICES, ttl_default=ttl.DEFAULT_TTL,
                                 asset_version=asset_version)

    @contextmanager
    def engine() -> Iterator[Engine]:
        e = Engine(settings)
        try:
            yield e
        finally:
            e.close()

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, ctx)

    # Last credentials check: {"key": updated_at of the credentials, "at": monotonic time, "state", "message"}.
    creds_cache: dict = {}

    def creds_check(e: Engine) -> tuple[str, str]:
        """Engine.check_aws_credentials, cached for a few minutes (it is one STS call, ~1 s)."""
        info = e.aws_credentials_info()
        key = info["updated_at"] if info else None
        cached = creds_cache.get("at") is not None and creds_cache.get("key") == key
        if cached and time.monotonic() - creds_cache["at"] < CREDS_CHECK_CACHE_SECONDS:
            return creds_cache["state"], creds_cache["message"]
        state, message = e.check_aws_credentials()
        creds_cache.update(key=key, at=time.monotonic(), state=state, message=message)
        return state, message

    def require_creds(e: Engine) -> None:
        """Fresh check before starting Terraform; on failure the cached badge is refreshed too."""
        try:
            e.require_valid_aws_credentials()
        except StudioError:
            creds_cache.clear()
            raise

    def last_run_id(e: Engine, dep_id: str) -> int:
        runs = e.runs(dep_id)
        return runs[-1]["id"] if runs else 0

    # --- navigation -------------------------------------------------------

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/instances")

    # --- cloud credentials --------------------------------------------------

    @app.get("/credentials", include_in_schema=False)
    def credentials_page(request: Request):
        with engine() as e:
            info = e.aws_credentials_info()
        return render(request, "credentials.html", nav="credentials", info=info)

    @app.post("/credentials", include_in_schema=False)
    def credentials_save(request: Request, text: str = Form("")):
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
            with engine() as e:
                try:
                    e.set_aws_credentials(access_key_id, secret, token)
                except StudioError as exc:
                    error = str(exc)
                info = e.aws_credentials_info()
            creds_cache.clear()
        response = render(request, "_credentials_status.html", info=info, identity=identity, error=error, saved=error is None)
        if error is None:
            response.headers["HX-Trigger"] = "credentials-changed"  # refresh the top bar badge
        return response

    @app.get("/credentials/badge", include_in_schema=False)
    def credentials_badge(request: Request, long: bool = False):
        """Credentials validity: a small badge for the top bar, or (long=1) a sentence for the credentials page."""
        with engine() as e:
            state, message = creds_check(e)
        return render(request, "_credentials_badge.html", state=state, message=message, long=long)

    # --- instances ----------------------------------------------------------

    @app.get("/instances", include_in_schema=False)
    def instances_page(request: Request):
        return render(request, "instances.html", nav="instances", **_instances_ctx())

    @app.get("/instances/table", include_in_schema=False)
    def instances_table(request: Request, all: bool = False):
        return render(request, "_instances_table.html", **_instances_ctx(all))

    def _instances_ctx(include_destroyed: bool = False) -> dict:
        with engine() as e:
            rows = [dict(r) for r in e.list(include_destroyed=include_destroyed)]
            for r in rows:
                r["outputs"] = {k: v.get("value") for k, v in e.outputs(r["id"]).items() if not v.get("sensitive")}
        return {"deployments": rows, "show_all": include_destroyed}

    @app.get("/instances/{dep_id}", include_in_schema=False)
    def instance_page(request: Request, dep_id: str, follow: int | None = None):
        try:
            ctx = _instance_ctx(dep_id)
        except StudioError:
            return render(request, "not_found.html", nav="instances", dep_id=dep_id)
        return render(request, "instance.html", nav="instances", follow=follow, **ctx)

    @app.get("/instances/{dep_id}/summary", include_in_schema=False)
    def instance_summary(request: Request, dep_id: str):
        return render(request, "_instance_summary.html", **_instance_ctx(dep_id))

    def _instance_ctx(dep_id: str) -> dict:
        with engine() as e:
            dep = dict(e.get(dep_id))
            outputs = {k: v.get("value") for k, v in e.outputs(dep_id).items() if not v.get("sensitive")}
            runs = [dict(r) for r in e.runs(dep_id)]
            has_kubeconfig = dep["status"] == "active" and dep["archive_key"] is not None
        return {"dep": dep, "outputs": outputs, "runs": runs, "has_kubeconfig": has_kubeconfig,
                "busy": dep["status"] in RUNNING or jobs.running(dep_id)}

    @app.get("/instances/{dep_id}/secrets", include_in_schema=False)
    def instance_secrets(request: Request, dep_id: str):
        with engine() as e:
            secrets = e.lab_secrets(dep_id)
        return render(request, "_secrets.html", secrets=secrets)

    def _start(request: Request, dep_id: str, action: str) -> Response:
        with engine() as e:
            dep = e.get(dep_id)
            if action == "destroy" and request.headers.get("HX-Prompt", "").strip() != dep_id:
                return Response("Confirmation did not match the deployment id: nothing was done.", status_code=422)
            if dep["status"] in RUNNING or dep["lock_pid"] or dep["status"] == "destroyed":
                return Response(f"Cannot {action}: deployment is {dep['status']}.", status_code=409)
            after = last_run_id(e, dep_id)
            if action == "apply" or dep["archive_key"]:  # a never-applied destroy needs no AWS call
                try:
                    require_creds(e)
                except StudioError as exc:
                    return Response(str(exc), status_code=409)
        try:
            jobs.start(dep_id, action)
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
            with engine() as e:
                e.extend(dep_id, ttl_value)
        except StudioError as exc:
            return Response(str(exc), status_code=409)
        response = render(request, "_instance_summary.html", **_instance_ctx(dep_id))
        response.headers["HX-Trigger"] = "lab-extended"  # refresh the instances table, if shown
        return response

    @app.post("/instances/{dep_id}/apply", include_in_schema=False)
    def instance_apply(request: Request, dep_id: str):
        return _start(request, dep_id, "apply")

    # --- create -------------------------------------------------------------

    def _form_ctx(**kw) -> dict:
        with engine() as e:
            has_creds = e.aws_credentials_info() is not None
        values = {"name": "", "prefix": "", "region": "eu-central-1", "spot_instance": False, "harvester_node_count": 1,
                  "ttl": ttl.DEFAULT_TTL}
        values.update(kw.pop("values", {}))
        return {"regions": REGIONS, "node_counts": NODE_COUNTS, "has_creds": has_creds, "values": values, **kw}

    @app.get("/create", include_in_schema=False)
    def create_page(request: Request):
        return render(request, "create.html", nav="create", **_form_ctx())

    @app.post("/create", include_in_schema=False)
    def create_submit(
        request: Request,
        prefix: str = Form(...),
        region: str = Form(...),
        harvester_node_count: int = Form(1),
        spot_instance: bool = Form(False),
        name: str = Form(""),
        ttl_value: str = Form(ttl.DEFAULT_TTL, alias="ttl"),
    ):
        values = {"name": name, "prefix": prefix.strip(), "region": region,
                  "spot_instance": spot_instance, "harvester_node_count": harvester_node_count, "ttl": ttl_value}
        try:
            with engine() as e:
                require_creds(e)  # fail before creating a deployment
                dep_id = e.create_lab(
                    LabSpec(values["prefix"], region, spot_instance, harvester_node_count), name=name.strip() or None,
                    ttl_value=ttl_value,
                )
            jobs.start(dep_id, "apply")
        except (StudioError, LabError) as exc:
            return render(request, "_create_form.html", **_form_ctx(values=values, error=str(exc)))
        return render(request, "_create_progress.html", dep_id=dep_id, values=values)

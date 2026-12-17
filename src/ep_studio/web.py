"""HTTP API for the web UI (FastAPI). A thin layer over the Engine, like the CLI.

- Every request builds its own Engine (own DB connection) and closes it.
- apply/destroy run in background threads, or in Kubernetes Jobs (EP_STUDIO_RUNNER=kubernetes, kube.py):
  requests return immediately (202) and the UI follows progress through the log stream (Server-Sent Events).
- A background reaper destroys the labs whose TTL has expired (every minute), for every user.
- Login: with GitHub settings every page and endpoint needs a session (see auth.py). Without them
  the web UI is only a DEMO (config.demo_settings): fake Terraform, no AWS, its own data folder,
  localhost only. Real labs come from the web UI with GitHub login, or from the CLI.
- Unsafe requests (POST/PUT/DELETE) from another site are refused (Origin check), in every mode.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import crypto, ttl
from .auth import (LOCAL_USER, MANAGE, SECRETS, SESSION_COOKIE, VIEW, AccessDenied, CurrentUser, GitHub,
                   make_github, resolve_owner, session_user)
from .config import Settings, demo_settings, load_settings
from .credentials import parse_credentials_text
from .db import is_locked
from .engine import REAPER_ACTOR, Engine, StudioError
from .lab import MAX_ALLOWED_IPS, NODE_COUNTS, PREFIX_RE, REGIONS, LabError, LabSpec, parse_allowed_ips
from .source import SourceError

log = logging.getLogger("ep_studio.web")

POLL_SECONDS = 0.5


# --- request bodies -------------------------------------------------------


class CredentialsIn(BaseModel):
    # Either paste the block from the AWS access portal in `text`, or fill the fields.
    text: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    session_token: str | None = None


class LabIn(BaseModel):
    name: str | None = Field(default=None, max_length=40)
    prefix: str
    region: str
    spot_instance: bool = False
    harvester_node_count: int = 1
    ttl: str = ttl.DEFAULT_TTL
    # Extra IPv4 addresses/networks allowed through the lab's firewall, besides the Studio's own.
    allowed_ips: list[str] = Field(default_factory=list)


class ExtendIn(BaseModel):
    ttl: str = ttl.DEFAULT_TTL


class AllowedIpsIn(BaseModel):
    # The whole new list (replaces the old one); empty: only the Studio's own address.
    allowed_ips: list[str] = Field(default_factory=list)


# --- background jobs ------------------------------------------------------


class Jobs:
    """One background thread per running apply/destroy."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def running(self, deployment_id: str) -> bool:
        with self._lock:
            t = self._threads.get(deployment_id)
            return t is not None and t.is_alive()

    def start(self, deployment_id: str, action: str, owner: str, actor: str | None = None) -> None:
        """Run `action` on a lab of `owner` (with the owner's AWS credentials); `actor` is who asked."""
        with self._lock:
            t = self._threads.get(deployment_id)
            if t is not None and t.is_alive():
                raise StudioError(f"deployment {deployment_id} is busy (another operation is running)")
            t = threading.Thread(target=self._run, args=(deployment_id, action, owner, actor),
                                 name=f"{action}-{deployment_id}", daemon=True)
            self._threads[deployment_id] = t
            t.start()

    def _run(self, deployment_id: str, action: str, owner: str, actor: str | None) -> None:
        engine = Engine(self.settings, owner, actor=actor)
        try:
            getattr(engine, action)(deployment_id)
        except Exception:  # status and error are already recorded by the engine
            log.exception("%s of %s failed", action, deployment_id)
        finally:
            engine.close()

    def wait_all(self, timeout: float = 30) -> None:
        """For tests: wait until no job is running."""
        deadline = time.monotonic() + timeout
        for t in list(self._threads.values()):
            t.join(max(0, deadline - time.monotonic()))

    def reconcile(self) -> list[str]:
        """Nothing to look after: the threads end with this process (`recover` saves what they left)."""
        return []


def make_jobs(settings: Settings):
    """Where apply/destroy run: threads of this process, or Kubernetes Jobs (kube.py)."""
    if settings.runner == "kubernetes":
        from .kube import KubeJobs

        return KubeJobs(settings)
    return Jobs(settings)


class Reaper:
    """Background thread: every `settings.reaper_interval` seconds, destroy the labs whose TTL has expired.

    The destroys run as normal Jobs, so the UI shows them live like a manual destroy.
    """

    def __init__(self, settings: Settings, jobs) -> None:
        self.settings = settings
        self.jobs = jobs
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> list[str]:
        def start(owner: str, deployment_id: str) -> None:
            try:
                self.jobs.start(deployment_id, "destroy", owner, REAPER_ACTOR)
            except StudioError as exc:  # busy: picked up next time
                log.info("reaper: %s", exc)

        messages = Engine.reap_all(self.settings, start)
        for message in messages:
            log.warning("reaper: %s", message)
        return messages

    def _loop(self) -> None:
        while not self._stop.wait(self.settings.reaper_interval):
            try:
                for message in self.jobs.reconcile():
                    log.warning("jobs: %s", message)
            except Exception:  # never let the reaper die
                log.exception("looking after the Kubernetes Jobs failed")
            try:
                self.run_once()
            except Exception:  # never let the reaper die
                log.exception("reaper failed")

    def start(self) -> None:
        if self.settings.reaper_interval > 0 and self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="ttl-reaper", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()


# --- helpers --------------------------------------------------------------


def _deployment_json(row) -> dict:
    data = {
        k: row[k]
        for k in ("id", "name", "status", "prefix", "region", "source_commit", "last_error", "expires_at",
                  "created_at", "updated_at")
    }
    if "owner_login" in row.keys():  # admin view of all labs
        data["owner"] = row["owner_login"]
    return data


def current_user(request: Request) -> CurrentUser:
    """Set by the login middleware for every request that reaches a route."""
    return request.state.user


PUBLIC_PATHS = ("/login",)
PUBLIC_PREFIXES = ("/static/", "/auth/")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def _same_origin(request: Request, settings: Settings) -> bool:
    """CSRF guard: a browser always sends Origin on a cross-site POST; it must be this site.

    No Origin at all means the request does not come from a page on another site (curl, scripts).
    """
    origin = request.headers.get("origin")
    if origin is None:
        return True
    if settings.public_url:
        public = urlsplit(settings.public_url)
        return origin == f"{public.scheme}://{public.netloc}"
    return urlsplit(origin).netloc == request.headers.get("host")


def create_app(settings: Settings | None = None, github: GitHub | None = None) -> FastAPI:
    settings = settings or web_settings(load_settings())
    settings.check_auth()
    if settings.auth_mode != "github" and not settings.demo:
        raise ValueError("without GitHub login the web UI is a demo only: build its settings with web_settings()")
    github = github or make_github(settings)
    jobs = make_jobs(settings)
    reaper = Reaper(settings, jobs)

    @contextmanager
    def engine(user_id: str, actor: str | None = None) -> Iterator[Engine]:
        e = Engine(settings, user_id, actor=actor)
        try:
            yield e
        except AccessDenied as exc:
            raise HTTPException(403, str(exc)) from exc
        except StudioError as exc:
            raise HTTPException(_status_for(str(exc)), str(exc)) from exc
        except (LabError, crypto.CryptoError, SourceError) as exc:
            raise HTTPException(400, str(exc)) from exc
        finally:
            e.close()

    def own(request: Request):
        """Engine on the current user's own labs and credentials."""
        return engine(current_user(request).id)

    def lab(request: Request, dep_id: str, need: str = VIEW):
        """Engine on the owner of `dep_id`, if the current user may `need` it (404 / 403 otherwise)."""
        user = current_user(request)
        try:
            owner = resolve_owner(settings, user, dep_id, need)
        except AccessDenied as exc:
            raise HTTPException(403, str(exc)) from exc
        except StudioError as exc:
            raise HTTPException(404, str(exc)) from exc
        return engine(owner, actor=user.id)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Every start: schema migrations and the master key check (a wrong key stops the Studio here).
        Engine.init_home(settings)
        if settings.runner == "kubernetes":
            # The Jobs went on without the Studio: leave the running ones, look after the others.
            # A failure here (the API unreachable for a moment) must not keep the UI down: the reaper
            # tries again every minute.
            try:
                for msg in await run_in_threadpool(jobs.reconcile):
                    log.warning("jobs: %s", msg)
            except Exception:
                log.exception("looking after the Kubernetes Jobs failed")
        else:
            with engine(LOCAL_USER.id) as e:
                for msg in e.recover():
                    log.warning("recover: %s", msg)
        reaper.start()
        yield
        reaper.stop()

    app = FastAPI(title="SUSE EP Studio", version="0.2.0", lifespan=lifespan)
    app.state.jobs = jobs
    app.state.reaper = reaper
    app.state.github = github

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        if request.method not in SAFE_METHODS and not _same_origin(request, settings):
            return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
        if settings.auth_mode == "local":
            request.state.user = LOCAL_USER
            return await call_next(request)
        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            request.state.user = None
            return await call_next(request)
        user = await run_in_threadpool(session_user, settings, request.cookies.get(SESSION_COOKIE))
        if user is None:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "login required"}, status_code=401)
            if request.headers.get("HX-Request"):  # an HTMX action after the session expired
                return Response("Session expired: log in again.", status_code=401, headers={"HX-Redirect": "/login"})
            target = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/login?{urlencode({'next': target})}", status_code=303)
        request.state.user = user
        return await call_next(request)

    @app.exception_handler(StudioError)
    def studio_error(_request, exc: StudioError):
        if isinstance(exc, AccessDenied):
            return JSONResponse({"detail": str(exc)}, status_code=403)
        return JSONResponse({"detail": str(exc)}, status_code=_status_for(str(exc)))

    # --- credentials ------------------------------------------------------

    @app.get("/api/credentials")
    def get_credentials(request: Request, check: bool = False):
        """Your own AWS credentials. kind: temporary (they expire) or long-lived (an IAM user's key).
        check=true also asks AWS STS whether they work now (state: valid/rejected/unchecked/missing)."""
        with own(request) as e:
            info = e.aws_credentials_info()
            result = {"provider": "aws", "configured": info is not None, "updated_at": info["updated_at"] if info else None,
                      "kind": e.aws_credentials_kind()}
            if check:
                result["state"], result["message"] = e.check_aws_credentials()
        return result

    @app.put("/api/credentials")
    def put_credentials(request: Request, body: CredentialsIn):
        values = parse_credentials_text(body.text) if body.text else {}
        access_key_id = (body.access_key_id or values.get("access_key_id") or "").strip()
        secret = (body.secret_access_key or values.get("secret_access_key") or "").strip()
        token = (body.session_token or values.get("session_token") or "").strip() or None
        if not access_key_id or not secret:
            raise HTTPException(400, "access key id and secret access key are required")
        identity = None
        if settings.verify_credentials:
            ok, message = Engine.verify_aws_credentials(access_key_id, secret, token)
            if not ok:
                raise HTTPException(400, f"AWS rejected the credentials: {message}")
            identity = message.removeprefix("verified: ") if message.startswith("verified: ") else None
        with own(request) as e:
            e.set_aws_credentials(access_key_id, secret, token)
            info = e.aws_credentials_info()
            kind = e.aws_credentials_kind()
        return {"provider": "aws", "configured": True, "updated_at": info["updated_at"], "identity": identity, "kind": kind}

    # --- lab options ------------------------------------------------------

    @app.get("/api/options")
    def options():
        return {
            "regions": list(REGIONS),
            "node_counts": list(NODE_COUNTS),
            "prefix_pattern": PREFIX_RE.pattern,
            "defaults": {"region": "eu-central-1", "spot_instance": False, "harvester_node_count": 1,
                         "ttl": ttl.DEFAULT_TTL},
            "ttl_choices": list(ttl.UI_CHOICES),
            "ttl_max_days": ttl.MAX_TTL.days,
            "max_allowed_ips": MAX_ALLOWED_IPS,
        }

    # --- deployments ------------------------------------------------------

    @app.get("/api/deployments")
    def list_deployments(request: Request, all: bool = False, scope: str = "mine"):
        """Your labs. `scope=all` (admins only): every user's labs, with their `owner`."""
        user = current_user(request)
        if scope not in ("mine", "all"):
            raise HTTPException(400, "scope must be 'mine' or 'all'")
        if scope == "all":
            if not user.is_admin:
                raise HTTPException(403, "only admins can list every user's labs")
            with own(request) as e:
                return [_deployment_json(r) for r in e.db.list_all_deployments(include_destroyed=all)]
        with own(request) as e:
            return [_deployment_json(r) for r in e.list(include_destroyed=all)]

    @app.post("/api/deployments", status_code=202)
    def create_deployment(request: Request, body: LabIn):
        user = current_user(request)
        with own(request) as e:
            spec = LabSpec(body.prefix.strip(), body.region, body.spot_instance, body.harvester_node_count,
                           allowed_ips=parse_allowed_ips(body.allowed_ips))
            e.require_valid_aws_credentials()  # fail before creating a deployment
            dep_id = e.create_lab(spec, name=(body.name or "").strip() or None, ttl_value=body.ttl)
        jobs.start(dep_id, "apply", user.id)
        return {"id": dep_id}

    @app.get("/api/deployments/{dep_id}")
    def get_deployment(request: Request, dep_id: str):
        with lab(request, dep_id) as e:
            dep = _deployment_json(e.get(dep_id))
            outputs = e.outputs(dep_id)
            runs = [dict(r) for r in e.runs(dep_id)]
        dep["outputs"] = {k: (None if v.get("sensitive") else v.get("value")) for k, v in outputs.items()}
        dep["runs"] = [{**{k: r[k] for k in ("id", "action", "status", "started_at", "finished_at")},
                        "started_by": r["started_by_login"]} for r in runs]
        dep["running"] = jobs.running(dep_id)
        return dep

    @app.post("/api/deployments/{dep_id}/apply", status_code=202)
    def apply_deployment(request: Request, dep_id: str):
        user = current_user(request)
        with lab(request, dep_id, MANAGE) as e:
            dep = e.get(dep_id)
            if dep["status"] in ("destroyed", "destroying", "applying", "updating") or is_locked(dep):
                raise HTTPException(409, f"cannot apply: deployment is {dep['status']}")
            e.require_valid_aws_credentials()
        jobs.start(dep_id, "apply", e.user_id, user.id)
        return {"id": dep_id}

    @app.post("/api/deployments/{dep_id}/destroy", status_code=202)
    def destroy_deployment(request: Request, dep_id: str):
        user = current_user(request)
        with lab(request, dep_id, MANAGE) as e:
            dep = e.get(dep_id)
            if dep["status"] in ("destroyed", "destroying", "applying", "updating") or is_locked(dep):
                raise HTTPException(409, f"cannot destroy: deployment is {dep['status']}")
            if dep["archive_key"]:  # never-applied deployments need no AWS call
                e.require_valid_aws_credentials()
        jobs.start(dep_id, "destroy", e.user_id, user.id)
        return {"id": dep_id}

    @app.put("/api/deployments/{dep_id}/allowed-ips", status_code=202)
    def set_allowed_ips(request: Request, dep_id: str, body: AllowedIpsIn):
        """Change who may reach a running lab: its firewall is updated by a short Terraform run."""
        user = current_user(request)
        with lab(request, dep_id, MANAGE) as e:
            e.require_valid_aws_credentials()  # before the tfvars changes: the update must be able to run
            cidrs = e.set_allowed_ips(dep_id, body.allowed_ips)
        jobs.start(dep_id, "firewall", e.user_id, user.id)
        return {"id": dep_id, "allowed_ips": list(cidrs)}

    @app.post("/api/deployments/{dep_id}/extend")
    def extend_deployment(request: Request, dep_id: str, body: ExtendIn):
        with lab(request, dep_id, MANAGE) as e:
            expiry = e.extend(dep_id, body.ttl)
        return {"id": dep_id, "expires_at": expiry}

    @app.get("/api/deployments/{dep_id}/secrets")
    def get_secrets(request: Request, dep_id: str):
        with lab(request, dep_id, SECRETS) as e:
            return e.lab_secrets(dep_id)

    @app.get("/api/deployments/{dep_id}/kubeconfig")
    def get_kubeconfig(request: Request, dep_id: str):
        with lab(request, dep_id, SECRETS) as e:
            data = e.kubeconfig(dep_id)
            prefix = e.get(dep_id)["prefix"] or dep_id
        return Response(
            data,
            media_type="application/yaml",
            headers={"Content-Disposition": f'attachment; filename="{prefix}-kubeconfig.yml"'},
        )

    @app.get("/api/deployments/{dep_id}/logs")
    def get_log(request: Request, dep_id: str, run: int | None = None):
        with lab(request, dep_id) as e:
            return Response(e.log(dep_id, run), media_type="text/plain; charset=utf-8")

    @app.get("/api/deployments/{dep_id}/logs/stream")
    def stream_log(request: Request, dep_id: str, run: int | None = None, after: int | None = None):
        """`run`: a specific run. `after`: the first run newer than this id (used right after
        starting an operation, before its run exists). Neither: the latest run."""
        with lab(request, dep_id) as e:
            e.get(dep_id)  # 404 early
        return StreamingResponse(
            _log_events(settings, e.user_id, dep_id, run, after),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # --- web UI (server-rendered pages + HTMX) ----------------------------

    from .ui import register_ui

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    register_ui(app, settings, jobs, github)
    return app


def _status_for(message: str) -> int:
    if "AWS credentials" in message:  # rejected / not configured: the request itself is fine, the credentials are not
        return 400
    if "not found" in message:
        return 404
    if "busy" in message or "already" in message or "leftover" in message:
        return 409
    return 400


def _sse(data: str, event: str | None = None) -> str:
    head = f"event: {event}\n" if event else ""
    return head + "".join(f"data: {line}\n" for line in data.split("\n")) + "\n"


def _pick_run(runs: list, run_id: int | None, after: int | None):
    if run_id is not None:
        return next((r for r in runs if r["id"] == run_id), None)
    if after is not None:
        return next((r for r in runs if r["id"] > after), None)
    return runs[-1] if runs else None


def _log_events(settings: Settings, owner: str, dep_id: str, run_id: int | None,
                after: int | None = None) -> Iterator[str]:
    """Server-Sent Events: one `data:` per log line, then `event: end` with the final status.

    While the run is in progress the plaintext live log is tailed (in a Kubernetes Job: the encrypted
    pieces it sends to the database); once it is finished the rest comes from the encrypted stored log
    (same bytes).
    """
    engine = Engine(settings, owner)
    try:
        offset = 0
        last_seq = -1
        pending = b""
        waited = 0.0
        last_ping = time.monotonic()
        while True:
            runs = engine.runs(dep_id)
            run = _pick_run(runs, run_id, after)
            if run is None:
                # The background job has not created its run yet.
                if waited > 30:
                    yield _sse("no run found", event="end")
                    return
                waited += POLL_SECONDS
                time.sleep(POLL_SECONDS)
                continue
            if run_id is None:
                run_id = run["id"]
                # started_at lets the page count from the start of the run, not from when it was opened.
                yield _sse(json.dumps({"run": run_id, "action": run["action"],
                                       "started_at": run["started_at"]}), event="run")

            live = settings.live_logs_dir / f"{dep_id}-{run_id}.log"
            if run["status"] == "running":
                chunk = b""
                if live.exists():
                    with live.open("rb") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
                else:
                    for seq, piece in engine.live_log_chunks(dep_id, run_id, last_seq):
                        chunk += piece
                        last_seq = seq
                if chunk:
                    offset += len(chunk)
                    pending += chunk
                    *lines, pending = pending.split(b"\n")
                    for line in lines:
                        yield _sse(line.decode(errors="replace"))
                if time.monotonic() - last_ping > 10:
                    last_ping = time.monotonic()
                    yield ": ping\n\n"
                time.sleep(POLL_SECONDS)
                continue

            # Finished: send whatever we have not sent yet from the stored log.
            rest = engine.log(dep_id, run_id).encode()[offset:]
            for line in (pending + rest).decode(errors="replace").split("\n"):
                if line:
                    yield _sse(line)
            yield _sse(json.dumps({"run_status": run["status"], "status": engine.get(dep_id)["status"],
                                   "started_at": run["started_at"], "finished_at": run["finished_at"]}),
                       event="end")
            return
    finally:
        engine.close()


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def web_settings(settings: Settings) -> Settings:
    """Settings for `studio web`: real with GitHub login, otherwise the demo (see config.demo_settings)."""
    settings.check_auth()
    return settings if settings.auth_mode == "github" else demo_settings(settings)


def check_listen_address(settings: Settings, host: str) -> str | None:
    """Refuse to expose the Studio without a login. Returns a warning to print, if any."""
    if host in LOOPBACK_HOSTS:
        return None
    if settings.auth_mode == "local":
        raise StudioError(
            f"refusing to listen on {host}: without GitHub login (EP_STUDIO_GITHUB_*) the web UI is a demo "
            "for this machine only. Use the default 127.0.0.1"
        )
    if settings.auth_mode == "fake":
        raise StudioError(f"refusing to listen on {host}: the demo login (EP_STUDIO_FAKE_GITHUB) is for localhost only")
    if not (settings.public_url or "").startswith("https://"):
        return ("warning: listening on a public address without HTTPS: session cookies and GitHub codes travel in "
                "clear. Put the Studio behind HTTPS and set EP_STUDIO_PUBLIC_URL=https://...")
    return None


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    import uvicorn

    try:
        settings = load_settings()
        settings.check_auth()
        settings.check_runner()
        warning = check_listen_address(settings, host)
        settings = web_settings(settings)
    except ValueError as exc:
        raise StudioError(str(exc)) from exc
    if warning:
        print(warning)
    if settings.demo:
        os.environ.setdefault("FAKE_TF_DELAY", "3")  # fake runs take ~1 minute, like a (much shorter) real one
        login = "no login" if settings.auth_mode == "local" else "fake GitHub login"
        print(f"DEMO mode: fake Terraform, no AWS, nothing real is created; {login}; data in {settings.home}")
        print("  real labs: set EP_STUDIO_GITHUB_* (docs/github-login.md) or use the CLI")
    else:
        print(f"GitHub login, org {settings.github_org}; data in {settings.home}")
    # A missing or wrong master key ends here with one clear line, before the server starts.
    Engine.init_home(settings)
    print(f"SUSE EP Studio UI on http://{host}:{port}  (Ctrl-C to stop)")
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(settings), host=host, port=port)

"""HTTP API for the web UI (FastAPI). A thin layer over the Engine, like the CLI.

- Every request builds its own Engine (own DB connection) and closes it.
- apply/destroy run in background threads: requests return immediately (202)
  and the UI follows progress through the log stream (Server-Sent Events).
- A background reaper destroys the labs whose TTL has expired (every minute).
- Listens on 127.0.0.1 by default: single local user, no login yet.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import crypto, ttl
from .config import Settings, load_settings
from .credentials import parse_credentials_text
from .engine import Engine, StudioError
from .lab import NODE_COUNTS, PREFIX_RE, REGIONS, LabError, LabSpec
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


class ExtendIn(BaseModel):
    ttl: str = ttl.DEFAULT_TTL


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

    def start(self, deployment_id: str, action: str) -> None:
        with self._lock:
            t = self._threads.get(deployment_id)
            if t is not None and t.is_alive():
                raise StudioError(f"deployment {deployment_id} is busy (another operation is running)")
            t = threading.Thread(target=self._run, args=(deployment_id, action), name=f"{action}-{deployment_id}", daemon=True)
            self._threads[deployment_id] = t
            t.start()

    def _run(self, deployment_id: str, action: str) -> None:
        engine = Engine(self.settings)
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


class Reaper:
    """Background thread: every `settings.reaper_interval` seconds, destroy the labs whose TTL has expired.

    The destroys run as normal Jobs, so the UI shows them live like a manual destroy.
    """

    def __init__(self, settings: Settings, jobs: Jobs) -> None:
        self.settings = settings
        self.jobs = jobs
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> list[str]:
        def start(deployment_id: str) -> None:
            try:
                self.jobs.start(deployment_id, "destroy")
            except StudioError as exc:  # busy: picked up next time
                log.info("reaper: %s", exc)

        with Engine(self.settings) as e:
            messages = e.reap(start)
        for message in messages:
            log.warning("reaper: %s", message)
        return messages

    def _loop(self) -> None:
        while not self._stop.wait(self.settings.reaper_interval):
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
    return {
        k: row[k]
        for k in ("id", "name", "status", "prefix", "region", "source_commit", "last_error", "expires_at",
                  "created_at", "updated_at")
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    jobs = Jobs(settings)
    reaper = Reaper(settings, jobs)

    @contextmanager
    def engine() -> Iterator[Engine]:
        e = Engine(settings)
        try:
            yield e
        except StudioError as exc:
            raise HTTPException(_status_for(str(exc)), str(exc)) from exc
        except (LabError, crypto.CryptoError, SourceError) as exc:
            raise HTTPException(400, str(exc)) from exc
        finally:
            e.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not settings.db_path.exists():
            Engine.init_home(settings)
        with engine() as e:
            for msg in e.recover():
                log.warning("recover: %s", msg)
        reaper.start()
        yield
        reaper.stop()

    app = FastAPI(title="SUSE EP Studio", version="0.2.0", lifespan=lifespan)
    app.state.jobs = jobs
    app.state.reaper = reaper

    @app.exception_handler(StudioError)
    def studio_error(_request, exc: StudioError):
        from fastapi.responses import JSONResponse

        return JSONResponse({"detail": str(exc)}, status_code=_status_for(str(exc)))

    # --- credentials ------------------------------------------------------

    @app.get("/api/credentials")
    def get_credentials(check: bool = False):
        """check=true also asks AWS STS whether the credentials work now (state: valid/rejected/unchecked/missing)."""
        with engine() as e:
            info = e.aws_credentials_info()
            result = {"provider": "aws", "configured": info is not None, "updated_at": info["updated_at"] if info else None}
            if check:
                result["state"], result["message"] = e.check_aws_credentials()
        return result

    @app.put("/api/credentials")
    def put_credentials(body: CredentialsIn):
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
        with engine() as e:
            e.set_aws_credentials(access_key_id, secret, token)
            info = e.aws_credentials_info()
        return {"provider": "aws", "configured": True, "updated_at": info["updated_at"], "identity": identity}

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
        }

    # --- deployments ------------------------------------------------------

    @app.get("/api/deployments")
    def list_deployments(all: bool = False):
        with engine() as e:
            return [_deployment_json(r) for r in e.list(include_destroyed=all)]

    @app.post("/api/deployments", status_code=202)
    def create_deployment(body: LabIn):
        spec = LabSpec(body.prefix.strip(), body.region, body.spot_instance, body.harvester_node_count)
        with engine() as e:
            e.require_valid_aws_credentials()  # fail before creating a deployment
            dep_id = e.create_lab(spec, name=(body.name or "").strip() or None, ttl_value=body.ttl)
        jobs.start(dep_id, "apply")
        return {"id": dep_id}

    @app.get("/api/deployments/{dep_id}")
    def get_deployment(dep_id: str):
        with engine() as e:
            dep = _deployment_json(e.get(dep_id))
            outputs = e.outputs(dep_id)
            runs = [dict(r) for r in e.runs(dep_id)]
        dep["outputs"] = {k: (None if v.get("sensitive") else v.get("value")) for k, v in outputs.items()}
        dep["runs"] = [{k: r[k] for k in ("id", "action", "status", "started_at", "finished_at")} for r in runs]
        dep["running"] = jobs.running(dep_id)
        return dep

    @app.post("/api/deployments/{dep_id}/apply", status_code=202)
    def apply_deployment(dep_id: str):
        with engine() as e:
            dep = e.get(dep_id)
            if dep["status"] in ("destroyed", "destroying", "applying") or dep["lock_pid"]:
                raise HTTPException(409, f"cannot apply: deployment is {dep['status']}")
            e.require_valid_aws_credentials()
        jobs.start(dep_id, "apply")
        return {"id": dep_id}

    @app.post("/api/deployments/{dep_id}/destroy", status_code=202)
    def destroy_deployment(dep_id: str):
        with engine() as e:
            dep = e.get(dep_id)
            if dep["status"] in ("destroyed", "destroying", "applying") or dep["lock_pid"]:
                raise HTTPException(409, f"cannot destroy: deployment is {dep['status']}")
            if dep["archive_key"]:  # never-applied deployments need no AWS call
                e.require_valid_aws_credentials()
        jobs.start(dep_id, "destroy")
        return {"id": dep_id}

    @app.post("/api/deployments/{dep_id}/extend")
    def extend_deployment(dep_id: str, body: ExtendIn):
        with engine() as e:
            expiry = e.extend(dep_id, body.ttl)
        return {"id": dep_id, "expires_at": expiry}

    @app.get("/api/deployments/{dep_id}/secrets")
    def get_secrets(dep_id: str):
        with engine() as e:
            return e.lab_secrets(dep_id)

    @app.get("/api/deployments/{dep_id}/kubeconfig")
    def get_kubeconfig(dep_id: str):
        with engine() as e:
            data = e.kubeconfig(dep_id)
            prefix = e.get(dep_id)["prefix"] or dep_id
        return Response(
            data,
            media_type="application/yaml",
            headers={"Content-Disposition": f'attachment; filename="{prefix}-kubeconfig.yml"'},
        )

    @app.get("/api/deployments/{dep_id}/logs")
    def get_log(dep_id: str, run: int | None = None):
        with engine() as e:
            return Response(e.log(dep_id, run), media_type="text/plain; charset=utf-8")

    @app.get("/api/deployments/{dep_id}/logs/stream")
    def stream_log(dep_id: str, run: int | None = None, after: int | None = None):
        """`run`: a specific run. `after`: the first run newer than this id (used right after
        starting an operation, before its run exists). Neither: the latest run."""
        with engine() as e:
            e.get(dep_id)  # 404 early
        return StreamingResponse(
            _log_events(settings, dep_id, run, after),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # --- web UI (server-rendered pages + HTMX) ----------------------------

    from .ui import register_ui

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    register_ui(app, settings, jobs)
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


def _log_events(settings: Settings, dep_id: str, run_id: int | None, after: int | None = None) -> Iterator[str]:
    """Server-Sent Events: one `data:` per log line, then `event: end` with the final status.

    While the run is in progress the plaintext live log is tailed; once it is
    finished the rest comes from the encrypted stored log (same bytes).
    """
    engine = Engine(settings)
    try:
        offset = 0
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
                yield _sse(json.dumps({"run": run_id, "action": run["action"]}), event="run")

            live = settings.live_logs_dir / f"{dep_id}-{run_id}.log"
            if run["status"] == "running":
                if live.exists():
                    with live.open("rb") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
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
            yield _sse(json.dumps({"run_status": run["status"], "status": engine.get(dep_id)["status"]}), event="end")
            return
    finally:
        engine.close()


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(), host=host, port=port)

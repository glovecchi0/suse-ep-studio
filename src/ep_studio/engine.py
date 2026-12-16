"""The Studio engine: the logic the CLI (and later the web UI) calls.

Lifecycle of one Terraform operation (apply or destroy):

1. Take the per-deployment lock in the DB (one operation at a time).
2. Build a plaintext workdir under runs/<id>/:
   - first apply: fresh copy of harvester-cloud + the user's tfvars;
   - later operations: decrypt and extract the archive saved last time.
3. Run Terraform with the user's AWS credentials, streaming logs.
4. Whatever happens (success, failure, Ctrl-C): tar + encrypt the whole workdir
   (state, ssh keys, kubeconfig, generated scripts) and store it, then delete
   the plaintext workdir. If saving fails the workdir is kept for `recover`.
   Exception: after a successful destroy the archive is deleted instead.
5. Encrypt and store the log, update status, release the lock.

With the Kubernetes runner (EP_STUDIO_RUNNER=kubernetes, see kube.py) the Studio only does step 1 and
starts a Job: the Job's pod does steps 2-5 (run_job), in a folder on a volume of its own. It never gets
the master key: only the key of its one lab and the AWS credentials of the lab's owner (JobKeys).
"""

from __future__ import annotations

import io
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from . import crypto, ttl
from .awscheck import find_name_clashes
from .config import Settings
from .db import LOCAL_USER_ID, Database, Row, is_locked
from .lab import (ALLOWED_IPS_VAR, LabError, LabSpec, allowed_ips_tfvars, build_tfvars, generate_secret, parse_allowed_ips,
                  read_allowed_ips, read_lab_secrets)
from .runner import LineCallback, build_env, run_terraform, terraform_output_json
from .source import prepare_source
from .storage import Storage, make_storage

PROVIDER = "aws"

# Statuses the TTL reaper destroys automatically. Not destroy_failed: a destroy that failed for a
# reason other than credentials needs a human to read the log first (the UI shows it).
REAPABLE_STATUSES = ("pending", "active", "failed", "interrupted")

# The one resource a change of a running lab's allowed IPs touches: its AWS security group (harvester-cloud,
# modules/aws/ec2). Applying only it changes the firewall rules in place, and nothing else of the lab.
FIREWALL_TARGET = "module.harvester_node.aws_security_group.sg"

# The status a lab shows while each operation runs.
RUNNING_STATUS = {"apply": "applying", "destroy": "destroying", "firewall": "updating"}

# The permissions boundary of harvester-cloud's VM Import role (Settings.vmimport_boundary) is added without
# changing harvester-cloud's code: Terraform merges a *_override.tf file into the resource of the same name in
# its module folder. The module also gets the account id, to build the policy's ARN.
VMIMPORT_MODULE = "modules/aws/ec2"
VMIMPORT_ROLE = 'resource "aws_iam_role" "vmimport"'
BOUNDARY_FILES = ("ep_studio_boundary.tf", "ep_studio_boundary_override.tf")


def _temporary_keys(env: dict[str, str]) -> bool:
    """SSO / STS keys (a session token, or an ASIA... key id): they expire within hours."""
    return bool(env.get("AWS_SESSION_TOKEN")) or env.get("AWS_ACCESS_KEY_ID", "").startswith("ASIA")


# Recorded as `started_by` on the runs of automatic destroys.
REAPER_ACTOR = "ttl-reaper"

# The lab's firewall list as the Studio completes it (user's addresses + its own), next to terraform.tfvars.
# Terraform loads *.auto.tfvars after terraform.tfvars, so this value wins.
ALLOWED_IPS_FILE = "ep-studio.auto.tfvars"

# Serialises workdir preparation + `terraform init` across threads (web UI jobs).
_PREPARE_LOCK = threading.Lock()

# Left by a Job's pod in its volume when it starts: a second pod of the same Job (Kubernetes starts one
# when the first is lost) finds it and only saves what the first left, it never runs Terraform again.
JOB_STARTED_MARKER = "job-started"

JOB_LOST_ERROR = ("the Kubernetes Job running Terraform stopped before the end (its pod or node was lost, or it "
                  "was stopped); what it left was saved: run the operation again")


class StudioError(Exception):
    pass


@dataclass(frozen=True)
class JobKeys:
    """What a Kubernetes Job gets instead of the master key: its one lab's key and its owner's AWS credentials."""

    deployment_id: str
    dek: bytes
    aws_env: dict[str, str]


def log_chunk_context(deployment_id: str, run_id: int, seq: int) -> str:
    return f"logchunk:{deployment_id}:{run_id}:{seq}"


class _ChunkedLog:
    """The log of a run in a Job: a file in the Job's volume, also sent to the database in encrypted pieces
    about every second, so the Studio (another pod) can show it live."""

    INTERVAL = 1.0

    def __init__(self, path: Path, db: Database, dek: bytes, deployment_id: str, run_id: int) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        self._fh = os.fdopen(fd, "w", encoding="utf-8")
        self._db, self._dek, self._dep, self._run = db, dek, deployment_id, run_id
        self._pending: list[str] = []
        self._seq = 0
        self._last = time.monotonic()

    def write(self, text: str) -> int:
        self._fh.write(text)
        self._pending.append(text)
        return len(text)

    def flush(self) -> None:
        self._fh.flush()
        if time.monotonic() - self._last >= self.INTERVAL:
            self.push()

    def push(self) -> None:
        self._last = time.monotonic()
        if not self._pending:
            return
        data = "".join(self._pending).encode()
        try:
            blob = crypto.encrypt(self._dek, data, log_chunk_context(self._dep, self._run, self._seq))
            self._db.append_log_chunk(self._run, self._seq, blob)
        except Exception:  # the live view lags behind; the log file (stored at the end) is complete
            return
        self._pending.clear()
        self._seq += 1

    def close(self) -> None:
        try:
            self.push()
        finally:
            self._fh.close()

    def __enter__(self) -> _ChunkedLog:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


@dataclass
class _Session:
    """Mutable state of one running operation, filled in by apply/destroy."""

    workdir: Path
    log_path: Path
    run_id: int
    log: TextIO | None = None
    status: str = "failed"  # deployment status to set at the end
    error: str | None = None
    discard_workdir: bool = False  # True only after a successful destroy
    extra_updates: dict = field(default_factory=dict)


def parse_tfvars(text: str) -> tuple[str | None, str | None]:
    """Extract prefix and region, and reject settings that would break workdir persistence."""
    for var in ("ssh_private_key_path", "ssh_public_key_path"):
        match = re.search(rf'^\s*{var}\s*=\s*(\S+)', text, re.MULTILINE)
        if match and match.group(1) != "null":
            raise StudioError(
                f"{var} must be null: the Studio lets Terraform generate the SSH key inside the workdir, "
                "so it is saved (encrypted) with the deployment"
            )
    prefix = re.search(r'^\s*prefix\s*=\s*"([^"]*)"', text, re.MULTILINE)
    region = re.search(r'^\s*region\s*=\s*"([^"]*)"', text, re.MULTILINE)
    return (prefix.group(1) if prefix else None, region.group(1) if region else None)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


class Engine:
    def __init__(
        self, settings: Settings, user_id: str = LOCAL_USER_ID, storage: Storage | None = None,
        actor: str | None = None, job_keys: JobKeys | None = None,
    ) -> None:
        """An engine works on the deployments and credentials of `user_id`, and nobody else's.

        `actor` is who asks for the operations, recorded on each run: the owner (default), an admin
        acting on another user's lab from the web UI, or the TTL reaper.

        `job_keys`: in a Kubernetes Job, the only keys it has (no master key): it can work on that one lab.
        """
        self.settings = settings
        self.user_id = user_id
        self.actor = actor or user_id
        self.job_keys = job_keys
        self.db = Database(settings.database)
        if not self.db.postgres:
            # SQLite: a file anybody may have just created. Postgres is shared by every worker:
            # its schema is created once, by init_home at start-up, never by two engines at once.
            self.db.init_schema()
        self.storage = storage or make_storage(settings)
        self._master_key: bytes | None = None

    # --- setup -------------------------------------------------------------

    @staticmethod
    def init_home(settings: Settings) -> bool:
        """Create the home folder (0700), the master key and the DB. Returns True if the key was created."""
        settings.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(settings.home, 0o700)
        created = crypto.init_master_key(settings.master_key_file)
        db = Database(settings.database)
        try:
            db.init_schema()
            Engine._check_master_key(settings, db)
        finally:
            db.close()
        return created

    @staticmethod
    def _check_master_key(settings: Settings, db: Database) -> None:
        """Refuse a master key that is not the one the data was encrypted with.

        The first start writes a check value; databases from before it get one at their next start
        (their key is trusted then, as it always was).
        """
        key = crypto.load_master_key(settings.master_key_file)
        check = db.get_meta("master_key_check")
        if check is None:
            db.set_meta("master_key_check", crypto.make_key_check(key))
        elif not crypto.key_matches(key, check):
            raise crypto.CryptoError(
                "this master key is not the one the Studio's data was encrypted with: restore the right "
                "key (see docs/kubernetes.md, 'Master key'); nothing was changed"
            )

    @property
    def master_key(self) -> bytes:
        if self.job_keys is not None:
            raise StudioError("a Kubernetes Job has no master key: it works on its own lab only")
        if self._master_key is None:
            self._master_key = crypto.load_master_key(self.settings.master_key_file)
        return self._master_key

    def __enter__(self) -> Engine:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    # --- credentials -------------------------------------------------------

    def set_aws_credentials(self, access_key_id: str, secret_access_key: str, session_token: str | None = None) -> None:
        if not access_key_id or not secret_access_key:
            raise StudioError("access key id and secret access key are required")
        if access_key_id.startswith("ASIA") and not session_token:
            # ASIA* = temporary STS credentials: AWS rejects them without the session token.
            raise StudioError("temporary credentials (access key id starting with ASIA) require the session token")
        payload = {"AWS_ACCESS_KEY_ID": access_key_id, "AWS_SECRET_ACCESS_KEY": secret_access_key}
        if session_token:
            payload["AWS_SESSION_TOKEN"] = session_token
        blob = crypto.encrypt(self.master_key, json.dumps(payload).encode(), f"credentials:{self.user_id}:{PROVIDER}")
        self.db.set_credentials(self.user_id, PROVIDER, blob)

    @staticmethod
    def verify_aws_credentials(
        access_key_id: str, secret_access_key: str, session_token: str | None = None
    ) -> tuple[bool, str]:
        """Ask AWS who these credentials belong to (sts get-caller-identity), if the aws CLI is installed.

        Returns (ok, message). ok is True also when the check cannot run (no aws CLI).
        """
        aws = shutil.which("aws")
        if aws is None:
            return True, "aws CLI not found: credentials saved without verification"
        env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
        env.update({"AWS_ACCESS_KEY_ID": access_key_id, "AWS_SECRET_ACCESS_KEY": secret_access_key})
        if session_token:
            env["AWS_SESSION_TOKEN"] = session_token
        try:
            result = subprocess.run(
                [aws, "sts", "get-caller-identity", "--query", "Arn", "--output", "text"],
                env=env, capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired:
            return False, "timeout while contacting AWS STS"
        if result.returncode != 0:
            return False, result.stderr.strip() or "AWS rejected the credentials"
        return True, f"verified: {result.stdout.strip()}"

    def check_aws_credentials(self) -> tuple[str, str]:
        """Do the stored credentials work right now? Returns (state, message).

        state is one of:
        - "missing":   no credentials stored;
        - "unchecked": verification disabled (tests, demo) or aws CLI not installed;
        - "valid":     AWS STS accepted them (message = the identity ARN);
        - "rejected":  AWS STS refused them, usually because temporary SSO keys expired.
        """
        if self.db.get_credentials(self.user_id, PROVIDER) is None:
            return "missing", "no AWS credentials configured"
        if not self.settings.verify_credentials:
            return "unchecked", "credentials check disabled"
        if shutil.which("aws") is None:
            return "unchecked", "aws CLI not installed: credentials cannot be checked"
        creds = self._aws_env()
        ok, message = self.verify_aws_credentials(
            creds["AWS_ACCESS_KEY_ID"], creds["AWS_SECRET_ACCESS_KEY"], creds.get("AWS_SESSION_TOKEN")
        )
        if ok:
            return "valid", message.removeprefix("verified: ")
        return "rejected", message

    def require_valid_aws_credentials(self) -> None:
        """Raise StudioError if AWS rejects the stored credentials (or none are stored)."""
        state, message = self.check_aws_credentials()
        if state == "missing":
            raise StudioError("no AWS credentials configured: run 'studio creds set'")
        if state == "rejected":
            raise StudioError(
                "AWS credentials rejected, probably expired: save fresh ones "
                "('studio creds set --from-env' or the Cloud credentials page) and retry. "
                f"Nothing was changed. AWS said: {message}"
            )

    def _preflight(self, deployment_id: str) -> None:
        """Before Terraform starts: stop with a clear error, recorded on the deployment, if the credentials fail."""
        try:
            self.require_valid_aws_credentials()
        except StudioError as exc:
            self.db.update_deployment(deployment_id, last_error=str(exc))
            raise

    def aws_credentials_info(self) -> Row | None:
        """Metadata only (when they were set), never the values."""
        return self.db.get_credentials(self.user_id, PROVIDER)

    def aws_credentials_kind(self) -> str | None:
        """'temporary' (SSO / STS keys, with a session token: they expire within hours), 'long-lived'
        (an IAM user's access key: it does not expire) or None if none are saved. Never the values."""
        if self.db.get_credentials(self.user_id, PROVIDER) is None:
            return None
        return "temporary" if _temporary_keys(self._aws_env()) else "long-lived"

    def _aws_env(self) -> dict[str, str]:
        if self.job_keys is not None:
            return dict(self.job_keys.aws_env)
        row = self.db.get_credentials(self.user_id, PROVIDER)
        if row is None:
            raise StudioError("no AWS credentials configured: run 'studio creds set'")
        plain = crypto.decrypt(self.master_key, row["ciphertext"], f"credentials:{self.user_id}:{PROVIDER}")
        return json.loads(plain)

    # --- helpers -----------------------------------------------------------

    def _get(self, deployment_id: str) -> Row:
        dep = self.db.get_deployment(deployment_id, self.user_id)
        if dep is None:
            raise StudioError(f"deployment {deployment_id} not found")
        return dep

    def _dek(self, dep: Row) -> bytes:
        if self.job_keys is not None:
            if dep["id"] != self.job_keys.deployment_id:
                raise StudioError(f"this Job works on {self.job_keys.deployment_id}, not on {dep['id']}")
            return self.job_keys.dek
        return crypto.decrypt(self.master_key, dep["wrapped_dek"], f"dek:{dep['id']}")

    def _blob_prefix(self, dep: Row) -> str:
        return f"{dep['user_id']}/{dep['id']}"

    def _workdir(self, deployment_id: str) -> Path:
        return self.settings.runs_dir / deployment_id

    def _project_dir(self, workdir: Path) -> Path:
        return workdir / self.settings.project_subdir

    def _archive_workdir(self, dep: Row, workdir: Path) -> None:
        """tar.gz the workdir (minus the .terraform provider cache), encrypt it, store it."""

        def skip_provider_cache(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
            return None if ".terraform" in Path(info.name).parts else info

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            tar.add(workdir, arcname=".", filter=skip_provider_cache)
        key = f"{self._blob_prefix(dep)}/workdir.tar.gz.enc"
        self.storage.put(key, crypto.encrypt(self._dek(dep), buf.getvalue(), f"workdir:{dep['id']}"))
        self.db.update_deployment(dep["id"], archive_key=key)

    def _read_archive(self, dep: Row) -> tarfile.TarFile:
        if not dep["archive_key"]:
            raise StudioError(f"deployment {dep['id']} has no saved workdir")
        data = crypto.decrypt(self._dek(dep), self.storage.get(dep["archive_key"]), f"workdir:{dep['id']}")
        return tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")

    def _restore_workdir(self, dep: Row, workdir: Path) -> None:
        with self._read_archive(dep) as tar:
            tar.extractall(workdir, filter="data")

    @contextmanager
    def _session(self, dep: Row, action: str) -> Iterator[_Session]:
        """Lock, run record, log file and the save-the-workdir-no-matter-what guarantee."""
        if not self.db.try_lock(dep["id"], os.getpid()):
            raise StudioError(f"deployment {dep['id']} is busy (another operation is running)")
        workdir = self._workdir(dep["id"])
        if workdir.exists():
            self.db.unlock(dep["id"])
            raise StudioError(f"leftover workdir {workdir}: run 'studio recover' first")

        run_id = self.db.start_run(dep["id"], action, self.actor)
        self.settings.live_logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        log_path = self.settings.live_logs_dir / f"{dep['id']}-{run_id}.log"
        sess = _Session(workdir=workdir, log_path=log_path, run_id=run_id)
        try:
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as log:
                sess.log = log
                yield sess
        except BaseException as exc:  # includes Ctrl-C: we still want to save state below
            sess.error = "interrupted by user" if isinstance(exc, KeyboardInterrupt) else str(exc)
            raise
        finally:
            self._finish_session(dep, sess)

    def _finish_session(self, dep: Row, sess: _Session, in_job: bool = False) -> None:
        updates: dict = {"status": sess.status, "last_error": sess.error, **sess.extra_updates}

        # 1. Save (or discard) the workdir.
        if sess.workdir.exists():
            if sess.discard_workdir:
                # Recorded first: a Job's pod lost from here on is known to have finished the destroy.
                self.db.update_deployment(dep["id"], archive_key=None)
                if dep["archive_key"]:
                    self.storage.delete(dep["archive_key"])
                self.storage.delete(f"{self._blob_prefix(dep)}/terraform.tfvars.enc")
                updates["archive_key"] = None
                shutil.rmtree(sess.workdir)
            else:
                try:
                    self._archive_workdir(dep, sess.workdir)
                    shutil.rmtree(sess.workdir)
                except Exception as exc:  # keep the plaintext workdir: it is the only copy of the state
                    if in_job:
                        # The lab stays locked and the folder stays in the Job's volume: the Job's next pod,
                        # or the one the Studio starts (kube.py), saves it.
                        raise
                    updates["status"] = "interrupted"
                    updates["last_error"] = f"could not save workdir ({exc}); kept at {sess.workdir}, run 'studio recover'"

        # 2. Encrypt and store the log.
        log_key = self._store_log(dep, sess.run_id, sess.log_path)
        if in_job:
            self.db.delete_log_chunks(sess.run_id)

        # 3. Record the result and release the lock.
        succeeded = sess.error is None and updates["status"] in ("active", "destroyed")
        self.db.finish_run(sess.run_id, "succeeded" if succeeded else "failed", log_key)
        self.db.update_deployment(dep["id"], **updates)
        self.db.unlock(dep["id"])

    def _store_log(self, dep: Row, run_id: int, log_path: Path, extra: str = "") -> str | None:
        """Encrypt and store the log file of a run (plus `extra`), delete the plaintext. Returns its key."""
        if not log_path.exists() and not extra:
            return None
        data = (log_path.read_bytes() if log_path.exists() else b"") + extra.encode()
        log_key = f"{self._blob_prefix(dep)}/logs/{run_id}.log.enc"
        self.storage.put(log_key, crypto.encrypt(self._dek(dep), data, f"log:{dep['id']}:{run_id}"))
        log_path.unlink(missing_ok=True)
        return log_key

    # --- public operations -------------------------------------------------

    def create_deployment(self, tfvars_text: str, name: str | None = None, ttl_value: str = ttl.DEFAULT_TTL) -> str:
        """Register a new deployment (no cloud resources yet). Returns its id.

        ttl_value: time to live (e.g. "24h"); after it the lab is destroyed automatically.
        """
        self._aws_env()  # fail early if credentials are missing
        try:
            expiry = ttl.expires_at(ttl_value)
        except ttl.TTLError as exc:
            raise StudioError(str(exc)) from exc
        prefix, region = parse_tfvars(tfvars_text)
        try:
            read_allowed_ips(tfvars_text)  # a typo in the firewall list fails now, not 5 minutes into the apply
        except LabError as exc:
            raise StudioError(str(exc)) from exc
        clash = self.db.find_live_by_prefix(self.user_id, prefix, region)
        if clash is not None:
            raise StudioError(
                f"deployment {clash['id']} already uses prefix {prefix!r} in region {region!r}: "
                "AWS resource names would collide, change 'prefix' in the tfvars"
            )
        if self.settings.verify_credentials and prefix and region:
            # The names harvester-cloud will give, as AWS sees them (other users, other tools, leftovers).
            taken = find_name_clashes(self._aws_env(), prefix, region)
            if taken:
                raise StudioError(
                    f"prefix {prefix!r} is already used in AWS: {'; '.join(taken)}. Choose another prefix, or "
                    "delete these resources first if they are leftovers of an old lab"
                )
        deployment_id = f"hc-{uuid.uuid4().hex[:8]}"
        wrapped = crypto.encrypt(self.master_key, crypto.generate_key(), f"dek:{deployment_id}")
        self.db.insert_deployment(
            id=deployment_id,
            user_id=self.user_id,
            name=name or prefix or deployment_id,
            provider=PROVIDER,
            prefix=prefix,
            region=region,
            status="pending",
            source_ref=self.settings.source_ref,
            wrapped_dek=wrapped,
            expires_at=expiry,
        )
        dep = self._get(deployment_id)
        self.storage.put(
            f"{self._blob_prefix(dep)}/terraform.tfvars.enc",
            crypto.encrypt(self._dek(dep), tfvars_text.encode(), f"tfvars:{deployment_id}"),
        )
        return deployment_id

    def create_lab(self, spec: LabSpec, name: str | None = None, ttl_value: str = ttl.DEFAULT_TTL) -> str:
        """Register a deployment from the 4 UI inputs; Harvester password and token are generated."""
        tfvars = build_tfvars(spec, harvester_password=generate_secret(), join_token=generate_secret())
        return self.create_deployment(tfvars, name=name, ttl_value=ttl_value)

    # --- TTL -------------------------------------------------------------------

    def extend(self, deployment_id: str, ttl_value: str) -> str:
        """Push the automatic destroy `ttl_value` later (from now if already expired). Returns the new expiry."""
        dep = self._get(deployment_id)
        if dep["status"] in ("destroyed", "destroying"):
            raise StudioError(f"deployment {deployment_id} is {dep['status']}")
        try:
            expiry = ttl.extended(dep["expires_at"], ttl_value)
        except ttl.TTLError as exc:
            raise StudioError(str(exc)) from exc
        self.db.update_deployment(deployment_id, expires_at=expiry)
        return expiry

    def expired_deployments(self) -> list[Row]:
        return self.db.expired_deployments(self.user_id, ttl.now().isoformat(), REAPABLE_STATUSES)

    def reap(self, start_destroy: Callable[[str], object]) -> list[str]:
        """Destroy the labs whose TTL has expired. Returns one message per lab handled.

        start_destroy(deployment_id) runs the destroy: synchronously for `studio reap`,
        as a background job for the web reaper. Labs busy with another operation are
        skipped and picked up next time. If AWS rejects the credentials, nothing is started:
        the reason is recorded on each lab and the destroy runs on a later call, after
        fresh credentials are saved.
        """
        rows = [r for r in self.expired_deployments() if not is_locked(r)]
        messages: list[str] = []
        if any(r["archive_key"] for r in rows):  # never-applied labs need no AWS call
            state, message = self.check_aws_credentials()
            if state in ("missing", "rejected"):
                error = (
                    "TTL expired: automatic destroy waiting for valid AWS credentials. Save fresh ones "
                    f"and it will run automatically. AWS said: {message}"
                )
                for r in rows:
                    if r["archive_key"]:
                        self.db.update_deployment(r["id"], last_error=error)
                        messages.append(f"{r['id']}: TTL expired, waiting for valid AWS credentials")
                rows = [r for r in rows if not r["archive_key"]]
        for r in rows:
            messages.append(f"{r['id']}: TTL expired ({r['expires_at']}), destroying")
            start_destroy(r["id"])
        return messages

    @staticmethod
    def reap_all(settings: Settings, start_destroy: Callable[[str, str], object]) -> list[str]:
        """`reap` for every user: the TTL applies to all labs, whoever owns them.

        start_destroy(user_id, deployment_id) runs the destroy as that user (with their AWS credentials).
        """
        db = Database(settings.database)
        try:
            owners = db.users_with_expired(ttl.now().isoformat(), REAPABLE_STATUSES)
        finally:
            db.close()
        messages: list[str] = []
        for owner in owners:
            with Engine(settings, owner, actor=REAPER_ACTOR) as e:
                messages += e.reap(lambda dep_id, owner=owner: start_destroy(owner, dep_id))
        return messages

    def _tfvars(self, dep: Row) -> bytes:
        return crypto.decrypt(
            self._dek(dep), self.storage.get(f"{self._blob_prefix(dep)}/terraform.tfvars.enc"), f"tfvars:{dep['id']}"
        )

    def lab_secrets(self, deployment_id: str) -> dict[str, str]:
        """Harvester password / join token of a live deployment (from its encrypted tfvars)."""
        dep = self._get(deployment_id)
        key = f"{self._blob_prefix(dep)}/terraform.tfvars.enc"
        if not self.storage.exists(key):
            return {}
        return read_lab_secrets(self._tfvars(dep).decode())

    def egress_ip(self) -> str:
        """The public IPv4 address this Studio reaches the internet from (what AWS sees)."""
        if self.settings.egress_ip:
            return self.settings.egress_ip
        try:
            with urllib.request.urlopen(self.settings.egress_ip_url, timeout=15) as resp:
                return str(ipaddress.IPv4Address(resp.read().decode().strip()))
        except (OSError, ValueError) as exc:
            raise StudioError(
                f"could not find the Studio's public IP from {self.settings.egress_ip_url} ({exc}); "
                "set EP_STUDIO_EGRESS_IP to it"
            ) from exc

    def _write_allowed_ips(self, project: Path, tfvars: str, log: TextIO) -> None:
        """When the lab sets its allowed IPs, add the Studio's own: the list replaces the IP harvester-cloud
        would allow by itself, and Terraform needs SSH to the lab during the apply.

        Written to a file of its own, loaded by Terraform after terraform.tfvars, so the user's tfvars is
        never rewritten. Without allowed IPs nothing changes: harvester-cloud allows its own IP.
        """
        try:
            user_ips = read_allowed_ips(tfvars)
        except LabError as exc:
            raise StudioError(str(exc)) from exc
        # The file of the last run comes back with the lab's folder: the tfvars says what it must be now.
        (project / ALLOWED_IPS_FILE).unlink(missing_ok=True)
        if not user_ips:
            return
        studio_ip = f"{self.egress_ip()}/32"
        cidrs = user_ips if studio_ip in user_ips else (studio_ip, *user_ips)
        _write_private(project / ALLOWED_IPS_FILE, allowed_ips_tfvars(cidrs).encode())
        log.write(f"# Lab firewall open to: {', '.join(cidrs)} (this Studio: {studio_ip})\n")
        log.flush()

    def _write_vmimport_boundary(self, workdir: Path, env: dict[str, str], log: TextIO) -> None:
        """Give harvester-cloud's VM Import role the permissions boundary (see VMIMPORT_MODULE), when the run
        uses an IAM user's key: a key that does not expire, which a policy limits to what a lab needs, and
        which must not be able to create a role more powerful than itself. With SSO keys nothing changes:
        they expire within hours, and whoever holds them can create roles anyway.

        Rewritten before every run: the files of the last run come back with the lab's folder.
        """
        module = workdir / VMIMPORT_MODULE
        for name in BOUNDARY_FILES:
            (module / name).unlink(missing_ok=True)
        boundary = self.settings.vmimport_boundary
        if not boundary or _temporary_keys(env):
            return
        main_tf = module / "main.tf"
        if VMIMPORT_ROLE not in (main_tf.read_text() if main_tf.is_file() else ""):
            raise StudioError(
                f"harvester-cloud changed: no aws_iam_role.vmimport in {VMIMPORT_MODULE}/main.tf, so the Studio cannot limit the VM Import role with its permissions "
                "boundary. The Studio must be updated for this version of harvester-cloud"
            )
        _write_private(module / BOUNDARY_FILES[0], b'data "aws_caller_identity" "ep_studio" {}\n')
        _write_private(module / BOUNDARY_FILES[1], (
            "# Written by the SUSE EP Studio: the VM Import role can never do more than this policy allows.\n"
            f"{VMIMPORT_ROLE} {{\n"
            f'  permissions_boundary = "arn:aws:iam::${{data.aws_caller_identity.ep_studio.account_id}}:policy/{boundary}"\n'
            "}\n"
        ).encode())
        log.write(f"# VM Import role limited by the permissions boundary {boundary}\n")
        log.flush()

    def _missing_boundary_hint(self, sess: "_Session") -> str:
        """When AWS refused the VM Import role because the boundary policy does not exist, say what to do."""
        boundary = self.settings.vmimport_boundary
        if not boundary or sess.log is None:
            return ""
        sess.log.flush()
        tail = sess.log_path.read_text(errors="replace")[-20000:]
        if f"policy/{boundary}" in tail and ("NoSuchEntity" in tail or "does not exist" in tail):
            return (f": the IAM policy {boundary} does not exist in your AWS account. Create it once (Cloud "
                    "credentials page, step 1), then retry the apply")
        return ""

    def allowed_ips(self, deployment_id: str) -> tuple[str, ...]:
        """The extra addresses the lab's firewall lets in (empty: only the Studio's)."""
        dep = self._get(deployment_id)
        if not self.storage.exists(f"{self._blob_prefix(dep)}/terraform.tfvars.enc"):
            return ()
        try:
            return read_allowed_ips(self._tfvars(dep).decode())
        except LabError:
            return ()

    @staticmethod
    def _check_can_run(dep: Row, action: str) -> None:
        if action == "apply" and dep["status"] in ("destroyed", "destroying"):
            raise StudioError(f"deployment {dep['id']} is {dep['status']}")
        if action == "destroy" and dep["status"] == "destroyed":
            raise StudioError(f"deployment {dep['id']} is already destroyed")
        if action == "firewall" and (dep["status"] != "active" or not dep["archive_key"]):
            raise StudioError(f"the allowed IPs can be changed on an active lab only; deployment {dep['id']} "
                              f"is {dep['status']}")

    def apply(self, deployment_id: str, on_line: LineCallback | None = None) -> str:
        """terraform init + apply. Works for a new deployment and to retry a failed one. Returns the final status."""
        dep = self._get(deployment_id)
        self._check_can_run(dep, "apply")
        self._preflight(deployment_id)
        env = build_env(self.settings, self._aws_env())

        with self._session(dep, "apply") as sess:
            return self._apply(dep, sess, env, on_line)

    def _apply(self, dep: Row, sess: _Session, env: dict[str, str], on_line: LineCallback | None) -> str:
        deployment_id = dep["id"]
        self.db.update_deployment(deployment_id, status="applying", last_error=None)
        assert sess.log is not None
        # Shared git clone and provider cache are not safe for concurrent use:
        # prepare + init one deployment at a time, the long apply runs in parallel.
        with _PREPARE_LOCK:
            if dep["archive_key"]:
                self._restore_workdir(dep, sess.workdir)
            else:
                commit = prepare_source(self.settings, sess.workdir)
                self.db.update_deployment(deployment_id, source_commit=commit)

            project = self._project_dir(sess.workdir)
            if not project.is_dir():
                raise StudioError(f"{self.settings.project_subdir} not found in the source")
            tfvars = self._tfvars(dep)
            _write_private(project / "terraform.tfvars", tfvars)
            self._write_allowed_ips(project, tfvars.decode(), sess.log)
            self._write_vmimport_boundary(sess.workdir, env, sess.log)
            rc = run_terraform(self.settings, ["init", "-no-color"], project, env, sess.log, on_line)
        if rc == 0:
            rc = run_terraform(self.settings, ["apply", "-auto-approve", "-no-color"], project, env, sess.log, on_line)
        if rc != 0:
            sess.error = f"terraform exited with code {rc}" + self._missing_boundary_hint(sess)
            return "failed"

        outputs = terraform_output_json(self.settings, project, env)
        sess.extra_updates["outputs"] = crypto.encrypt(
            self._dek(dep), json.dumps(outputs).encode(), f"outputs:{deployment_id}"
        )
        sess.status = "active"
        return "active"

    def destroy(self, deployment_id: str, on_line: LineCallback | None = None) -> str:
        """terraform destroy using the saved workdir. On success the archive is deleted. Returns the final status."""
        dep = self._get(deployment_id)
        self._check_can_run(dep, "destroy")
        if not dep["archive_key"]:
            # Never applied: nothing exists in the cloud.
            self.storage.delete(f"{self._blob_prefix(dep)}/terraform.tfvars.enc")
            self.db.update_deployment(deployment_id, status="destroyed")
            return "destroyed"
        self._preflight(deployment_id)
        env = build_env(self.settings, self._aws_env())

        with self._session(dep, "destroy") as sess:
            return self._destroy(dep, sess, env, on_line)

    def _destroy(self, dep: Row, sess: _Session, env: dict[str, str], on_line: LineCallback | None) -> str:
        deployment_id = dep["id"]
        sess.status = "destroy_failed"
        self.db.update_deployment(deployment_id, status="destroying", last_error=None)
        assert sess.log is not None
        with _PREPARE_LOCK:
            self._restore_workdir(dep, sess.workdir)
            project = self._project_dir(sess.workdir)
            self._write_vmimport_boundary(sess.workdir, env, sess.log)
            rc = run_terraform(self.settings, ["init", "-no-color"], project, env, sess.log, on_line)
        if rc == 0:
            rc = run_terraform(self.settings, ["destroy", "-auto-approve", "-no-color"], project, env, sess.log, on_line)
        if rc != 0:
            sess.error = f"terraform exited with code {rc}"
            return "destroy_failed"

        sess.status = "destroyed"
        sess.discard_workdir = True
        sess.extra_updates["outputs"] = None
        return "destroyed"

    # --- the allowed IPs of a running lab ------------------------------------

    def set_allowed_ips(self, deployment_id: str, allowed_ips: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
        """Record the new list of extra addresses of an active lab in its tfvars. Returns it, normalised.

        The firewall changes only with the `firewall` operation that follows (firewall(), or a Job).
        """
        dep = self._get(deployment_id)
        self._check_can_run(dep, "firewall")
        if is_locked(dep):
            raise StudioError(f"deployment {deployment_id} is busy (another operation is running)")
        try:
            cidrs = parse_allowed_ips(allowed_ips)
        except LabError as exc:
            raise StudioError(str(exc)) from exc
        tfvars = self._tfvars(dep).decode()
        lines = [line for line in tfvars.splitlines(keepends=True) if not re.match(rf"\s*{ALLOWED_IPS_VAR}\s*=", line)]
        text = "".join(lines)
        if text and not text.endswith("\n"):
            text += "\n"
        text += allowed_ips_tfvars(cidrs) if cidrs else ""
        self.storage.put(
            f"{self._blob_prefix(dep)}/terraform.tfvars.enc",
            crypto.encrypt(self._dek(dep), text.encode(), f"tfvars:{deployment_id}"),
        )
        return cidrs

    def firewall(self, deployment_id: str, on_line: LineCallback | None = None) -> str:
        """Apply the lab's allowed IPs (set_allowed_ips) to its firewall, and only that. Returns the status."""
        dep = self._get(deployment_id)
        self._check_can_run(dep, "firewall")
        self._preflight(deployment_id)
        env = build_env(self.settings, self._aws_env())
        with self._session(dep, "firewall") as sess:
            return self._firewall(dep, sess, env, on_line)

    def _firewall(self, dep: Row, sess: _Session, env: dict[str, str], on_line: LineCallback | None) -> str:
        deployment_id = dep["id"]
        # A failed update leaves the lab as it was (running, reachable as before): it stays active, with the error.
        sess.status = "active"
        self.db.update_deployment(deployment_id, status="updating", last_error=None)
        assert sess.log is not None
        with _PREPARE_LOCK:
            self._restore_workdir(dep, sess.workdir)
            project = self._project_dir(sess.workdir)
            tfvars = self._tfvars(dep)
            _write_private(project / "terraform.tfvars", tfvars)
            self._write_allowed_ips(project, tfvars.decode(), sess.log)
            self._write_vmimport_boundary(sess.workdir, env, sess.log)
            rc = run_terraform(self.settings, ["init", "-no-color"], project, env, sess.log, on_line)
        if rc == 0:
            rc = run_terraform(self.settings, ["apply", "-auto-approve", "-no-color", f"-target={FIREWALL_TARGET}"],
                               project, env, sess.log, on_line)
        if rc != 0:
            sess.error = (f"the firewall was not updated (terraform exited with code {rc}): the lab runs as before; "
                          "see the log, then change the allowed IPs again")
        return "active"

    # --- Kubernetes Jobs (EP_STUDIO_RUNNER=kubernetes, see kube.py) -----------

    def keys_for_job(self, deployment_id: str) -> JobKeys:
        """In the Studio: the keys a Job on this lab gets (never the master key)."""
        dep = self._get(deployment_id)
        return JobKeys(deployment_id, self._dek(dep), self._aws_env())

    def start_job(self, deployment_id: str, action: str, job_name: str) -> int:
        """In the Studio: lock the lab for the Job `job_name` and record its run. Returns the run id.

        The Job does the rest (run_job). If the Job cannot be started, call abort_job.
        """
        dep = self._get(deployment_id)
        self._check_can_run(dep, action)
        if action == "destroy" and not dep["archive_key"]:
            raise StudioError(f"deployment {deployment_id} was never applied: destroy it without a Job")
        self._preflight(deployment_id)
        if not self.db.try_lock(deployment_id, job=job_name):
            raise StudioError(f"deployment {deployment_id} is busy (another operation is running)")
        run_id = self.db.start_run(deployment_id, action, self.actor)
        self.db.update_deployment(deployment_id, status=RUNNING_STATUS[action], last_error=None)
        return run_id

    def abort_job(self, deployment_id: str, run_id: int, error: str, status: str = "interrupted") -> None:
        """In the Studio: a Job that never ran Terraform (it could not be created, or never started)."""
        self.db.finish_run(run_id, "failed", None)
        self.db.delete_log_chunks(run_id)
        self.db.update_deployment(deployment_id, status=status, last_error=error)
        self.db.unlock(deployment_id)

    def run_job(self, deployment_id: str, run_id: int, job_name: str, recover: bool = False) -> str:
        """In the Job's pod: run the run `run_id` (apply or destroy) that the Studio started. Returns the status.

        Its home folder is the Job's volume. A pod that is not the first of its Job (`recover`, or the marker
        file left by the first) only saves what the earlier one left behind: Terraform never runs twice.
        """
        dep = self._get(deployment_id)
        run = self.db.get_run(run_id)
        if run is None or run["deployment_id"] != deployment_id:
            raise StudioError(f"run {run_id} of deployment {deployment_id} not found")
        if dep["lock_job"] != job_name or run["status"] != "running":
            return "nothing to do"  # an old Job: the run is over, or another Job holds the lab now
        marker = self.settings.home / JOB_STARTED_MARKER
        if recover or marker.exists():
            return self._recover_job(dep, run)
        _write_private(marker, job_name.encode())
        env = build_env(self.settings, self._aws_env())
        with self._job_session(dep, run_id) as sess:
            if run["action"] == "apply":
                return self._apply(dep, sess, env, None)
            if run["action"] == "firewall":
                return self._firewall(dep, sess, env, None)
            return self._destroy(dep, sess, env, None)

    @contextmanager
    def _job_session(self, dep: Row, run_id: int) -> Iterator[_Session]:
        """_session for a Job: the Studio already took the lock and recorded the run."""
        workdir = self._workdir(dep["id"])
        if workdir.exists():
            raise StudioError(f"leftover workdir {workdir}")
        self.settings.live_logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        log_path = self.settings.live_logs_dir / f"{dep['id']}-{run_id}.log"
        sess = _Session(workdir=workdir, log_path=log_path, run_id=run_id)
        try:
            with _ChunkedLog(log_path, self.db, self._dek(dep), dep["id"], run_id) as log:
                sess.log = log  # type: ignore[assignment]
                yield sess
        except BaseException as exc:  # includes the stop of the pod (see cli.cmd_job_run): save state below
            sess.error = "interrupted: the Kubernetes Job was stopped" if isinstance(exc, KeyboardInterrupt) else str(exc)
            raise
        finally:
            self._finish_session(dep, sess, in_job=True)

    def _recover_job(self, dep: Row, run: Row) -> str:
        """In a Job's pod after an earlier one was lost: save what it left, release the lab. Never runs Terraform."""
        dep = self._get(dep["id"])  # as it is now: the lost pod may have changed it
        workdir = self._workdir(dep["id"])
        log_path = self.settings.live_logs_dir / f"{dep['id']}-{run['id']}.log"
        updates: dict = {"status": "interrupted", "last_error": JOB_LOST_ERROR}
        if workdir.exists():
            self._archive_workdir(dep, workdir)  # if this fails the lab stays locked: the next pod tries again
            shutil.rmtree(workdir)
        elif run["action"] == "destroy" and dep["archive_key"] is None:
            # The lost pod had finished the destroy and deleted the lab's files (see _finish_session).
            updates = {"status": "destroyed", "last_error": None, "outputs": None}
        extra = ""
        if not log_path.exists():  # the earlier pod's volume had no log: take what reached the database
            extra = "".join(chunk.decode(errors="replace") for _seq, chunk in self.live_log_chunks(dep["id"], run["id"]))
        extra += f"\n# {JOB_LOST_ERROR}\n"
        log_key = self._store_log(dep, run["id"], log_path, extra)
        self.db.finish_run(run["id"], "succeeded" if updates["status"] == "destroyed" else "failed", log_key)
        self.db.delete_log_chunks(run["id"])
        self.db.update_deployment(dep["id"], **updates)
        self.db.unlock(dep["id"])
        return updates["status"]

    def live_log_chunks(self, deployment_id: str, run_id: int, after_seq: int = -1) -> list[tuple[int, bytes]]:
        """The pieces of a running Job's log that reached the database, decrypted: [(seq, bytes)]."""
        dep = self._get(deployment_id)
        dek = self._dek(dep)
        return [
            (row["seq"], crypto.decrypt(dek, bytes(row["data"]), log_chunk_context(deployment_id, run_id, row["seq"])))
            for row in self.db.log_chunks(run_id, after_seq)
        ]

    def recover(self) -> list[str]:
        """Save workdirs left behind by a crashed/killed process and release stale locks.

        Recovery is an admin operation, so it looks at all users' deployments.
        Returns a human-readable list of what was done.
        """
        actions: list[str] = []
        for dep in self.db.locked_deployments():
            if dep["lock_pid"] != os.getpid() and _pid_alive(dep["lock_pid"]):
                continue
            workdir = self._workdir(dep["id"])
            if workdir.exists():
                self._archive_workdir(dep, workdir)
                shutil.rmtree(workdir)
                actions.append(f"{dep['id']}: saved leftover workdir")
            self.db.update_deployment(
                dep["id"], status="interrupted", last_error="process died during a Terraform operation"
            )
            self.db.unlock(dep["id"])
            actions.append(f"{dep['id']}: released stale lock, status set to 'interrupted'")

        if self.settings.runs_dir.exists():
            for workdir in self.settings.runs_dir.iterdir():
                dep = self.db.conn.execute(
                    "SELECT * FROM deployments WHERE id = ? AND lock_pid IS NULL AND lock_job IS NULL", (workdir.name,)
                ).fetchone()
                if dep is None:
                    continue
                self._archive_workdir(dep, workdir)
                shutil.rmtree(workdir)
                if dep["status"] in ("applying", "destroying"):
                    self.db.update_deployment(dep["id"], status="interrupted")
                actions.append(f"{dep['id']}: saved leftover workdir")
        return actions

    # --- read-only views ---------------------------------------------------

    def list(self, include_destroyed: bool = False) -> list[Row]:
        return self.db.list_deployments(self.user_id, include_destroyed)

    def get(self, deployment_id: str) -> Row:
        return self._get(deployment_id)

    def outputs(self, deployment_id: str) -> dict:
        dep = self._get(deployment_id)
        if not dep["outputs"]:
            return {}
        return json.loads(crypto.decrypt(self._dek(dep), dep["outputs"], f"outputs:{deployment_id}"))

    def runs(self, deployment_id: str) -> list[Row]:
        self._get(deployment_id)
        return self.db.list_runs(deployment_id)

    def log(self, deployment_id: str, run_id: int | None = None) -> str:
        """Log of a run (default: the latest). Readable live while the run is in progress."""
        dep = self._get(deployment_id)
        runs = self.db.list_runs(deployment_id)
        if not runs:
            raise StudioError(f"deployment {deployment_id} has no runs yet")
        run = next((r for r in runs if r["id"] == run_id), None) if run_id is not None else runs[-1]
        if run is None:
            raise StudioError(f"run {run_id} not found for deployment {deployment_id}")
        live = self.settings.live_logs_dir / f"{deployment_id}-{run['id']}.log"
        if run["status"] == "running":
            if live.exists():
                return live.read_text()
            # In a Kubernetes Job: what reached the database so far.
            return b"".join(chunk for _seq, chunk in self.live_log_chunks(deployment_id, run["id"])).decode(
                errors="replace"
            )
        if not run["log_key"]:
            return ""
        blob = self.storage.get(run["log_key"])
        return crypto.decrypt(self._dek(dep), blob, f"log:{deployment_id}:{run['id']}").decode()

    def kubeconfig(self, deployment_id: str) -> bytes:
        """The Harvester kubeconfig generated by harvester-cloud, read from the encrypted archive."""
        dep = self._get(deployment_id)
        with self._read_archive(dep) as tar:
            for member in tar.getmembers():
                if member.isfile() and member.name.endswith("_kube_config.yml"):
                    fh = tar.extractfile(member)
                    assert fh is not None
                    return fh.read()
        raise StudioError(f"no kubeconfig found for deployment {deployment_id} (did the apply complete?)")

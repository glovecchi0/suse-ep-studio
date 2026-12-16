"""Terraform in Kubernetes Jobs (EP_STUDIO_RUNNER=kubernetes): one Job per apply or destroy.

Why: the Studio can restart (a new image, a drained node) while labs are being created or destroyed.
Terraform runs in a pod of its own, which goes on without the Studio.

For a run of a lab, the Studio creates:
- a volume (PVC) `ep-studio-run-<lab>-<run>`: the Job's home, where Terraform works. It is kept until
  what Terraform left there is saved (encrypted, in S3), so a lost pod or node loses no state;
- a Job running the Studio's own image, the very same version (`studio job-run`), which does what the
  Studio did in a thread
  before (Engine.run_job): restore the lab's folder, run Terraform, save the folder and the log;
- a Secret with the key of that one lab and the AWS credentials of its owner, owned by the Job (deleted
  with it). The Job never gets the master key, which can decrypt everybody's data.

The lab stays locked for the Job (deployments.lock_job). When the Studio starts, and then every minute
with the TTL reaper, it looks at the Jobs (reconcile):
- a Job still running: left alone (the Studio itself may have restarted meanwhile);
- a Job that ended and released its lab: deleted, with its volume;
- a Job that ended without releasing its lab (all its pods lost, or stopped at its deadline): another
  Job is started on the same volume, only to save what is there and release the lab. Terraform is
  never run twice for one request: the user starts the operation again.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from .config import Settings, load_settings
from .db import Database, is_locked
from .engine import Engine, JobKeys, StudioError
from .storage import Storage

log = logging.getLogger("ep_studio.kube")

# Labels of what the Studio creates for its runs. app.kubernetes.io/name and part-of are those of
# deploy/kustomization.yaml, so `kubectl get all -l app.kubernetes.io/name=ep-studio` lists them too.
COMPONENT = "terraform-run"
LABEL_DEPLOYMENT = "ep-studio.suse.com/deployment"
LABEL_RUN = "ep-studio.suse.com/run"
SELECTOR = f"app.kubernetes.io/name=ep-studio,app.kubernetes.io/component={COMPONENT}"

# What the Job's pod reads, as the Studio's own pod does (deploy/deployment.yaml).
DATABASE_SECRET = "ep-studio-db-app"  # made by CloudNativePG for deploy/postgres.yaml
DATABASE_SECRET_KEY = "uri"
S3_SECRET = "ep-studio-s3"  # made by deploy/garage.sh init

JOB_HOME = "/work"  # the Job's volume
# A Job that is not running yet this long after the lab was locked for it never started (the Studio
# stopped while creating it, or its pod cannot be scheduled): its lab is released by a recovery Job.
START_TIMEOUT = timedelta(minutes=10)
# A real apply takes about 30 minutes: a Job still running after this is stopped (Terraform is asked
# to stop cleanly, its state is saved).
JOB_DEADLINE_SECONDS = 4 * 3600
# Time Terraform gets to stop cleanly when the pod is stopped (node drained, deadline).
TERMINATION_GRACE_SECONDS = 600
# Pods Kubernetes starts again after the first is lost; they only save what it left (Engine.run_job).
BACKOFF_LIMIT = 2


class KubeApi(Protocol):
    """The few Kubernetes calls the Studio makes, in its namespace. Objects are plain dicts."""

    def create_pvc(self, manifest: dict) -> None: ...  # an existing one is left as it is
    def list_pvcs(self, selector: str) -> list[dict]: ...
    def delete_pvc(self, name: str) -> None: ...  # a missing one is fine
    def create_job(self, manifest: dict) -> dict: ...
    def resume_job(self, name: str) -> None: ...
    def list_jobs(self, selector: str) -> list[dict]: ...
    def delete_job(self, name: str) -> None: ...  # with its pods and its Secret; a missing one is fine
    def create_secret(self, manifest: dict) -> None: ...
    def own_image(self) -> str: ...  # the image of the Studio's own pod, by digest if known


def _image_by_digest(image: str, image_id: str | None) -> str:
    """`repo@sha256:...` from a container's imageID (`docker-pullable://repo@sha256:...` on some runtimes)."""
    if image_id and "@sha256:" in image_id:
        return image_id.split("://", 1)[-1]
    return image


class ClusterApi:
    """KubeApi on the real cluster, with the Studio's ServiceAccount (deploy/rbac.yaml)."""

    NAMESPACE_FILE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")

    def __init__(self, namespace: str | None = None) -> None:
        from kubernetes import client, config

        config.load_incluster_config()
        self.namespace = namespace or self.NAMESPACE_FILE.read_text().strip()
        api_client = client.ApiClient()
        self._batch = client.BatchV1Api(api_client)
        self._core = client.CoreV1Api(api_client)
        self._to_dict = api_client.sanitize_for_serialization

    @staticmethod
    def _status(exc: Exception) -> int | None:
        return getattr(exc, "status", None)

    def create_pvc(self, manifest: dict) -> None:
        try:
            self._core.create_namespaced_persistent_volume_claim(self.namespace, manifest)
        except Exception as exc:
            if self._status(exc) != 409:  # 409: it exists already (a recovery Job reuses the volume)
                raise

    def list_pvcs(self, selector: str) -> list[dict]:
        items = self._core.list_namespaced_persistent_volume_claim(self.namespace, label_selector=selector).items
        return [self._to_dict(item) for item in items]

    def delete_pvc(self, name: str) -> None:
        try:
            self._core.delete_namespaced_persistent_volume_claim(name, self.namespace)
        except Exception as exc:
            if self._status(exc) != 404:
                raise

    def create_job(self, manifest: dict) -> dict:
        return self._to_dict(self._batch.create_namespaced_job(self.namespace, manifest))

    def resume_job(self, name: str) -> None:
        self._batch.patch_namespaced_job(name, self.namespace, {"spec": {"suspend": False}})

    def list_jobs(self, selector: str) -> list[dict]:
        return [self._to_dict(item) for item in self._batch.list_namespaced_job(self.namespace, label_selector=selector).items]

    def delete_job(self, name: str) -> None:
        try:
            # Background: Kubernetes deletes its pods and its Secret (owned by the Job) afterwards.
            self._batch.delete_namespaced_job(name, self.namespace, propagation_policy="Background")
        except Exception as exc:
            if self._status(exc) != 404:
                raise

    def create_secret(self, manifest: dict) -> None:
        self._core.create_namespaced_secret(self.namespace, manifest)

    def own_image(self) -> str:
        pod = self._core.read_namespaced_pod(os.environ["HOSTNAME"], self.namespace)  # HOSTNAME: the pod's name
        image = pod.spec.containers[0].image
        statuses = pod.status.container_statuses or []
        status = next((c for c in statuses if c.name == pod.spec.containers[0].name), None)
        return _image_by_digest(image, status.image_id if status else None)


# --- names and manifests -----------------------------------------------------


def job_name(deployment_id: str) -> str:
    # A random part: a recovery Job for the same run needs a name of its own.
    return f"ep-studio-{deployment_id}-{secrets.token_hex(3)}"


def pvc_name(deployment_id: str, run_id: int) -> str:
    return f"ep-studio-run-{deployment_id}-{run_id}"


def _labels(deployment_id: str, run_id: int) -> dict[str, str]:
    return {
        "app.kubernetes.io/name": "ep-studio",
        "app.kubernetes.io/part-of": "suse-ep-studio",
        "app.kubernetes.io/component": COMPONENT,
        LABEL_DEPLOYMENT: deployment_id,
        LABEL_RUN: str(run_id),
    }


def pvc_manifest(settings: Settings, deployment_id: str, run_id: int) -> dict:
    spec: dict[str, Any] = {
        "accessModes": ["ReadWriteOnce"],
        "resources": {"requests": {"storage": settings.job_volume_size}},
    }
    if settings.job_storage_class:
        spec["storageClassName"] = settings.job_storage_class
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": pvc_name(deployment_id, run_id), "labels": _labels(deployment_id, run_id)},
        "spec": spec,
    }


def job_manifest(settings: Settings, image: str, name: str, deployment_id: str, run_id: int,
                 recover: bool = False) -> dict:
    """The Job. Created suspended: it starts once its Secret exists (KubeJobs._launch)."""
    labels = _labels(deployment_id, run_id)
    env: list[dict[str, Any]] = [
        {"name": "EP_STUDIO_JOB_NAME", "value": name},
        {"name": "EP_STUDIO_HOME", "value": f"{JOB_HOME}/studio"},
        {"name": "HOME", "value": JOB_HOME},
        {"name": "EP_STUDIO_DATABASE_URL",
         "valueFrom": {"secretKeyRef": {"name": DATABASE_SECRET, "key": DATABASE_SECRET_KEY}}},
        {"name": "EP_STUDIO_SOURCE", "value": settings.source},
        {"name": "EP_STUDIO_TERRAFORM_BIN", "value": settings.terraform_bin},
    ]
    # Settings of the Studio that change what the Job does: passed on as they are.
    for var, value in (("EP_STUDIO_EGRESS_IP", settings.egress_ip),
                       ("EP_STUDIO_S3_REGION", settings.s3_region),
                       ("EP_STUDIO_S3_PREFIX", settings.s3_prefix)):
        if value:
            env.append({"name": var, "value": value})
    args = ["job-run", deployment_id, str(run_id)] + (["--recover"] if recover else [])
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "labels": labels},
        "spec": {
            "suspend": True,
            "backoffLimit": BACKOFF_LIMIT,
            "activeDeadlineSeconds": JOB_DEADLINE_SECONDS,
            # A new pod only once the lost one is gone: two pods never work on the volume at once.
            "podReplacementPolicy": "Failed",
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,  # Terraform has nothing to do with this cluster
                    "enableServiceLinks": False,
                    "terminationGracePeriodSeconds": TERMINATION_GRACE_SECONDS,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 10001,
                        "runAsGroup": 10001,
                        "fsGroup": 10001,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [{
                        "name": "terraform",
                        "image": image,
                        "imagePullPolicy": "IfNotPresent",  # by digest: always the very same image
                        "args": args,
                        "env": env,
                        # The bucket and the Studio's S3 key (EP_STUDIO_S3_*), then this run's keys
                        # (EP_STUDIO_JOB_DEK, EP_STUDIO_JOB_AWS_CREDENTIALS).
                        "envFrom": [{"secretRef": {"name": S3_SECRET}}, {"secretRef": {"name": name}}],
                        "resources": {"requests": {"cpu": "250m", "memory": "512Mi"}, "limits": {"memory": "2Gi"}},
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]},
                        },
                        "volumeMounts": [{"name": "work", "mountPath": JOB_HOME},
                                         {"name": "tmp", "mountPath": "/tmp"}],
                    }],
                    "volumes": [
                        {"name": "work", "persistentVolumeClaim": {"claimName": pvc_name(deployment_id, run_id)}},
                        {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}},
                    ],
                },
            },
        },
    }


def secret_manifest(name: str, job_uid: str, keys: JobKeys, deployment_id: str, run_id: int) -> dict:
    """The run's keys, owned by its Job: Kubernetes deletes the Secret when the Job is deleted."""
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": name,
            "labels": _labels(deployment_id, run_id),
            "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job", "name": name, "uid": job_uid}],
        },
        "type": "Opaque",
        "stringData": {
            "EP_STUDIO_JOB_DEK": base64.b64encode(keys.dek).decode(),
            "EP_STUDIO_JOB_AWS_CREDENTIALS": json.dumps(keys.aws_env),
        },
    }


def job_state(job: Mapping[str, Any] | None) -> str:
    """"missing", "suspended", "running", "complete" or "failed" (final: its pods are gone)."""
    if job is None:
        return "missing"
    for condition in (job.get("status") or {}).get("conditions") or []:
        if condition.get("status") == "True":
            if condition.get("type") == "Complete":
                return "complete"
            if condition.get("type") == "Failed":
                return "failed"
    if (job.get("spec") or {}).get("suspend"):
        return "suspended"
    return "running"


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --- the Studio's side -------------------------------------------------------


class KubeJobs:
    """Same interface as web.Jobs (start, running), with Terraform in Kubernetes Jobs."""

    def __init__(self, settings: Settings, api: KubeApi | None = None) -> None:
        self.settings = settings
        self._api = api
        self._image: str | None = settings.job_image

    @property
    def image(self) -> str:
        """The Jobs run the Studio's own image, by digest: the code that wrote the data is the code that reads it."""
        if self._image is None:
            self._image = self.api.own_image()
        return self._image

    @property
    def api(self) -> KubeApi:
        if self._api is None:
            self._api = ClusterApi(self.settings.namespace)
        return self._api

    def running(self, deployment_id: str) -> bool:
        db = Database(self.settings.database)
        try:
            row = db.lock_of(deployment_id)
        finally:
            db.close()
        return row is not None and is_locked(row)

    def start(self, deployment_id: str, action: str, owner: str, actor: str | None = None) -> None:
        """Start `action` on a lab of `owner` in a Job of its own; `actor` is who asked."""
        with Engine(self.settings, owner, actor=actor) as e:
            dep = e.get(deployment_id)
            if action == "destroy" and not dep["archive_key"]:
                e.destroy(deployment_id)  # never applied: nothing in the cloud, nothing for Terraform to do
                return
            name = job_name(deployment_id)
            run_id = e.start_job(deployment_id, action, name)
            try:
                self._launch(e, deployment_id, run_id, name)
            except Exception as exc:
                log.exception("could not start the Job of %s", deployment_id)
                e.abort_job(deployment_id, run_id, f"could not start the Kubernetes Job: {exc}", status=dep["status"])
                self._delete_quietly(name, pvc_name(deployment_id, run_id))
                raise StudioError(f"could not start the Kubernetes Job for {deployment_id}: {exc}") from exc

    def _launch(self, e: Engine, deployment_id: str, run_id: int, name: str, recover: bool = False) -> None:
        keys = e.keys_for_job(deployment_id)
        self.api.create_pvc(pvc_manifest(self.settings, deployment_id, run_id))
        job = self.api.create_job(job_manifest(self.settings, self.image, name, deployment_id, run_id, recover))
        self.api.create_secret(secret_manifest(name, job["metadata"]["uid"], keys, deployment_id, run_id))
        self.api.resume_job(name)

    def _delete_quietly(self, name: str, pvc: str | None) -> None:
        for delete, target in ((self.api.delete_job, name), (self.api.delete_pvc, pvc)):
            if target:
                try:
                    delete(target)
                except Exception:
                    log.exception("could not delete %s", target)

    def reconcile(self) -> list[str]:
        """Look after the Jobs: leave the running ones, clean up the finished ones, recover the lost ones."""
        messages: list[str] = []
        # The Jobs first, the locks second: a Job seen finished has released its lab before, if it could.
        jobs = {job["metadata"]["name"]: job for job in self.api.list_jobs(SELECTOR)}
        db = Database(self.settings.database)
        try:
            locked = db.job_locked_deployments()
            runs = {dep["id"]: db.running_run(dep["id"]) for dep in locked}
        finally:
            db.close()
        now = datetime.now(UTC)
        keep_jobs: set[str] = set()
        keep_pvcs: set[str] = set()

        for dep in locked:
            run = runs[dep["id"]]
            holder = dep["lock_job"]
            if run is None:  # cannot happen (the run is recorded with the lock); never keep a lab locked for nothing
                db = Database(self.settings.database)
                try:
                    db.unlock(dep["id"])
                finally:
                    db.close()
                messages.append(f"{dep['id']}: released a Job lock without a run in progress")
                continue
            keep_pvcs.add(pvc_name(dep["id"], run["id"]))
            job = jobs.get(holder)
            state = job_state(job)
            locked_at = _parse_time(dep["locked_at"]) or now
            if state == "running" or (state in ("missing", "suspended") and now - locked_at < START_TIMEOUT):
                keep_jobs.add(holder)  # working, or being created right now
                continue
            # Over, or never started: what Terraform left (if anything) is in the volume. A new Job saves it.
            new = job_name(dep["id"])
            with Engine(self.settings, dep["user_id"]) as e:
                if not e.db.move_lock(dep["id"], holder, new):
                    continue  # released meanwhile
                try:
                    self._launch(e, dep["id"], run["id"], new, recover=True)
                except Exception:
                    log.exception("could not start the recovery Job of %s", dep["id"])
                    e.db.move_lock(dep["id"], new, holder)  # tried again next time
                    self._delete_quietly(new, None)
                    keep_jobs.add(holder)
                    continue
            keep_jobs.add(new)
            messages.append(f"{dep['id']}: Job {holder} is {state} and did not save run {run['id']}: "
                            f"started {new} to save what it left")

        # Jobs that are over and hold no lab: deleted, with their Secret (owned) and their volume. Routine:
        # logged here, not returned (the caller reports what needed attention).
        deleted_pvcs: set[str] = set()
        for name, job in jobs.items():
            if name in keep_jobs or job_state(job) == "running":
                continue
            self.api.delete_job(name)
            labels = job["metadata"].get("labels") or {}
            pvc = pvc_name(labels.get(LABEL_DEPLOYMENT, ""), int(labels.get(LABEL_RUN, "0")))
            if pvc not in keep_pvcs:
                self.api.delete_pvc(pvc)
                deleted_pvcs.add(pvc)
            log.info("jobs: deleted finished Job %s and its volume", name)
        # Volumes left without a Job (the Studio stopped while starting one). Not the ones being deleted:
        # Kubernetes takes a few seconds to remove a volume, and lists it meanwhile.
        running_pvcs = {
            pvc_name((j["metadata"].get("labels") or {}).get(LABEL_DEPLOYMENT, ""),
                     int((j["metadata"].get("labels") or {}).get(LABEL_RUN, "0")))
            for n, j in jobs.items() if n in keep_jobs or job_state(j) == "running"
        }
        for pvc in self.api.list_pvcs(SELECTOR):
            pvc_id = pvc["metadata"]["name"]
            if pvc_id in keep_pvcs or pvc_id in running_pvcs or pvc_id in deleted_pvcs:
                continue
            if pvc["metadata"].get("deletionTimestamp"):
                continue
            self.api.delete_pvc(pvc_id)
            messages.append(f"deleted volume {pvc_id}, left without a Job")
        return messages

    def wait_all(self, timeout: float = 30) -> None:
        """For tests: wait until the fake cluster has run every Job."""
        wait = getattr(self._api, "wait_all", None)
        if wait is not None:
            wait(timeout)


# --- the Job's side ----------------------------------------------------------


def run_in_job(environ: Mapping[str, str], deployment_id: str, run_id: int, recover: bool = False,
               storage: Storage | None = None) -> str:
    """`studio job-run`: the Job's pod runs run `run_id` of the lab, with the keys of its Secret.

    `storage`: for tests only (the Job uses S3, like the Studio).
    """
    settings = load_settings(environ)
    keys = JobKeys(
        deployment_id,
        base64.b64decode(environ["EP_STUDIO_JOB_DEK"]),
        json.loads(environ["EP_STUDIO_JOB_AWS_CREDENTIALS"]),
    )
    db = Database(settings.database)
    try:
        owner = db.deployment_owner(deployment_id)
    finally:
        db.close()
    if owner is None:
        raise StudioError(f"deployment {deployment_id} not found")
    with Engine(settings, owner, storage=storage, job_keys=keys) as e:
        return e.run_job(deployment_id, run_id, environ["EP_STUDIO_JOB_NAME"], recover=recover)

"""Terraform in Kubernetes Jobs (kube.py), on a fake cluster that runs each Job's pod in a thread.

The fake runs the real code of the Job's pod (`studio job-run`), with only what the manifests give it:
the environment of the Job (its own Secret included) and its volume, a folder. It can lose a pod, run
out of retries or refuse to create a Job, to check that no Terraform state is ever lost.
"""

import base64
import copy
import dataclasses
import json
import shutil
import threading
from datetime import timedelta

import pytest

from ep_studio import kube, runner
from ep_studio.engine import Engine, JobKeys, StudioError, _ChunkedLog
from ep_studio.storage import make_storage
from ep_studio.web import _log_events

JOB_IMAGE = "ghcr.io/example/suse-ep-studio:test"


class PodKilled(BaseException):
    """The pod dies on the spot (node lost, OOM): no `finally` of the Studio's code runs after it."""


class FakeCluster:
    def __init__(self, settings, root, autorun=True, max_attempts=1 + kube.BACKOFF_LIMIT):
        self.settings = settings
        self.root = root
        self.autorun = autorun
        self.max_attempts = max_attempts
        self.storage = make_storage(settings)  # the Jobs use the same S3 bucket as the Studio
        self.jobs: dict[str, dict] = {}
        self.pvcs: dict[str, dict] = {}
        self.secrets: dict[str, dict] = {
            kube.DATABASE_SECRET: {kube.DATABASE_SECRET_KEY: str(settings.database)},
            kube.S3_SECRET: {},
        }
        self.secret_owners: dict[str, str] = {}
        self.threads: list[threading.Thread] = []
        self.refuse_jobs = False
        self.slow_pvc_deletion = False  # like a real cluster: a deleted volume is listed a while longer
        self.pvc_deletions: list[str] = []
        self._uid = 0

    # --- KubeApi --------------------------------------------------------

    def create_pvc(self, manifest):
        name = manifest["metadata"]["name"]
        if name not in self.pvcs:
            self.pvcs[name] = copy.deepcopy(manifest)
            (self.root / name).mkdir(parents=True)

    def list_pvcs(self, selector):
        return [copy.deepcopy(p) for p in self.pvcs.values() if self._matches(p, selector)]

    def delete_pvc(self, name):
        self.pvc_deletions.append(name)
        if self.slow_pvc_deletion and name in self.pvcs:
            self.pvcs[name]["metadata"]["deletionTimestamp"] = "2026-12-16T10:00:00Z"
            return
        if self.pvcs.pop(name, None) is not None:
            shutil.rmtree(self.root / name)

    def create_job(self, manifest):
        if self.refuse_jobs:
            raise RuntimeError("admission webhook denied the request")
        name = manifest["metadata"]["name"]
        assert name not in self.jobs
        self._uid += 1
        job = copy.deepcopy(manifest)
        job["metadata"]["uid"] = f"uid-{self._uid}"
        job["status"] = {}
        self.jobs[name] = job
        return copy.deepcopy(job)

    def create_secret(self, manifest):
        owner = manifest["metadata"]["ownerReferences"][0]
        assert self.jobs[owner["name"]]["metadata"]["uid"] == owner["uid"]
        self.secrets[manifest["metadata"]["name"]] = dict(manifest["stringData"])
        self.secret_owners[manifest["metadata"]["name"]] = owner["name"]

    def resume_job(self, name):
        self.jobs[name]["spec"]["suspend"] = False
        if self.autorun:
            self.run(name)

    def list_jobs(self, selector):
        return [copy.deepcopy(j) for j in self.jobs.values() if self._matches(j, selector)]

    def own_image(self):
        raise AssertionError("the tests set the image")

    def delete_job(self, name):
        self.jobs.pop(name, None)
        for secret, owner in list(self.secret_owners.items()):  # garbage collection of owned objects
            if owner == name:
                del self.secrets[secret]
                del self.secret_owners[secret]

    # --- the pods ---------------------------------------------------------

    @staticmethod
    def _matches(obj, selector):
        labels = obj["metadata"].get("labels") or {}
        return all(labels.get(k) == v for k, v in (pair.split("=") for pair in selector.split(",")))

    def pod_env(self, name):
        """The environment Kubernetes would give the Job's container, with /work on the volume folder."""
        spec = self.jobs[name]["spec"]["template"]["spec"]
        container = spec["containers"][0]
        env = {}
        for source in container["envFrom"]:
            env.update(self.secrets[source["secretRef"]["name"]])
        for item in container["env"]:
            if "value" in item:
                env[item["name"]] = item["value"]
            else:
                ref = item["valueFrom"]["secretKeyRef"]
                env[item["name"]] = self.secrets[ref["name"]][ref["key"]]
        volume = self.root / spec["volumes"][0]["persistentVolumeClaim"]["claimName"]
        return {k: v.replace(kube.JOB_HOME, str(volume), 1) if v.startswith(kube.JOB_HOME) else v
                for k, v in env.items()}

    def run(self, name):
        thread = threading.Thread(target=self._pods, args=(name,))
        self.threads.append(thread)
        thread.start()

    def _pods(self, name):
        job = self.jobs[name]
        args = job["spec"]["template"]["spec"]["containers"][0]["args"]
        assert args[0] == "job-run"
        for _attempt in range(self.max_attempts):  # backoffLimit: a new pod after a failed one
            try:
                kube.run_in_job(self.pod_env(name), args[1], int(args[2]), recover="--recover" in args,
                                storage=self.storage)
            except BaseException:  # noqa: BLE001 - a failed pod, whatever the reason
                continue
            job["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
            return
        job["status"] = {"conditions": [{"type": "Failed", "status": "True"}]}

    def wait_all(self, timeout=30):
        while self.threads:
            self.threads.pop(0).join(timeout)


@pytest.fixture
def kube_settings(settings):
    return dataclasses.replace(settings, runner="kubernetes", job_image=JOB_IMAGE)


@pytest.fixture
def cluster(kube_settings, tmp_path):
    return FakeCluster(kube_settings, tmp_path / "volumes")


@pytest.fixture
def jobs(kube_settings, cluster):
    return kube.KubeJobs(kube_settings, cluster)


@pytest.fixture(autouse=True)
def _not_stopping():
    yield
    runner._STOPPING.clear()  # interrupt_terraform is for a whole process: never leak it to other tests


@pytest.fixture
def studio(kube_settings):
    e = Engine(kube_settings)
    e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
    yield e
    e.close()


def _all_job_text(cluster):
    """Everything the cluster was given: Job manifests and Secrets."""
    return json.dumps([cluster.jobs, cluster.secrets, cluster.pvcs])


def test_apply_and_destroy_run_in_jobs(studio, jobs, cluster, tfvars):
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)
    jobs.wait_all()

    dep = studio.get(dep_id)
    assert dep["status"] == "active", dep["last_error"]
    assert dep["lock_job"] is None and not jobs.running(dep_id)
    assert studio.outputs(dep_id)["harvester_url"]["value"].startswith("https://lab1.")
    assert b"clusters: [lab1]" in studio.kubeconfig(dep_id)
    assert "Apply complete!" in studio.log(dep_id)
    run_id = studio.runs(dep_id)[-1]["id"]
    assert studio.db.log_chunks(run_id) == []  # the live pieces go once the whole log is stored

    # The finished Job is cleaned up, with its Secret and its volume.
    assert len(cluster.jobs) == 1 and len(cluster.pvcs) == 1
    assert jobs.reconcile() == []  # routine: logged, not reported
    assert cluster.jobs == {} and cluster.pvcs == {}
    assert set(cluster.secrets) == {kube.DATABASE_SECRET, kube.S3_SECRET}

    jobs.start(dep_id, "destroy", studio.user_id)
    jobs.wait_all()
    dep = studio.get(dep_id)
    assert dep["status"] == "destroyed", dep["last_error"]
    assert dep["archive_key"] is None
    jobs.reconcile()
    assert cluster.jobs == {} and cluster.pvcs == {}


def test_the_job_never_gets_the_master_key(studio, jobs, cluster, tfvars, kube_settings):
    cluster.autorun = False
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)

    master = base64.b64encode(studio.master_key).decode()
    text = _all_job_text(cluster)
    assert master not in text and "EP_STUDIO_MASTER_KEY" not in text
    (name,) = cluster.jobs
    secret = cluster.secrets[name]
    dep = studio.get(dep_id)
    assert base64.b64decode(secret["EP_STUDIO_JOB_DEK"]) == studio._dek(dep)  # the key of this lab only
    assert json.loads(secret["EP_STUDIO_JOB_AWS_CREDENTIALS"])["AWS_ACCESS_KEY_ID"] == "AKIAFAKEFAKEFAKE"
    pod = cluster.jobs[name]["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["containers"][0]["image"] == JOB_IMAGE
    assert cluster.jobs[name]["spec"]["suspend"] is False  # started only once its Secret existed

    # With only those keys, the Job can work on its lab and on nothing else.
    other = studio.create_deployment(tfvars("lab2"))
    keys = JobKeys(dep_id, studio._dek(dep), {"AWS_ACCESS_KEY_ID": "x"})
    with Engine(kube_settings, studio.user_id, job_keys=keys) as job_engine:
        with pytest.raises(StudioError, match="no master key"):
            job_engine.master_key  # noqa: B018
        with pytest.raises(StudioError, match="works on"):
            job_engine._tfvars(job_engine.get(other))
        assert b'prefix = "lab1"' in job_engine._tfvars(job_engine.get(dep_id))  # its own lab: fine


def test_the_studio_shows_the_live_log_of_a_job(studio, jobs, cluster, tfvars, kube_settings):
    cluster.autorun = False
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)
    run_id = studio.runs(dep_id)[-1]["id"]
    assert studio.get(dep_id)["status"] == "applying" and jobs.running(dep_id)

    # The Job's pod writes its log: pieces reach the database, encrypted.
    dek = studio._dek(studio.get(dep_id))
    log_path = cluster.root / "live.log"
    with _ChunkedLog(log_path, studio.db, dek, dep_id, run_id) as live:
        live.write("module.harvester_node.aws_vpc.vpc: Creating...\n")
        live.push()
        live.write("second line\n")
    stored = studio.db.log_chunks(run_id)
    assert len(stored) == 2 and b"aws_vpc" not in bytes(stored[0]["data"])  # ciphertext only
    assert studio.log(dep_id) == "module.harvester_node.aws_vpc.vpc: Creating...\nsecond line\n"

    events = _log_events(kube_settings, studio.user_id, dep_id, None)
    assert "event: run" in next(events)
    assert next(events) == "data: module.harvester_node.aws_vpc.vpc: Creating...\n\n"
    assert next(events) == "data: second line\n\n"
    events.close()


def test_a_studio_restart_leaves_running_jobs_alone(studio, jobs, cluster, tfvars):
    cluster.autorun = False
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)

    assert jobs.reconcile() == []  # the Studio starting again: nothing to do
    assert len(cluster.jobs) == 1 and len(cluster.pvcs) == 1 and jobs.running(dep_id)

    # The Job goes on and finishes on its own; the next look cleans up.
    cluster.run(next(iter(cluster.jobs)))
    cluster.wait_all()
    assert studio.get(dep_id)["status"] == "active"
    jobs.reconcile()
    assert cluster.jobs == {} and cluster.pvcs == {}


def _kill_pod_once(monkeypatch, method):
    """The first call of Engine.<method> kills the pod on the spot."""
    original = getattr(Engine, method)
    calls = {"n": 0}

    def killer(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PodKilled
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Engine, method, killer)


def test_a_lost_pod_loses_no_state(studio, jobs, cluster, tfvars, monkeypatch):
    # Terraform finished the apply, then the pod died before saving its folder.
    _kill_pod_once(monkeypatch, "_finish_session")
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)
    jobs.wait_all()

    # Kubernetes started a second pod on the same volume: it saved the folder, never ran Terraform again.
    dep = studio.get(dep_id)
    assert dep["status"] == "interrupted" and "stopped before the end" in dep["last_error"]
    assert dep["lock_job"] is None and dep["archive_key"]
    log = studio.log(dep_id)
    assert log.count("$ terraform apply") == 1 and "stopped before the end" in log
    assert studio.runs(dep_id)[-1]["status"] == "failed"

    # The saved state is the real one: the lab can be destroyed.
    jobs.reconcile()
    jobs.start(dep_id, "destroy", studio.user_id)
    jobs.wait_all()
    assert studio.get(dep_id)["status"] == "destroyed", studio.get(dep_id)["last_error"]


def test_a_job_out_of_retries_is_recovered_by_the_studio(studio, jobs, cluster, tfvars, monkeypatch):
    cluster.max_attempts = 1  # no retry: the Job ends Failed with the lab still locked
    _kill_pod_once(monkeypatch, "_finish_session")
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)
    jobs.wait_all()
    (failed,) = cluster.jobs
    assert kube.job_state(cluster.jobs[failed]) == "failed"
    assert studio.get(dep_id)["lock_job"] == failed

    messages = jobs.reconcile()
    assert any("did not save run" in m for m in messages), messages
    jobs.wait_all()
    recovery = [n for n in cluster.jobs if n != failed]
    assert len(recovery) == 1
    assert "--recover" in cluster.jobs[recovery[0]]["spec"]["template"]["spec"]["containers"][0]["args"]
    dep = studio.get(dep_id)
    assert dep["status"] == "interrupted" and dep["lock_job"] is None and dep["archive_key"]

    jobs.reconcile()  # both Jobs over, the lab released: everything goes
    assert cluster.jobs == {} and cluster.pvcs == {}


def test_a_lost_pod_after_a_finished_destroy(studio, jobs, cluster, tfvars, monkeypatch):
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)
    jobs.wait_all()
    jobs.reconcile()
    # The destroy worked and the lab's files were deleted; then the pod died before recording it.
    _kill_pod_once(monkeypatch, "_store_log")
    jobs.start(dep_id, "destroy", studio.user_id)
    jobs.wait_all()
    dep = studio.get(dep_id)
    assert dep["status"] == "destroyed" and dep["lock_job"] is None


def test_a_job_that_cannot_be_created_releases_the_lab(studio, jobs, cluster, tfvars):
    cluster.refuse_jobs = True
    dep_id = studio.create_deployment(tfvars("lab1"))
    with pytest.raises(StudioError, match="could not start the Kubernetes Job"):
        jobs.start(dep_id, "apply", studio.user_id)
    dep = studio.get(dep_id)
    assert dep["status"] == "pending" and dep["lock_job"] is None
    assert "admission webhook" in dep["last_error"]
    assert studio.runs(dep_id)[-1]["status"] == "failed"
    assert cluster.pvcs == {}


def test_a_job_that_never_started_is_cleaned_up(studio, jobs, cluster, tfvars, monkeypatch):
    # The Studio stopped right after locking the lab, before creating the Job.
    dep_id = studio.create_deployment(tfvars("lab1"))
    run_id = studio.start_job(dep_id, "apply", "ep-studio-gone")
    assert jobs.reconcile() == []  # it may still be starting
    monkeypatch.setattr(kube, "START_TIMEOUT", timedelta(0))
    assert any("did not save run" in m for m in jobs.reconcile())
    jobs.wait_all()
    dep = studio.get(dep_id)
    assert dep["status"] == "interrupted" and dep["lock_job"] is None
    assert studio.db.get_run(run_id)["status"] == "failed"


def test_destroying_a_never_applied_lab_needs_no_job(studio, jobs, cluster, tfvars):
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "destroy", studio.user_id)
    assert studio.get(dep_id)["status"] == "destroyed"
    assert cluster.jobs == {}


def test_a_busy_lab_gets_no_second_job(studio, jobs, cluster, tfvars):
    cluster.autorun = False
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)
    with pytest.raises(StudioError, match="busy"):
        jobs.start(dep_id, "apply", studio.user_id)
    assert len(cluster.jobs) == 1


def test_a_stopping_job_starts_no_terraform(settings, tmp_path):
    runner.interrupt_terraform()  # what SIGTERM does in `studio job-run`
    log_path = tmp_path / "log"
    with log_path.open("w") as log:
        rc = runner.run_terraform(settings, ["apply"], tmp_path, {}, log)
    assert rc == runner.STOPPED_RC
    assert "not started" in log_path.read_text()


def test_the_kubernetes_runner_needs_postgres_and_s3(settings):
    kube_settings = dataclasses.replace(settings, runner="kubernetes", database_url=None, s3_endpoint=None)
    with pytest.raises(ValueError, match="EP_STUDIO_DATABASE_URL, EP_STUDIO_S3_ENDPOINT too"):
        kube_settings.check_runner()
    with pytest.raises(ValueError, match="'local' or 'kubernetes'"):
        dataclasses.replace(settings, runner="docker").check_runner()
    dataclasses.replace(settings, runner="kubernetes", database_url="postgresql://db/studio",
                        s3_endpoint="http://garage:3900").check_runner()


def test_jobs_run_the_studio_image_by_digest():
    digest = "sha256:" + "a" * 64
    assert kube._image_by_digest("ghcr.io/x/studio:latest", f"ghcr.io/x/studio@{digest}") == f"ghcr.io/x/studio@{digest}"
    assert kube._image_by_digest("ghcr.io/x/studio:latest", f"docker-pullable://ghcr.io/x/studio@{digest}") == \
        f"ghcr.io/x/studio@{digest}"
    assert kube._image_by_digest("ghcr.io/x/studio:latest", None) == "ghcr.io/x/studio:latest"


def test_a_volume_being_deleted_is_deleted_once(studio, jobs, cluster, tfvars, caplog):
    cluster.slow_pvc_deletion = True
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)
    jobs.wait_all()
    with caplog.at_level("INFO", logger="ep_studio.kube"):
        assert jobs.reconcile() == []
        assert jobs.reconcile() == []  # still listed while Kubernetes removes it: left alone
    assert cluster.pvc_deletions == [kube.pvc_name(dep_id, 1)]
    assert "deleted finished Job" in caplog.text


def test_a_volume_left_without_a_job_is_reported(studio, jobs, cluster):
    cluster.create_pvc(kube.pvc_manifest(studio.settings, "hc-00000000", 7))
    assert jobs.reconcile() == ["deleted volume ep-studio-run-hc-00000000-7, left without a Job"]
    assert cluster.pvcs == {}


def test_the_firewall_of_a_running_lab_changes_in_a_job(studio, jobs, cluster, tfvars):
    dep_id = studio.create_deployment(tfvars("lab1"))
    jobs.start(dep_id, "apply", studio.user_id)
    jobs.wait_all()
    jobs.reconcile()
    studio.set_allowed_ips(dep_id, "192.0.2.1")
    jobs.start(dep_id, "firewall", studio.user_id)
    jobs.wait_all()
    dep = studio.get(dep_id)
    assert dep["status"] == "active" and dep["last_error"] is None and dep["lock_job"] is None
    assert '"192.0.2.1/32"' in studio.log(dep_id) and "-target=" in studio.log(dep_id)
    jobs.reconcile()
    assert cluster.jobs == {} and cluster.pvcs == {}

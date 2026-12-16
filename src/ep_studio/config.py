"""Runtime settings, read from environment variables with sensible local defaults."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

DEFAULT_SOURCE = "https://github.com/rancher/harvester-cloud.git"
# Always deploy the latest harvester-cloud main. The exact commit used is recorded per deployment.
SOURCE_REF = "main"


@dataclass(frozen=True)
class Settings:
    # Root folder for everything the Studio stores locally (DB, archives, temporary run dirs).
    home: Path
    # Terraform executable; tests point this at a fake script.
    terraform_bin: str
    # harvester-cloud source: the GitHub repo (default) or, for tests only, a local folder.
    source: str
    # Branch of the source to deploy: always main for now.
    source_ref: str = SOURCE_REF
    # Terraform project inside the source, relative to its root.
    project_subdir: str = "projects/aws"
    # Check AWS credentials with STS (aws CLI) when saving them and before every apply/destroy.
    # Disabled by EP_STUDIO_SKIP_CREDS_VERIFY=1 (tests, demo mode).
    verify_credentials: bool = True
    # Seconds between two TTL checks of `studio web` (destroys expired labs). 0 disables the reaper.
    reaper_interval: int = 60
    # --- web UI login (GitHub OAuth App). All unset = local mode: no login, user `local`, 127.0.0.1 only.
    github_client_id: str | None = None
    github_client_secret: str | None = None  # from the environment / a Kubernetes Secret, never stored
    # Who may log in: members of these teams of this GitHub organisation. Admins see and manage every lab.
    github_org: str | None = None
    github_team: str = "studio-users"
    github_admin_team: str = "studio-admins"
    # External URL of the Studio (e.g. https://studio.example.com) when it runs behind a proxy;
    # used for the OAuth callback and the same-origin check. Default: the URL of the request.
    public_url: str | None = None
    # The Studio's own public IP, added to the lab firewall when a lab sets its allowed IPs (Terraform
    # needs SSH to the lab during the apply). Unset: asked to egress_ip_url before every apply, as
    # harvester-cloud does. Set it (EP_STUDIO_EGRESS_IP) when that answer is not the address AWS sees.
    egress_ip: str | None = None
    egress_ip_url: str = "https://ipv4.icanhazip.com/"
    # --- where the data lives. Unset (CLI, local web UI, demo): a SQLite file and a folder under `home`.
    # On Kubernetes: Postgres (EP_STUDIO_DATABASE_URL, postgresql://...) and an S3 bucket on Garage.
    # The S3 credentials are passed to the S3 client only, never through AWS_* (those are the lab's).
    database_url: str | None = None
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_region: str = "garage"
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    s3_prefix: str = ""  # keys are stored under this prefix ("" = the bucket root)
    # --- where Terraform runs. "local": in the Studio's own process (CLI, local web UI, demo).
    # "kubernetes": every apply/destroy in a Kubernetes Job of its own (EP_STUDIO_RUNNER=kubernetes), so the
    # Studio can restart while labs are being created or destroyed. Needs Postgres and S3: the Jobs are
    # other pods (kube.py).
    runner: str = "local"
    namespace: str | None = None  # the Studio's namespace, where the Jobs go (default: the pod's own)
    job_image: str | None = None  # default: the Studio pod's own image, by digest
    # The volume each Job works on (Terraform's folder, until it is saved). Default StorageClass if unset.
    job_storage_class: str | None = None
    job_volume_size: str = "5Gi"
    # Permissions boundary of the IAM role harvester-cloud creates for VM Import (<prefix>-vmimport), used
    # only when the run has an IAM user's key (not SSO keys): the name of a policy each user of such a key
    # creates once in their AWS account (docs/aws-identity.md). That key may create the role only with this
    # boundary, so a stolen key cannot make itself an all-powerful role. Empty (EP_STUDIO_VMIMPORT_BOUNDARY=""):
    # the role is always created as harvester-cloud does.
    vmimport_boundary: str = "ep-studio-vmimport-boundary"
    # Demo mode only (scripts/dev-ui.sh): a fake GitHub served by the Studio itself, localhost only.
    fake_github: bool = False
    # The web UI without GitHub login is a demo: fake Terraform, no AWS, its own data folder.
    # Set only by demo_settings(); the CLI is never a demo.
    demo: bool = False

    @property
    def auth_mode(self) -> str:
        """"github" (login required), "fake" (demo login) or "local" (no login, single local user)."""
        if self.fake_github:
            return "fake"
        if self.github_client_id or self.github_client_secret or self.github_org:
            return "github"
        return "local"

    @property
    def database(self) -> Path | str:
        """What Database() opens: the Postgres URL if set, else the SQLite file."""
        return self.database_url or self.db_path

    def check_runner(self) -> None:
        """Refuse a Kubernetes runner the Jobs could not work with."""
        if self.runner not in ("local", "kubernetes"):
            raise ValueError(f"EP_STUDIO_RUNNER must be 'local' or 'kubernetes', not {self.runner!r}")
        if self.runner == "kubernetes":
            missing = [name for name, value in (("EP_STUDIO_DATABASE_URL", self.database_url),
                                                ("EP_STUDIO_S3_ENDPOINT", self.s3_endpoint)) if not value]
            if missing:
                raise ValueError(f"EP_STUDIO_RUNNER=kubernetes needs {', '.join(missing)} too: the Jobs are "
                                 "other pods, they reach the data through Postgres and S3")

    def check_auth(self) -> None:
        """Refuse half-configured login settings: a typo must not silently open the UI to everybody."""
        if self.fake_github and (self.github_client_id or self.github_client_secret):
            raise ValueError("EP_STUDIO_FAKE_GITHUB is for the demo: unset it or the EP_STUDIO_GITHUB_* variables")
        if self.auth_mode == "github":
            missing = [name for name, value in (("EP_STUDIO_GITHUB_CLIENT_ID", self.github_client_id),
                                                ("EP_STUDIO_GITHUB_CLIENT_SECRET", self.github_client_secret),
                                                ("EP_STUDIO_GITHUB_ORG", self.github_org)) if not value]
            if missing:
                raise ValueError(f"GitHub login is half configured: set {', '.join(missing)} too")

    @property
    def db_path(self) -> Path:
        return self.home / "studio.db"

    @property
    def master_key_file(self) -> Path:
        return self.home / "master.key"

    @property
    def storage_dir(self) -> Path:
        # Encrypted blobs (workdir archives, logs), when no S3 bucket is configured.
        return self.home / "storage"

    @property
    def runs_dir(self) -> Path:
        # Plaintext workdirs, only while Terraform is running.
        return self.home / "runs"

    @property
    def live_logs_dir(self) -> Path:
        # Plaintext logs, only while Terraform is running.
        return self.home / "live-logs"

    @property
    def cache_dir(self) -> Path:
        return self.home / "cache"

    @property
    def plugin_cache_dir(self) -> Path:
        # Shared Terraform provider cache, so each run does not re-download ~1 GB of providers.
        return self.cache_dir / "terraform-plugins"


FAKE_TERRAFORM = Path(__file__).parent / "fake_terraform.py"
DEFAULT_DEMO_HOME = Path.home() / ".ep-studio-dev"


def demo_settings(settings: Settings) -> Settings:
    """The same settings, turned into a harmless demo: nothing real can be created.

    - its own data folder (EP_STUDIO_DEMO_HOME, default ~/.ep-studio-dev), never the real one:
      a fake destroy of a real lab would mark it destroyed while it keeps running (and costing) on AWS;
    - always the fake Terraform shipped with the Studio, whatever EP_STUDIO_TERRAFORM_BIN says;
    - no AWS credentials check: any text is accepted as credentials;
    - no lookup of the public IP: a documentation address stands for it.
    """
    home = Path(os.environ.get("EP_STUDIO_DEMO_HOME") or DEFAULT_DEMO_HOME).expanduser()
    if home.resolve() == settings.home.resolve():
        raise ValueError(f"the demo needs its own data folder, not {home}: set EP_STUDIO_DEMO_HOME to another one")
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    wrapper = home / "fake-terraform"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_TERRAFORM}" "$@"\n')
    wrapper.chmod(0o755)
    return replace(settings, home=home, terraform_bin=str(wrapper), verify_credentials=False, demo=True,
                   egress_ip=settings.egress_ip or "192.0.2.1", database_url=None, s3_endpoint=None,
                   runner="local")


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Build Settings from EP_STUDIO_* environment variables (of this process, or `environ`)."""
    env = os.environ if environ is None else environ
    home = Path(env.get("EP_STUDIO_HOME", Path.home() / ".ep-studio")).expanduser()
    return Settings(
        home=home,
        terraform_bin=env.get("EP_STUDIO_TERRAFORM_BIN", "terraform"),
        source=env.get("EP_STUDIO_SOURCE", DEFAULT_SOURCE),
        verify_credentials=not env.get("EP_STUDIO_SKIP_CREDS_VERIFY"),
        reaper_interval=int(env.get("EP_STUDIO_REAPER_INTERVAL", "60")),
        github_client_id=env.get("EP_STUDIO_GITHUB_CLIENT_ID") or None,
        github_client_secret=env.get("EP_STUDIO_GITHUB_CLIENT_SECRET") or None,
        github_org=env.get("EP_STUDIO_GITHUB_ORG") or None,
        github_team=env.get("EP_STUDIO_GITHUB_TEAM") or "studio-users",
        github_admin_team=env.get("EP_STUDIO_GITHUB_ADMIN_TEAM") or "studio-admins",
        egress_ip=env.get("EP_STUDIO_EGRESS_IP") or None,
        public_url=(env.get("EP_STUDIO_PUBLIC_URL") or "").rstrip("/") or None,
        fake_github=env.get("EP_STUDIO_FAKE_GITHUB", "") not in ("", "0"),
        database_url=env.get("EP_STUDIO_DATABASE_URL") or None,
        s3_endpoint=env.get("EP_STUDIO_S3_ENDPOINT") or None,
        s3_bucket=env.get("EP_STUDIO_S3_BUCKET") or None,
        s3_region=env.get("EP_STUDIO_S3_REGION") or "garage",
        s3_access_key_id=env.get("EP_STUDIO_S3_ACCESS_KEY_ID") or None,
        s3_secret_access_key=env.get("EP_STUDIO_S3_SECRET_ACCESS_KEY") or None,
        s3_prefix=env.get("EP_STUDIO_S3_PREFIX") or "",
        runner=env.get("EP_STUDIO_RUNNER") or "local",
        namespace=env.get("EP_STUDIO_NAMESPACE") or None,
        job_image=env.get("EP_STUDIO_JOB_IMAGE") or None,
        job_storage_class=env.get("EP_STUDIO_JOB_STORAGE_CLASS") or None,
        job_volume_size=env.get("EP_STUDIO_JOB_VOLUME_SIZE") or "5Gi",
        vmimport_boundary=env.get("EP_STUDIO_VMIMPORT_BOUNDARY", "ep-studio-vmimport-boundary").strip(),
    )

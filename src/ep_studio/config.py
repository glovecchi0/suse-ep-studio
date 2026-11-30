"""Runtime settings, read from environment variables with sensible local defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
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

    @property
    def db_path(self) -> Path:
        return self.home / "studio.db"

    @property
    def master_key_file(self) -> Path:
        return self.home / "master.key"

    @property
    def storage_dir(self) -> Path:
        # Encrypted blobs (workdir archives, logs). Will be replaced by S3 later.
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


def load_settings() -> Settings:
    """Build Settings from EP_STUDIO_* environment variables."""
    home = Path(os.environ.get("EP_STUDIO_HOME", Path.home() / ".ep-studio")).expanduser()
    return Settings(
        home=home,
        terraform_bin=os.environ.get("EP_STUDIO_TERRAFORM_BIN", "terraform"),
        source=os.environ.get("EP_STUDIO_SOURCE", DEFAULT_SOURCE),
        verify_credentials=not os.environ.get("EP_STUDIO_SKIP_CREDS_VERIFY"),
        reaper_interval=int(os.environ.get("EP_STUDIO_REAPER_INTERVAL", "60")),
    )

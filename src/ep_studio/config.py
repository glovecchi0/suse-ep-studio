"""Runtime settings, read from environment variables with sensible local defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SOURCE = "https://github.com/rancher/harvester-cloud.git"


@dataclass(frozen=True)
class Settings:
    # Root folder for everything the Studio stores locally (DB, archives, temporary run dirs).
    home: Path
    # Terraform executable; tests point this at a fake script.
    terraform_bin: str
    # harvester-cloud source: a git URL or a local checkout path.
    source: str
    # Branch, tag or commit of the source to deploy.
    source_ref: str
    # Terraform project inside the source, relative to its root.
    project_subdir: str = "projects/aws"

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
        source_ref=os.environ.get("EP_STUDIO_SOURCE_REF", "main"),
    )

"""Fetch the harvester-cloud source code into a deployment workdir.

Only `modules/` and `projects/` are copied: the projects reference modules via
`../../modules/...`, everything else (docs, images) would just bloat archives.
The copy is part of the encrypted archive, so destroy always runs with the very
same code that created the resources, even if upstream changed meanwhile.
"""

from __future__ import annotations

import shutil
import subprocess
import tarfile
from pathlib import Path

from .config import Settings

INCLUDE = ("modules", "projects")
IGNORE = shutil.ignore_patterns(".terraform", "*.tfstate", "*.tfstate.*", "*.tfvars", "*.pem", "*_kube_config.yml")


class SourceError(Exception):
    pass


def _git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SourceError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def prepare_source(settings: Settings, dest: Path) -> str:
    """Copy the source into `dest` and return the commit it came from ("local" if unknown)."""
    dest.mkdir(parents=True, exist_ok=True)
    local = Path(settings.source).expanduser()
    if local.is_dir():
        return _copy_local(local, dest)
    return _copy_from_git(settings, dest)


def _copy_local(src: Path, dest: Path) -> str:
    for name in INCLUDE:
        if not (src / name).is_dir():
            raise SourceError(f"{src} does not look like harvester-cloud: missing {name}/")
        shutil.copytree(src / name, dest / name, ignore=IGNORE)
    try:
        return _git("rev-parse", "HEAD", cwd=src)
    except (SourceError, FileNotFoundError):
        return "local"


def _copy_from_git(settings: Settings, dest: Path) -> str:
    # Keep one clone in the cache and only fetch updates, instead of cloning on every deploy.
    mirror = settings.cache_dir / "source"
    if not (mirror / ".git").exists():
        mirror.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--quiet", settings.source, str(mirror))
    else:
        _git("fetch", "--quiet", "--tags", "--force", "origin", cwd=mirror)

    commit = None
    for candidate in (f"origin/{settings.source_ref}", settings.source_ref):
        try:
            commit = _git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", cwd=mirror)
            break
        except SourceError:
            continue
    if not commit:
        raise SourceError(f"ref {settings.source_ref!r} not found in {settings.source}")

    # `git archive` exports exactly that commit, without the .git folder.
    proc = subprocess.Popen(["git", "archive", commit, *INCLUDE], cwd=mirror, stdout=subprocess.PIPE)
    assert proc.stdout is not None
    with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
        tar.extractall(dest, filter="data")
    if proc.wait() != 0:
        raise SourceError("git archive failed")
    return commit

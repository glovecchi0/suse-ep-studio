"""Run Terraform as a subprocess and stream its output line by line."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from .config import Settings

LineCallback = Callable[[str], None]

# The Terraform processes running now, so a stop of the whole process (a Kubernetes Job's pod receiving
# SIGTERM) can ask them to stop gracefully, as Ctrl-C does in a terminal.
_RUNNING: set[subprocess.Popen] = set()
_RUNNING_LOCK = threading.Lock()
_STOPPING = threading.Event()

# Exit code reported for a Terraform that was not started because the process is stopping.
STOPPED_RC = 130


def interrupt_terraform() -> None:
    """Stop: send SIGINT to the running Terraform processes (they stop cleanly and write their state), and
    start no new one. What Terraform left is then saved as after any failed run."""
    _STOPPING.set()
    with _RUNNING_LOCK:
        procs = list(_RUNNING)
    for proc in procs:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)


def build_env(settings: Settings, extra: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    # Drop any AWS identity of the machine: only the user's stored credentials must be used.
    # Drop the Studio's own settings too: they hold its secrets (master key, GitHub, database, S3),
    # which Terraform and the lab's scripts must never see.
    for key in list(env):
        if key.startswith(("AWS_", "EP_STUDIO_")):
            del env[key]
    settings.plugin_cache_dir.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "TF_IN_AUTOMATION": "1",
            "TF_INPUT": "0",
            "TF_PLUGIN_CACHE_DIR": str(settings.plugin_cache_dir),
            "CHECKPOINT_DISABLE": "1",
        }
    )
    env.update(extra)
    return env


def run_terraform(
    settings: Settings,
    args: list[str],
    cwd: Path,
    env: dict[str, str],
    log: TextIO,
    on_line: LineCallback | None = None,
) -> int:
    """Run `terraform <args>`, write every output line to `log` (and `on_line`), return the exit code.

    On Ctrl-C, Terraform receives the same SIGINT and stops gracefully, saving
    its state; we wait for it to finish before re-raising, so the caller can
    still archive the workdir.
    """
    header = f"$ terraform {' '.join(args)}\n"
    log.write(header)
    log.flush()
    if on_line:
        on_line(header.rstrip("\n"))
    if _STOPPING.is_set():
        log.write("# not started: the Studio's Job is stopping\n")
        log.flush()
        return STOPPED_RC

    proc = subprocess.Popen(
        [settings.terraform_bin, *args],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    with _RUNNING_LOCK:
        _RUNNING.add(proc)
    try:
        for line in proc.stdout:
            log.write(line)
            log.flush()
            if on_line:
                on_line(line.rstrip("\n"))
        return proc.wait()
    except KeyboardInterrupt:
        proc.wait()
        raise
    finally:
        with _RUNNING_LOCK:
            _RUNNING.discard(proc)
        proc.stdout.close()  # the pipe to Terraform's output, once it has exited


def terraform_output_json(settings: Settings, cwd: Path, env: dict[str, str]) -> dict:
    """Return `terraform output -json`. Not logged: it contains sensitive values in clear text."""
    result = subprocess.run(
        [settings.terraform_bin, "output", "-json", "-no-color"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return {}
    return json.loads(result.stdout or "{}")

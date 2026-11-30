"""Metadata database (SQLite now, Postgres later).

Holds who owns which deployment, its status, the lock, and pointers to the
encrypted blobs in storage. Secrets are stored only as ciphertext.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

LOCAL_USER_ID = "local"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS credentials (
    user_id     TEXT NOT NULL REFERENCES users(id),
    provider    TEXT NOT NULL,
    ciphertext  BLOB NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (user_id, provider)
);

CREATE TABLE IF NOT EXISTS deployments (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    name           TEXT NOT NULL,
    provider       TEXT NOT NULL,
    prefix         TEXT,
    region         TEXT,
    status         TEXT NOT NULL,
    source_ref     TEXT NOT NULL,
    source_commit  TEXT,
    wrapped_dek    BLOB NOT NULL,
    archive_key    TEXT,
    outputs        BLOB,
    lock_pid       INTEGER,
    locked_at      TEXT,
    last_error     TEXT,
    expires_at     TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id  TEXT NOT NULL REFERENCES deployments(id),
    action         TEXT NOT NULL,
    status         TEXT NOT NULL,
    log_key        TEXT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT
);
"""

# Columns added after the first release, created on existing databases by init_schema: (table, column, type).
MIGRATIONS = (
    # TTL: when the lab is destroyed automatically. NULL = never (labs created before the TTL existed).
    ("deployments", "expires_at", "TEXT"),
)

# Statuses in which cloud resources may still exist.
LIVE_STATUSES = ("pending", "applying", "active", "failed", "destroying", "destroy_failed", "interrupted")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit, every statement is its own transaction.
        # check_same_thread=False: the web server may use one Engine from different worker
        # threads, but never concurrently (each request/job/stream has its own Engine).
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 5000")

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA)
        for table, column, sql_type in MIGRATIONS:
            existing = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
        self.conn.execute(
            "INSERT OR IGNORE INTO users (id, name, created_at) VALUES (?, ?, ?)",
            (LOCAL_USER_ID, "Local user", now()),
        )

    def close(self) -> None:
        self.conn.close()

    # --- credentials -------------------------------------------------------

    def set_credentials(self, user_id: str, provider: str, ciphertext: bytes) -> None:
        self.conn.execute(
            "INSERT INTO credentials (user_id, provider, ciphertext, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_id, provider) DO UPDATE SET ciphertext = excluded.ciphertext, "
            "updated_at = excluded.updated_at",
            (user_id, provider, ciphertext, now()),
        )

    def get_credentials(self, user_id: str, provider: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM credentials WHERE user_id = ? AND provider = ?", (user_id, provider)
        ).fetchone()

    # --- deployments -------------------------------------------------------

    def insert_deployment(self, **fields: object) -> None:
        fields.setdefault("created_at", now())
        fields.setdefault("updated_at", fields["created_at"])
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        self.conn.execute(f"INSERT INTO deployments ({cols}) VALUES ({marks})", tuple(fields.values()))

    def update_deployment(self, deployment_id: str, **fields: object) -> None:
        fields["updated_at"] = now()
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE deployments SET {sets} WHERE id = ?", (*fields.values(), deployment_id))

    def get_deployment(self, deployment_id: str, user_id: str) -> sqlite3.Row | None:
        # Always scoped by user: a user can never see another user's deployment.
        return self.conn.execute(
            "SELECT * FROM deployments WHERE id = ? AND user_id = ?", (deployment_id, user_id)
        ).fetchone()

    def list_deployments(self, user_id: str, include_destroyed: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM deployments WHERE user_id = ?"
        if not include_destroyed:
            sql += " AND status != 'destroyed'"
        return self.conn.execute(sql + " ORDER BY created_at DESC", (user_id,)).fetchall()

    def find_live_by_prefix(self, user_id: str, prefix: str | None, region: str | None) -> sqlite3.Row | None:
        marks = ", ".join("?" for _ in LIVE_STATUSES)
        return self.conn.execute(
            f"SELECT * FROM deployments WHERE user_id = ? AND prefix IS ? AND region IS ? AND status IN ({marks})",
            (user_id, prefix, region, *LIVE_STATUSES),
        ).fetchone()

    def expired_deployments(self, user_id: str, at: str, statuses: tuple[str, ...]) -> list[sqlite3.Row]:
        """Deployments of the user whose TTL ended at or before `at` (ISO UTC), in one of `statuses`."""
        marks = ", ".join("?" for _ in statuses)
        return self.conn.execute(
            f"SELECT * FROM deployments WHERE user_id = ? AND expires_at IS NOT NULL AND expires_at <= ? "
            f"AND status IN ({marks}) ORDER BY expires_at",
            (user_id, at, *statuses),
        ).fetchall()

    def locked_deployments(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM deployments WHERE lock_pid IS NOT NULL").fetchall()

    # --- locking -----------------------------------------------------------

    def try_lock(self, deployment_id: str, pid: int) -> bool:
        """Atomically take the lock. Only one Terraform operation per deployment at a time."""
        cur = self.conn.execute(
            "UPDATE deployments SET lock_pid = ?, locked_at = ? WHERE id = ? AND lock_pid IS NULL",
            (pid, now(), deployment_id),
        )
        return cur.rowcount == 1

    def unlock(self, deployment_id: str) -> None:
        self.conn.execute("UPDATE deployments SET lock_pid = NULL, locked_at = NULL WHERE id = ?", (deployment_id,))

    # --- runs --------------------------------------------------------------

    def start_run(self, deployment_id: str, action: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (deployment_id, action, status, started_at) VALUES (?, ?, 'running', ?)",
            (deployment_id, action, now()),
        )
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, log_key: str | None) -> None:
        self.conn.execute(
            "UPDATE runs SET status = ?, log_key = ?, finished_at = ? WHERE id = ?",
            (status, log_key, now(), run_id),
        )

    def list_runs(self, deployment_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM runs WHERE deployment_id = ? ORDER BY id", (deployment_id,)
        ).fetchall()

    def get_run(self, run_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

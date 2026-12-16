"""Metadata database: SQLite (a file: the CLI, the local web UI, the demo) or Postgres (Kubernetes).

Holds who owns which deployment, its status, the lock, and pointers to the
encrypted blobs in storage. Secrets are stored only as ciphertext.

The queries are written once, in SQL both understand (`?` placeholders, ON CONFLICT, RETURNING,
IS NOT DISTINCT FROM); Connection translates the placeholders for Postgres, and init_schema swaps in
the schema's two differences (binary type, auto-increment id).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# A result row: sqlite3.Row or a dict (Postgres). Both give row["column"] and row.keys().
Row = Mapping[str, Any]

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

-- Web UI login sessions (GitHub). Only a SHA-256 hash of the cookie value is stored, so a copy of
-- the database cannot be used to log in. is_admin is decided at login from the GitHub team.
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id),
    is_admin    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id             SERIAL_PK,
    deployment_id  TEXT NOT NULL REFERENCES deployments(id),
    action         TEXT NOT NULL,
    status         TEXT NOT NULL,
    log_key        TEXT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT
);

-- The log of a run while it is going, when Terraform runs in a Kubernetes Job (another pod): the Job
-- appends pieces of it here, encrypted with the lab's key, and the Studio shows them live. Deleted
-- when the run ends, once the whole log is stored (encrypted) with the lab's other files.
CREATE TABLE IF NOT EXISTS log_chunks (
    run_id  BIGINT NOT NULL REFERENCES runs(id),
    seq     INTEGER NOT NULL,
    data    BLOB NOT NULL,
    PRIMARY KEY (run_id, seq)
);
"""

# Columns added after the first release, created on existing databases by init_schema: (table, column, type).
MIGRATIONS = (
    # TTL: when the lab is destroyed automatically. NULL = never (labs created before the TTL existed).
    ("deployments", "expires_at", "TEXT"),
    # GitHub login of web users (NULL for the local user). Users are keyed by GitHub's numeric id.
    ("users", "login", "TEXT"),
    # Who started a run: the owner, an admin (another user id) or the TTL reaper. NULL on old runs.
    ("runs", "started_by", "TEXT"),
    # The Kubernetes Job running Terraform on the lab, when the lock is held by one (lock_pid is then NULL).
    ("deployments", "lock_job", "TEXT"),
)

# Statuses in which cloud resources may still exist.
LIVE_STATUSES = ("pending", "applying", "active", "updating", "failed", "destroying", "destroy_failed", "interrupted")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def is_postgres_url(target: object) -> bool:
    return isinstance(target, str) and target.startswith(("postgresql://", "postgres://"))


class Connection:
    """The one place that knows which database is behind: `?` placeholders become `%s` for Postgres.

    Every statement is its own transaction (autocommit), on both.
    """

    def __init__(self, target: Path | str) -> None:
        self.postgres = is_postgres_url(target)
        if self.postgres:
            import psycopg
            from psycopg.rows import dict_row

            self.raw = psycopg.connect(str(target), autocommit=True, row_factory=dict_row)
        else:
            path = Path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            # isolation_level=None: autocommit. check_same_thread=False: the web server may use one
            # Engine from different worker threads, but never concurrently (each request/job/stream
            # has its own Engine).
            self.raw = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            self.raw.row_factory = sqlite3.Row
            self.raw.execute("PRAGMA foreign_keys = ON")
            self.raw.execute("PRAGMA busy_timeout = 5000")

    def execute(self, sql: str, params: Sequence[object] = ()):
        if self.postgres:
            return self.raw.execute(sql.replace("?", "%s"), tuple(params))
        return self.raw.execute(sql, tuple(params))

    def executescript(self, script: str) -> None:
        if self.postgres:
            self.raw.execute(script)  # several statements and no parameters: psycopg allows it
        else:
            self.raw.executescript(script)

    def close(self) -> None:
        self.raw.close()


class Database:
    def __init__(self, target: Path | str) -> None:
        """`target`: a SQLite file path, or a postgresql:// URL (see Settings.database)."""
        self.conn = Connection(target)

    @property
    def postgres(self) -> bool:
        return self.conn.postgres

    def init_schema(self) -> None:
        if self.postgres:
            schema = re.sub(r"\bBLOB\b", "BYTEA", SCHEMA)
            schema = schema.replace("SERIAL_PK", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
            self.conn.executescript(schema)
            for table, column, sql_type in MIGRATIONS:
                sql_type = re.sub(r"\bBLOB\b", "BYTEA", sql_type)
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {sql_type}")
        else:
            self.conn.executescript(SCHEMA.replace("SERIAL_PK", "INTEGER PRIMARY KEY AUTOINCREMENT"))
            for table, column, sql_type in MIGRATIONS:
                existing = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
                if column not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
        self.conn.execute(
            "INSERT INTO users (id, name, created_at) VALUES (?, ?, ?) ON CONFLICT (id) DO NOTHING",
            (LOCAL_USER_ID, "Local user", now()),
        )

    def close(self) -> None:
        self.conn.close()

    def get_meta(self, key: str) -> bytes | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return bytes(row["value"]) if row else None

    def set_meta(self, key: str, value: bytes) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # --- users and login sessions -----------------------------------------

    def upsert_user(self, user_id: str, name: str, login: str | None) -> None:
        self.conn.execute(
            "INSERT INTO users (id, name, login, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET name = excluded.name, login = excluded.login",
            (user_id, name, login, now()),
        )

    def user_login(self, user_id: str) -> str:
        """GitHub login of a user, for display (the id itself for the local user)."""
        row = self.conn.execute("SELECT coalesce(login, id) AS login FROM users WHERE id = ?", (user_id,)).fetchone()
        return row["login"] if row else user_id

    def create_session(self, token_hash: str, user_id: str, is_admin: bool, expires_at: str) -> None:
        self.conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now(),))  # housekeeping
        self.conn.execute(
            "INSERT INTO sessions (token_hash, user_id, is_admin, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (token_hash, user_id, int(is_admin), now(), expires_at),
        )

    def get_session(self, token_hash: str) -> Row | None:
        """A session that has not expired yet, with its user's login and name."""
        return self.conn.execute(
            "SELECT s.*, u.login, u.name FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ?",
            (token_hash, now()),
        ).fetchone()

    def delete_session(self, token_hash: str) -> None:
        self.conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def list_sessions(self) -> list[Row]:
        return self.conn.execute(
            "SELECT s.user_id, s.is_admin, s.created_at, s.expires_at, u.login FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.expires_at > ? ORDER BY s.created_at",
            (now(),),
        ).fetchall()

    def delete_sessions(self, login: str | None = None) -> int:
        """Log out one GitHub user (by login) or, with login=None, everybody. Returns how many sessions."""
        if login is None:
            return self.conn.execute("DELETE FROM sessions").rowcount
        return self.conn.execute(
            "DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE lower(login) = lower(?))", (login,)
        ).rowcount

    # --- credentials -------------------------------------------------------

    def set_credentials(self, user_id: str, provider: str, ciphertext: bytes) -> None:
        self.conn.execute(
            "INSERT INTO credentials (user_id, provider, ciphertext, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_id, provider) DO UPDATE SET ciphertext = excluded.ciphertext, "
            "updated_at = excluded.updated_at",
            (user_id, provider, ciphertext, now()),
        )

    def get_credentials(self, user_id: str, provider: str) -> Row | None:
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

    def get_deployment(self, deployment_id: str, user_id: str) -> Row | None:
        # Always scoped by user: a user can never see another user's deployment.
        return self.conn.execute(
            "SELECT * FROM deployments WHERE id = ? AND user_id = ?", (deployment_id, user_id)
        ).fetchone()

    def deployment_owner(self, deployment_id: str) -> str | None:
        """Only for the web layer's access check (owner or admin): who owns a deployment."""
        row = self.conn.execute("SELECT user_id FROM deployments WHERE id = ?", (deployment_id,)).fetchone()
        return row["user_id"] if row else None

    def list_all_deployments(self, include_destroyed: bool = False) -> list[Row]:
        """Every user's deployments, with the owner's login (admin view)."""
        sql = ("SELECT d.*, coalesce(u.login, u.id) AS owner_login FROM deployments d "
               "JOIN users u ON u.id = d.user_id")
        if not include_destroyed:
            sql += " WHERE d.status != 'destroyed'"
        return self.conn.execute(sql + " ORDER BY d.created_at DESC").fetchall()

    def users_with_expired(self, at: str, statuses: tuple[str, ...]) -> list[str]:
        """Users owning at least one deployment whose TTL ended (for the reaper, which serves everybody)."""
        marks = ", ".join("?" for _ in statuses)
        rows = self.conn.execute(
            f"SELECT DISTINCT user_id FROM deployments WHERE expires_at IS NOT NULL AND expires_at <= ? "
            f"AND status IN ({marks}) ORDER BY user_id",
            (at, *statuses),
        ).fetchall()
        return [r["user_id"] for r in rows]

    def list_deployments(self, user_id: str, include_destroyed: bool = False) -> list[Row]:
        sql = "SELECT * FROM deployments WHERE user_id = ?"
        if not include_destroyed:
            sql += " AND status != 'destroyed'"
        return self.conn.execute(sql + " ORDER BY created_at DESC", (user_id,)).fetchall()

    def find_live_by_prefix(self, user_id: str, prefix: str | None, region: str | None) -> Row | None:
        marks = ", ".join("?" for _ in LIVE_STATUSES)
        return self.conn.execute(
            f"SELECT * FROM deployments WHERE user_id = ? AND prefix IS NOT DISTINCT FROM ? "
            f"AND region IS NOT DISTINCT FROM ? AND status IN ({marks})",
            (user_id, prefix, region, *LIVE_STATUSES),
        ).fetchone()

    def expired_deployments(self, user_id: str, at: str, statuses: tuple[str, ...]) -> list[Row]:
        """Deployments of the user whose TTL ended at or before `at` (ISO UTC), in one of `statuses`."""
        marks = ", ".join("?" for _ in statuses)
        return self.conn.execute(
            f"SELECT * FROM deployments WHERE user_id = ? AND expires_at IS NOT NULL AND expires_at <= ? "
            f"AND status IN ({marks}) ORDER BY expires_at",
            (user_id, at, *statuses),
        ).fetchall()

    def locked_deployments(self) -> list[Row]:
        """Locked by a process of this machine (CLI, local web UI). Not the ones a Kubernetes Job holds."""
        return self.conn.execute("SELECT * FROM deployments WHERE lock_pid IS NOT NULL").fetchall()

    def job_locked_deployments(self) -> list[Row]:
        """Locked by a Kubernetes Job (Terraform running, or its pod stopped before the end)."""
        return self.conn.execute("SELECT * FROM deployments WHERE lock_job IS NOT NULL").fetchall()

    # --- locking -----------------------------------------------------------

    def try_lock(self, deployment_id: str, pid: int | None = None, job: str | None = None) -> bool:
        """Atomically take the lock, for a process (`pid`) or a Kubernetes Job (`job`, its name).

        Only one Terraform operation per deployment at a time.
        """
        cur = self.conn.execute(
            "UPDATE deployments SET lock_pid = ?, lock_job = ?, locked_at = ? "
            "WHERE id = ? AND lock_pid IS NULL AND lock_job IS NULL",
            (pid, job, now(), deployment_id),
        )
        return cur.rowcount == 1

    def move_lock(self, deployment_id: str, old_job: str, new_job: str) -> bool:
        """Hand a Job's lock to another Job (the one that saves what the first left behind)."""
        cur = self.conn.execute(
            "UPDATE deployments SET lock_job = ?, locked_at = ? WHERE id = ? AND lock_job = ?",
            (new_job, now(), deployment_id, old_job),
        )
        return cur.rowcount == 1

    def unlock(self, deployment_id: str) -> None:
        self.conn.execute(
            "UPDATE deployments SET lock_pid = NULL, lock_job = NULL, locked_at = NULL WHERE id = ?", (deployment_id,)
        )

    # --- runs --------------------------------------------------------------

    def start_run(self, deployment_id: str, action: str, started_by: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (deployment_id, action, status, started_at, started_by) "
            "VALUES (?, ?, 'running', ?, ?) RETURNING id",
            (deployment_id, action, now(), started_by),
        )
        return int(cur.fetchone()["id"])

    def finish_run(self, run_id: int, status: str, log_key: str | None) -> None:
        self.conn.execute(
            "UPDATE runs SET status = ?, log_key = ?, finished_at = ? WHERE id = ?",
            (status, log_key, now(), run_id),
        )

    def list_runs(self, deployment_id: str) -> list[Row]:
        # started_by_login: GitHub login of whoever started the run (or the raw value: 'local', 'ttl-reaper').
        return self.conn.execute(
            "SELECT r.*, coalesce(u.login, r.started_by) AS started_by_login FROM runs r "
            "LEFT JOIN users u ON u.id = r.started_by WHERE r.deployment_id = ? ORDER BY r.id",
            (deployment_id,),
        ).fetchall()

    def running_run(self, deployment_id: str) -> Row | None:
        """The run in progress on a deployment, if any (there is at most one: the lock)."""
        return self.conn.execute(
            "SELECT * FROM runs WHERE deployment_id = ? AND status = 'running' ORDER BY id DESC", (deployment_id,)
        ).fetchone()

    def lock_of(self, deployment_id: str) -> Row | None:
        return self.conn.execute(
            "SELECT lock_pid, lock_job FROM deployments WHERE id = ?", (deployment_id,)
        ).fetchone()

    def get_run(self, run_id: int) -> Row | None:
        return self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

    # --- live log of a run in a Kubernetes Job ---------------------------------

    def append_log_chunk(self, run_id: int, seq: int, data: bytes) -> None:
        self.conn.execute("INSERT INTO log_chunks (run_id, seq, data) VALUES (?, ?, ?)", (run_id, seq, data))

    def log_chunks(self, run_id: int, after_seq: int = -1) -> list[Row]:
        return self.conn.execute(
            "SELECT seq, data FROM log_chunks WHERE run_id = ? AND seq > ? ORDER BY seq", (run_id, after_seq)
        ).fetchall()

    def delete_log_chunks(self, run_id: int) -> None:
        self.conn.execute("DELETE FROM log_chunks WHERE run_id = ?", (run_id,))


def is_locked(dep: Row) -> bool:
    """A Terraform operation holds the lab: a process of this machine, or a Kubernetes Job."""
    return dep["lock_pid"] is not None or dep["lock_job"] is not None

"""SQLite persistence for jobs, attempts and verification records."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    prefixes_json TEXT NOT NULL,
    max_attempts INTEGER NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    status TEXT NOT NULL,
    baseline_fingerprint_json TEXT,
    shortest_json TEXT,
    verification_json TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    seq INTEGER NOT NULL,
    phase TEXT NOT NULL,
    sequence_json TEXT NOT NULL,
    verdict TEXT NOT NULL,
    target_ran INTEGER NOT NULL,
    target_outcome TEXT,
    fingerprint_json TEXT,
    return_code INTEGER,
    duration_ms INTEGER,
    workdir TEXT,
    output TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ci_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_job_id INTEGER,
    sequence_json TEXT NOT NULL,
    forbidden_json TEXT NOT NULL DEFAULT '[]',
    process_limit INTEGER NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    status TEXT NOT NULL,
    plan_json TEXT,
    conflict_json TEXT,
    note TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ci_batch_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES ci_batches(id),
    group_index INTEGER NOT NULL,
    label TEXT NOT NULL,
    cases_json TEXT NOT NULL,
    status TEXT NOT NULL,
    pid INTEGER,
    duration_ms INTEGER,
    started_at TEXT,
    finished_at TEXT,
    workdir TEXT,
    result_json TEXT,
    output TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(batch_id, group_index)
);
"""

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with _lock, connect() as conn:
        conn.executescript(_SCHEMA)


def create_job(target: str, prefixes: list[str], max_attempts: int,
               timeout_seconds: int) -> int:
    with _lock, connect() as conn:
        cur = conn.execute(
            """INSERT INTO jobs(target, prefixes_json, max_attempts, timeout_seconds,
                                status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'queued', ?, ?)""",
            (target, json.dumps(prefixes), max_attempts, timeout_seconds,
             _now(), _now()),
        )
        return cur.lastrowid


def get_job(job_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def list_jobs(limit: int = 50) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()


def list_attempts(job_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM attempts WHERE job_id=? ORDER BY seq", (job_id,)
        ).fetchall()


def add_attempt(job_id: int, seq: int, phase: str, sequence: list[str],
                record: dict) -> None:
    with _lock, connect() as conn:
        conn.execute(
            """INSERT INTO attempts(job_id, seq, phase, sequence_json, verdict,
                                    target_ran, target_outcome, fingerprint_json,
                                    return_code, duration_ms, workdir, output,
                                    created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id, seq, phase, json.dumps(sequence), record["verdict"],
                1 if record.get("target_ran") else 0,
                record.get("target_outcome"),
                json.dumps(record.get("fingerprint"))
                if record.get("fingerprint") else None,
                record.get("return_code"), record.get("duration_ms"),
                record.get("workdir"), record.get("output"), _now(),
            ),
        )


def update_job(job_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    assignments = ", ".join(f"{k}=?" for k in fields)
    # Callers pass *_json fields already serialized; store them as-is.
    values = list(fields.values())
    values.append(job_id)
    with _lock, connect() as conn:
        conn.execute(f"UPDATE jobs SET {assignments} WHERE id=?", values)


def next_queued_job() -> sqlite3.Row | None:
    """Atomically claim one queued job."""
    with _lock, connect() as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE jobs SET status='running', updated_at=? WHERE id=?",
            (_now(), row["id"]),
        )
        return row


# ---------------------------------------------------------------------------
# CI sharding batches (order-dependency workaround before the fix lands)
# ---------------------------------------------------------------------------

def list_verified_sequences(limit: int = 30) -> list[sqlite3.Row]:
    """Reproduced jobs whose shortest sequence was item-wise verified.

    The minimizer only marks a job ``reproduced`` after every retained
    prefix passes single-deletion verification, so these are exactly the
    "已逐项验证的复现序列" the CI page can load.
    """
    with connect() as conn:
        return conn.execute(
            """SELECT id, target, shortest_json, verification_json,
                      baseline_fingerprint_json, note, created_at, updated_at
               FROM jobs
               WHERE status='reproduced' AND shortest_json IS NOT NULL
               ORDER BY id DESC LIMIT ?""",
            (limit,),
        ).fetchall()


def create_ci_batch(*, sequence: list[str], forbidden: list[list[str]],
                   process_limit: int, timeout_seconds: int,
                   status: str, source_job_id: int | None = None,
                   plan: list[list[str]] | None = None,
                   conflict: dict | None = None,
                   note: str | None = None) -> int:
    """Insert a CI batch in either ``planned`` or ``conflict`` state."""
    ts = _now()
    with _lock, connect() as conn:
        cur = conn.execute(
            """INSERT INTO ci_batches(source_job_id, sequence_json,
                                      forbidden_json, process_limit,
                                      timeout_seconds, status, plan_json,
                                      conflict_json, note,
                                      created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                source_job_id,
                json.dumps(sequence, ensure_ascii=False),
                json.dumps(forbidden or [], ensure_ascii=False),
                process_limit, timeout_seconds, status,
                json.dumps(plan, ensure_ascii=False) if plan is not None else None,
                json.dumps(conflict, ensure_ascii=False) if conflict else None,
                note, ts, ts,
            ),
        )
        return cur.lastrowid


def get_ci_batch(batch_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM ci_batches WHERE id=?", (batch_id,)
        ).fetchone()


def list_ci_batches(limit: int = 50) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM ci_batches ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()


def create_ci_batch_with_groups(*, sequence: list[str],
                               forbidden: list[list[str]],
                               process_limit: int, timeout_seconds: int,
                               groups: list[list[str]],
                               source_job_id: int | None = None,
                               note: str | None = None) -> int:
    """Atomically insert a ``planned`` batch together with its group rows.

    Holding the process-wide write lock for both inserts guarantees the
    background worker can never claim the batch before its groups exist.
    """
    ts = _now()
    with _lock, connect() as conn:
        cur = conn.execute(
            """INSERT INTO ci_batches(source_job_id, sequence_json,
                                      forbidden_json, process_limit,
                                      timeout_seconds, status, plan_json,
                                      conflict_json, note,
                                      created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'planned', ?, NULL, ?, ?, ?)""",
            (
                source_job_id,
                json.dumps(sequence, ensure_ascii=False),
                json.dumps(forbidden or [], ensure_ascii=False),
                process_limit, timeout_seconds,
                json.dumps(groups, ensure_ascii=False),
                note, ts, ts,
            ),
        )
        batch_id = cur.lastrowid
        for index, cases in enumerate(groups):
            conn.execute(
                """INSERT INTO ci_batch_groups(batch_id, group_index, label,
                                                cases_json, status,
                                                created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
                (batch_id, index, f"第 {index + 1} 组",
                 json.dumps(cases, ensure_ascii=False), ts, ts),
            )
        return batch_id


def update_ci_batch(batch_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    assignments = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values())
    values.append(batch_id)
    with _lock, connect() as conn:
        conn.execute(f"UPDATE ci_batches SET {assignments} WHERE id=?", values)


def next_planned_ci_batch() -> sqlite3.Row | None:
    """Atomically claim one planned CI batch for parallel group execution."""
    with _lock, connect() as conn:
        row = conn.execute(
            "SELECT * FROM ci_batches WHERE status='planned' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE ci_batches SET status='running', updated_at=? WHERE id=?",
            (_now(), row["id"]),
        )
        return row


def create_ci_groups(batch_id: int, groups: list[list[str]]) -> list[int]:
    """Persist the planned groups as pending rows; return their ids."""
    ts = _now()
    ids: list[int] = []
    with _lock, connect() as conn:
        for index, cases in enumerate(groups):
            cur = conn.execute(
                """INSERT INTO ci_batch_groups(batch_id, group_index, label,
                                                cases_json, status,
                                                created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
                (batch_id, index, f"第 {index + 1} 组",
                 json.dumps(cases, ensure_ascii=False), ts, ts),
            )
            ids.append(cur.lastrowid)
    return ids


def list_ci_groups(batch_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM ci_batch_groups WHERE batch_id=? ORDER BY group_index",
            (batch_id,),
        ).fetchall()


def get_ci_group(group_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM ci_batch_groups WHERE id=?", (group_id,)
        ).fetchone()


def update_ci_group(group_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    assignments = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values())
    values.append(group_id)
    with _lock, connect() as conn:
        conn.execute(
            f"UPDATE ci_batch_groups SET {assignments} WHERE id=?", values
        )

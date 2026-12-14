"""Transactional index jobs with version and lease checks on derived writes.

Producers enqueue a fingerprint in the same transaction as the source change.
Workers prepare a change outside any queue transaction, then apply it with
the supplied connection. Only the current revision and unexpired lease may
commit changes to the index.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from agentloom_runtime.db import connect
from agentloom_runtime.db import dialect as sql

Connect = Callable[[], Any]
IndexWrite = Callable[[Any], None]


@dataclass(frozen=True)
class IndexEvent:
    source_kind: str
    source_id: str
    source_version: str
    revision: int
    lease_token: str
    attempts: int


def _source_key(source_kind: str, source_id: str) -> list[str]:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", source_kind) or not source_id or len(source_id) > 191:
        raise ValueError("invalid index source identity")
    return [source_kind, source_id]


def enqueue(conn: Any, source_kind: str, source_id: str, source_version: str) -> None:
    """Queue a source change on the caller's transaction."""
    key = _source_key(source_kind, source_id)
    if not re.fullmatch(r"[0-9a-f]{64}", source_version):
        raise ValueError("source_version must be a SHA-256 fingerprint")
    dialect = sql.of(conn)
    now = sql.now(dialect)
    incoming = sql.incoming(dialect, "source_version")
    changed = f"(source_version != {incoming} OR state = 'withdrawn')"
    # MySQL evaluates assignments left to right. Evaluate all change guards
    # before replacing the state and source version they depend on.
    tail = sql.upsert(dialect, ("source_kind", "source_id"), {
        "revision": f"revision + CASE WHEN {changed} THEN 1 ELSE 0 END",
        "attempts": f"CASE WHEN {changed} THEN 0 ELSE attempts END",
        "lease_token": f"CASE WHEN {changed} THEN NULL ELSE lease_token END",
        "lease_until": f"CASE WHEN {changed} THEN NULL ELSE lease_until END",
        "error_code": f"CASE WHEN {changed} THEN NULL ELSE error_code END",
        "available_at": f"CASE WHEN {changed} THEN {now} ELSE available_at END",
        "updated_at": f"CASE WHEN {changed} THEN {now} ELSE updated_at END",
        "state": f"CASE WHEN {changed} THEN 'pending' ELSE state END",
        "source_version": incoming,
    })
    conn.execute(
        "INSERT INTO memory_index_events (source_kind, source_id, source_version) VALUES (?, ?, ?) " + tail,
        [*key, source_version],
    )


def withdraw(conn: Any, source_kind: str, source_id: str, remove: IndexWrite) -> None:
    """Fence all claims and remove derived rows on the caller's transaction."""
    key = _source_key(source_kind, source_id)
    tail = sql.upsert(sql.of(conn), ("source_kind", "source_id"), {
        "revision": "revision + CASE WHEN state = 'withdrawn' THEN 0 ELSE 1 END",
        "lease_token": "NULL",
        "lease_until": "NULL",
        "error_code": "NULL",
        "indexed_version": "NULL",
        "attempts": "0",
        "state": "'withdrawn'",
    })
    conn.execute(
        "INSERT INTO memory_index_events (source_kind, source_id, source_version, state) "
        "VALUES (?, ?, ?, 'withdrawn') " + tail,
        [*key, "0" * 64],
    )
    remove(conn)


def get_state(conn: Any, source_kind: str, source_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT source_kind, source_id, revision, source_version, indexed_version, state, attempts, "
        "error_code FROM memory_index_events WHERE source_kind = ? AND source_id = ?",
        _source_key(source_kind, source_id),
    ).fetchone()
    return dict(row) if row else None


def status(conn: Any) -> dict[str, Any]:
    """Read state counts and backlog timings without returning source identifiers."""
    clock = ("TIMESTAMPDIFF(SECOND, MIN(updated_at), NOW(3))" if sql.of(conn) == sql.MYSQL else
             f"CAST((julianday({sql.now(sql.SQLITE)}) - julianday(MIN(updated_at))) * 86400 AS INTEGER)")
    rows = conn.execute(
        "SELECT state, error_code, COUNT(*) AS total, MIN(updated_at) AS oldest, "
        f"MIN(available_at) AS available, {clock} AS age FROM memory_index_events GROUP BY state, error_code",
    ).fetchall()
    counts: dict[str, int] = {}
    errors: dict[str, int] = {}
    queued = []
    ages = []
    retry = []
    for row in rows:
        state, total = row["state"], int(row["total"])
        counts[state] = counts.get(state, 0) + total
        if state in ("pending", "running"):
            queued.append(str(row["oldest"]))
            ages.append(max(0, int(row["age"])))
        if row["error_code"]:
            code = row["error_code"]
            errors[code] = errors.get(code, 0) + total
            if state == "pending":
                retry.append(str(row["available"]))
    return {"counts": counts, "errors": errors, "oldest_queued_at": min(queued, default=None),
            "oldest_wait_seconds": max(ages, default=None),
            "next_retry_at": min(retry, default=None)}


def _later(dialect: str, seconds: int) -> str:
    if dialect == sql.MYSQL:
        return f"DATE_ADD(NOW(3), INTERVAL {int(seconds)} SECOND)"
    return f"strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime', '+{int(seconds)} seconds')"


def claim(kinds: list[str], *, connect_fn: Connect = connect, lease_seconds: int = 300) -> IndexEvent | None:
    """Claim the next available event for a supported source kind."""
    if not kinds:
        return None
    if not 1 <= lease_seconds <= 86400:
        raise ValueError("lease duration must be between 1 and 86400 seconds")
    with connect_fn() as conn:
        dialect = sql.of(conn)
        now = sql.now(dialect)
        if dialect == sql.SQLITE:
            conn.execute("BEGIN IMMEDIATE")
        marks = ",".join("?" for _ in kinds)
        lock = " FOR UPDATE SKIP LOCKED" if dialect == sql.MYSQL else ""
        row = conn.execute(
            f"SELECT source_kind, source_id, source_version, revision, attempts FROM memory_index_events "
            f"WHERE source_kind IN ({marks}) AND available_at <= {now} "
            f"AND (state = 'pending' OR (state = 'running' AND lease_until <= {now})) "
            "ORDER BY available_at, updated_at, source_kind, source_id LIMIT 1" + lock,
            kinds,
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        token = str(uuid.uuid4())
        conn.execute(
            f"UPDATE memory_index_events SET state = 'running', attempts = attempts + 1, "
            f"lease_token = ?, lease_until = {_later(dialect, lease_seconds)} "
            "WHERE source_kind = ? AND source_id = ?",
            [token, row["source_kind"], row["source_id"]],
        )
        conn.commit()
        return IndexEvent(row["source_kind"], row["source_id"], row["source_version"],
                          int(row["revision"]), token, int(row["attempts"]) + 1)


def _finish(event: IndexEvent, connect_fn: Connect, *,
            apply: IndexWrite | None = None, error: Exception | None = None) -> str:
    with connect_fn() as conn:
        dialect = sql.of(conn)
        now = sql.now(dialect)
        state = "pending" if error is not None else "indexed"
        indexed = "indexed_version" if error is not None else "source_version"
        delay = min(3600, 30 * 2 ** min(max(0, event.attempts - 1), 7))
        available = _later(dialect, delay) if error is not None else now
        try:
            # Read the database clock only after acquiring the lock. In MySQL
            # NOW() uses the start of its statement, including time spent waiting.
            if dialect == sql.SQLITE:
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("SELECT revision FROM memory_index_events WHERE source_kind = ? AND source_id = ? "
                             "FOR UPDATE", [event.source_kind, event.source_id]).fetchone()
            result = conn.execute(
                f"UPDATE memory_index_events SET state = ?, indexed_version = {indexed}, "
                f"available_at = {available}, error_code = ?, lease_token = NULL, lease_until = NULL "
                f"WHERE source_kind = ? AND source_id = ? AND revision = ? AND source_version = ? "
                f"AND state = 'running' AND lease_token = ? AND lease_until > {now}",
                [state, type(error).__name__[:100] if error is not None else None, event.source_kind,
                 event.source_id, event.revision, event.source_version, event.lease_token],
            )
            if result.rowcount != 1:
                conn.rollback()
                return "lease_lost"
            if apply is not None:
                apply(conn)
            conn.commit()
            return state
        except BaseException:
            conn.rollback()
            raise


def apply_index(event: IndexEvent, write: IndexWrite, *, connect_fn: Connect = connect) -> str:
    """Commit a prepared derived write with its receipt, or skip it if fenced.

    The callback must perform derived writes using the provided connection.
    It must leave transaction control to this function.
    """
    return _finish(event, connect_fn, apply=write)


def process(prepare: dict[str, Callable[[IndexEvent], IndexWrite]], *, limit: int = 20,
            connect_fn: Connect = connect) -> list[dict[str, Any]]:
    """Process a bounded batch. Preparation runs outside the index transaction."""
    results = []
    for _ in range(max(0, min(int(limit), 1000))):
        event = claim(list(prepare), connect_fn=connect_fn)
        if event is None:
            break
        error = None
        try:
            write = prepare[event.source_kind](event)
            if not callable(write):
                raise TypeError("an index preparer must return an index write")
            state = apply_index(event, write, connect_fn=connect_fn)
        except Exception as exc:
            state = _finish(event, connect_fn, error=exc)
            error = type(exc).__name__
        results.append({"source_kind": event.source_kind, "source_id": event.source_id,
                        "revision": event.revision, "state": state, "error_code": error})
    return results

"""Durable indexing after the authoritative write has committed.

Enqueue on the caller's transaction. Workers claim one entity at a time and
acknowledge only their revision and lease. Updating a source during processing
keeps its lease and schedules the newer revision after that worker returns.
Handlers must fence their index writes against the source version too, since
a lease can expire while a paused worker is still alive.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from agentloom_runtime.db import connect
from agentloom_runtime.db import dialect as sql


@dataclass(frozen=True)
class IndexEvent:
    source_kind: str
    source_id: str
    source_version: str
    revision: int
    lease_token: str
    attempts: int


class SourceChanged(RuntimeError):
    """The captured source changed before its index could be committed."""


def enqueue(conn: Any, source_kind: str, source_id: str, source_version: str) -> None:
    """Register work without committing, so a failed write cannot lose its job."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", source_kind) or not source_id or len(source_id) > 191:
        raise ValueError("invalid index source identity")
    if not re.fullmatch(r"[0-9a-f]{64}", source_version):
        raise ValueError("source_version must be a SHA-256 fingerprint")
    d = sql.of(conn)
    now = sql.now(d)
    # Re-enqueuing an unchanged entity is a no-op, including after success.
    incoming = sql.incoming(d, "source_version")
    tail = sql.upsert(d, ["source_kind", "source_id"], {
        "revision": f"revision + CASE WHEN source_version = {incoming} THEN 0 ELSE 1 END",
        "state": f"CASE WHEN source_version = {incoming} THEN state "
                 "WHEN lease_token IS NULL THEN 'pending' ELSE 'running' END",
        "available_at": f"CASE WHEN source_version = {incoming} THEN available_at ELSE {now} END",
        "error_code": f"CASE WHEN source_version = {incoming} THEN error_code ELSE NULL END",
        "updated_at": f"CASE WHEN source_version = {incoming} THEN updated_at ELSE {now} END",
        # MySQL evaluates assignments left-to-right, so update the fingerprint last.
        "source_version": incoming,
    })
    conn.execute("INSERT INTO memory_index_events "
                 "(source_kind, source_id, source_version) VALUES (?, ?, ?) " + tail,
                 [source_kind, source_id, source_version])


def get_state(conn: Any, source_kind: str, source_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT source_kind, source_id, revision, source_version, indexed_version, "
                       "state, attempts, error_code FROM memory_index_events "
                       "WHERE source_kind = ? AND source_id = ?", [source_kind, source_id]).fetchone()
    return dict(row) if row else None


def _later(d: str, seconds: int) -> str:
    return (f"DATE_ADD(NOW(3), INTERVAL {int(seconds)} SECOND)" if d == sql.MYSQL else
            f"strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime', '+{int(seconds)} seconds')")


def claim(kinds: list[str], *, connect_fn: Callable = connect, lease_seconds: int = 300) -> IndexEvent | None:
    if not kinds:
        return None
    conn = connect_fn()
    try:
        d = sql.of(conn)
        if d == sql.SQLITE:
            conn.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in kinds)
        suffix = " FOR UPDATE SKIP LOCKED" if d == sql.MYSQL else ""
        row = conn.execute(f"SELECT * FROM memory_index_events WHERE source_kind IN ({placeholders}) "
                           f"AND available_at <= {sql.now(d)} AND (state = 'pending' OR "
                           f"(state = 'running' AND lease_until <= {sql.now(d)})) "
                           "ORDER BY updated_at, source_kind, source_id LIMIT 1" + suffix, kinds).fetchone()
        if row is None:
            conn.commit()
            return None
        token = str(uuid.uuid4())
        conn.execute(f"UPDATE memory_index_events SET state = 'running', attempts = attempts + 1, "
                     f"lease_token = ?, lease_until = {_later(d, lease_seconds)} "
                     "WHERE source_kind = ? AND source_id = ?", [token, row["source_kind"], row["source_id"]])
        conn.commit()
        return IndexEvent(row["source_kind"], row["source_id"], row["source_version"],
                          int(row["revision"]), token, int(row["attempts"]) + 1)
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def finish(event: IndexEvent, *, error: Exception | None = None, connect_fn: Callable = connect) -> str:
    conn = connect_fn()
    try:
        d = sql.of(conn)
        now = sql.now(d)
        delay = min(3600, 30 * 2 ** min(event.attempts - 1, 7))
        state = "indexed" if error is None else "pending"
        error_code = type(error).__name__[:100] if error else None
        # The token fences a worker that returned after a replacement claimed
        # its expired lease. A changed revision always goes straight to pending.
        result = conn.execute(
            "UPDATE memory_index_events SET "
            "state = CASE WHEN revision = ? THEN ? ELSE 'pending' END, "
            "indexed_version = CASE WHEN revision = ? AND ? = 'indexed' THEN source_version ELSE indexed_version END, "
            "error_code = CASE WHEN revision = ? THEN ? ELSE NULL END, "
            f"available_at = CASE WHEN revision = ? AND ? = 'pending' THEN {_later(d, delay)} ELSE {now} END, "
            f"lease_token = NULL, lease_until = NULL, updated_at = {now} "
            "WHERE source_kind = ? AND source_id = ? AND lease_token = ?",
            [event.revision, state, event.revision, state, event.revision, error_code,
             event.revision, state, event.source_kind, event.source_id, event.lease_token])
        current = get_state(conn, event.source_kind, event.source_id)
        conn.commit()
        return "lease_lost" if result.rowcount == 0 else current["state"]
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def process(handlers: dict[str, Callable[[IndexEvent], Any]], *, limit: int = 20,
            connect_fn: Callable = connect) -> list[dict[str, Any]]:
    results = []
    for _ in range(max(0, min(int(limit), 1000))):
        event = claim(list(handlers), connect_fn=connect_fn)
        if event is None:
            break
        error = None
        try:
            handlers[event.source_kind](event)
        except Exception as exc:
            error = exc
        state = finish(event, error=error, connect_fn=connect_fn)
        results.append({"source_kind": event.source_kind, "source_id": event.source_id,
                        "revision": event.revision, "state": state,
                        "error_code": type(error).__name__ if error else None})
    return results

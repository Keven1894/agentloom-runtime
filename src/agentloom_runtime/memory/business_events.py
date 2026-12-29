"""Transaction protocol shared by business adapters with separate row policies."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agentloom_runtime.db import dialect
from agentloom_runtime.memory import index_events


class VersionConflict(ValueError):
    """The source advanced before the requested mutation."""

    def __init__(self, expected: int, actual: int):
        self.expected = expected
        self.actual = actual
        super().__init__(f"Source version changed from {expected} to {actual}")


@dataclass(frozen=True)
class Mutation:
    actor: str
    event_id: str
    operation: str
    kind: str
    source_id: str
    body: dict[str, Any]
    expected_version: int | None = None


@dataclass(frozen=True)
class MutationEffect:
    result: dict[str, Any]
    source_snapshot: dict[str, Any]


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _fingerprint(data: Any) -> str:
    return hashlib.sha256(_json(data).encode("utf-8")).hexdigest()


def source_version(conn: Any, kind: str, source_id: str, *, lock: bool = False) -> int:
    """An existing source starts at version zero until its first managed write."""
    suffix = " FOR UPDATE" if lock and dialect.of(conn) == dialect.MYSQL else ""
    row = conn.execute("SELECT version FROM business_versions WHERE source_kind = ? AND source_id = ?" + suffix,
                       [kind, source_id]).fetchone()
    return int(row["version"]) if row is not None else 0


def _reserve_receipt(conn: Any, mutation: Mutation, event_id: str, fingerprints: tuple[str, ...]) -> Any:
    backend = dialect.of(conn)
    upsert = dialect.upsert(backend, ("actor", "event_id"), {"event_id": dialect.incoming(backend, "event_id")})
    keys = [mutation.actor, event_id]
    conn.execute(
        "INSERT INTO business_mutations (actor, event_id, operation, body_sha256) VALUES (?, ?, ?, ?) " + upsert,
        [*keys, mutation.operation, fingerprints[0]],
    )
    lock = " FOR UPDATE" if backend == dialect.MYSQL else ""
    row = conn.execute("SELECT operation, body_sha256, result_json FROM business_mutations "
                       "WHERE actor = ? AND event_id = ?" + lock, keys).fetchone()
    if row["operation"] != mutation.operation or row["body_sha256"] not in fingerprints:
        raise ValueError("The event ID already belongs to a different mutation")
    return row["result_json"]


def run_mutation(
    connect: Callable[[], Any], mutation: Mutation, *, authorize: Callable[[Any, Mutation], None],
    apply: Callable[[Any, Mutation], MutationEffect], legacy_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Commit a receipt, application write and lexical index event together.

    The adapter authorizes and locks the source through this connection on
    every attempt, including receipt replay and the repeat after a MySQL
    deadlock, so the callbacks have no effect outside the transaction. They leave
    commit and rollback to this function. A trusted adapter can supply the old request
    encoding when it contains the same resource and operation inputs.
    """
    if not isinstance(mutation.actor, str) or not mutation.actor or len(mutation.actor) > 191:
        raise ValueError("An authenticated actor is required")
    if not all(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", value)
               for value in (mutation.kind, mutation.operation)):
        raise ValueError("Invalid mutation operation or source type")
    if not isinstance(mutation.source_id, str) or not 0 < len(mutation.source_id) <= 191:
        raise ValueError("Invalid mutation source ID")
    expected = mutation.expected_version
    if expected is not None and (type(expected) is not int or expected < 0):
        raise ValueError("Expected version must be a nonnegative integer")
    event_id = str(uuid.UUID(mutation.event_id))
    fingerprints = (_fingerprint([mutation.kind, mutation.source_id, expected, mutation.body]),)
    if legacy_body is not None:
        fingerprints += (_fingerprint(legacy_body),)
    return dialect.retry_deadlock(lambda: _run_once(connect, mutation, event_id, fingerprints, expected, authorize, apply))


def _run_once(
    connect: Callable[[], Any], mutation: Mutation, event_id: str, fingerprints: tuple[str, ...], expected: int | None,
    authorize: Callable[[Any, Mutation], None], apply: Callable[[Any, Mutation], MutationEffect],
) -> dict[str, Any]:
    with connect() as conn:
        try:
            if dialect.of(conn) == dialect.SQLITE:
                conn.execute("BEGIN IMMEDIATE")
            previous = _reserve_receipt(conn, mutation, event_id, fingerprints)
            authorize(conn, mutation)
            if previous is not None:
                conn.commit()
                return json.loads(previous)
            key = [mutation.kind, mutation.source_id]
            backend = dialect.of(conn)
            upsert = dialect.upsert(backend, ("source_kind", "source_id"),
                                    {"source_id": dialect.incoming(backend, "source_id")})
            conn.execute("INSERT INTO business_versions (source_kind, source_id, version) VALUES (?, ?, 0) " + upsert,
                         key)
            actual = source_version(conn, mutation.kind, mutation.source_id, lock=True)
            if expected is not None and actual != expected:
                raise VersionConflict(expected, actual)
            effect = apply(conn, mutation)
            version = actual + 1
            conn.execute("UPDATE business_versions SET version = ? WHERE source_kind = ? AND source_id = ?",
                         [version, *key])
            index_events.enqueue(conn, mutation.kind, mutation.source_id, _fingerprint([version, effect.source_snapshot]))
            result = dict(effect.result, version=version, index_state="pending")
            conn.execute("UPDATE business_mutations SET result_json = ? WHERE actor = ? AND event_id = ?",
                         [_json(result), mutation.actor, event_id])
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def indexed_snapshot_is_current(conn: Any, kind: str, source_id: str, authorized_snapshot: dict[str, Any]) -> bool:
    """Check whether the index describes the source that the caller may read now."""
    state = index_events.get_state(conn, kind, source_id)
    fingerprint = snapshot_fingerprint(conn, kind, source_id, authorized_snapshot)
    return (state is not None and state["state"] == "indexed"
            and state["indexed_version"] == state["source_version"] == fingerprint)


def snapshot_fingerprint(conn: Any, kind: str, source_id: str, snapshot: dict[str, Any]) -> str:
    """Bind an adapter snapshot to its current managed version."""
    return _fingerprint([source_version(conn, kind, source_id), snapshot])

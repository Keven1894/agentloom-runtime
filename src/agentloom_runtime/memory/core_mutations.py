"""Reference CORE task and reply adapters over the business transaction protocol."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from datetime import date, datetime
from typing import Any

from agentloom_runtime.db import dialect
from agentloom_runtime.memory import index_events
from agentloom_runtime.memory.business_events import (
    Mutation, MutationEffect, indexed_snapshot_is_current, run_mutation, snapshot_fingerprint, source_version,
)

_TASK_FIELDS = frozenset({"name", "description", "status", "priority", "assigned_to_user_id", "project_id", "due_date"})
_TASK_COLUMNS = "id, name, description, status, priority, assigned_to_user_id, project_id, due_date"
_MESSAGE_COLUMNS = "id, reporter, recipient, title, description, status, context, project_id, resolution"
_STATUSES = frozenset({"open", "in_progress", "resolved", "closed"})


def _lock(conn: Any, *, nowait: bool = False) -> str:
    if dialect.of(conn) != dialect.MYSQL:
        return ""
    return " FOR UPDATE NOWAIT" if nowait else " FOR UPDATE"


def _task(conn: Any, source_id: str, *, suffix: str = "") -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?" + suffix,
                       [source_id]).fetchone()
    if row is None:
        return None
    return {key: str(value) if isinstance(value, (date, datetime)) else value for key, value in dict(row).items()}


def _message(conn: Any, source_id: str, *, suffix: str = "") -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE id = ?" + suffix,
                       [source_id]).fetchone()
    if row is None:
        return None
    message = dict(row)
    if isinstance(message["context"], str):
        message["context"] = json.loads(message["context"])
    return message


def _message_snapshot(conn: Any, source_id: str, *, suffix: str = "") -> dict[str, Any] | None:
    message = _message(conn, source_id, suffix=suffix)
    if message is None:
        return None
    replies = conn.execute("SELECT id, author, note FROM message_replies "
                           "WHERE message_id = ? AND COALESCE(draft, 0) = 0 ORDER BY id", [source_id]).fetchall()
    return {"message": message, "replies": [dict(row) for row in replies]}


def get_task(conn: Any, task_id: str) -> dict[str, Any] | None:
    """Return a task with its managed version, the value ``update_task`` expects next."""
    task = _task(conn, task_id)
    return None if task is None else dict(task, version=source_version(conn, "task", task_id))


def update_task(
    connect: Callable[[], Any], *, actor: str, event_id: str, task_id: str, expected_version: int,
    changes: Mapping[str, str | None], may_edit_task: Callable[[str, Mapping[str, Any]], bool],
) -> dict[str, Any]:
    """Apply a versioned task update under the caller's current task policy."""
    if not changes or changes.keys() - _TASK_FIELDS:
        raise ValueError("Provide supported task fields only")
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("Expected version must be a nonnegative integer")
    if any(value is not None and not isinstance(value, str) for value in changes.values()):
        raise ValueError("Task values must be strings or null")
    if any(field in changes and changes[field] is None for field in ("name", "status", "priority")):
        raise ValueError("Task name, status and priority must be strings")
    values = dict(changes)
    body = {"task_id": task_id, "expected_version": expected_version, "changes": values}

    def authorize(conn, event):
        task = _task(conn, event.source_id, suffix=_lock(conn))
        if task is None or not may_edit_task(event.actor, task):
            raise PermissionError("Task editing is not authorized")

    def apply(conn, event):
        assignments = ", ".join(f"{key} = ?" for key in values)
        conn.execute(f"UPDATE tasks SET {assignments}, updated_at = {dialect.now(dialect.of(conn))} WHERE id = ?",
                     [*values.values(), event.source_id])
        task = _task(conn, event.source_id)
        if task is None:
            raise ValueError("Task disappeared during its update")
        return MutationEffect({"task_id": event.source_id}, task)

    return run_mutation(connect, Mutation(actor, event_id, "task_update", "task", task_id, body, expected_version),
                        authorize=authorize, apply=apply, legacy_body=body)


def reply_message(
    connect: Callable[[], Any], *, actor: str, event_id: str, message_id: str, body: str, status: str | None = None,
) -> dict[str, Any]:
    """Append one participant reply without contacting any external delivery service."""
    if not body.strip() or (status is not None and status not in _STATUSES):
        raise ValueError("Provide a reply and a supported message status")
    data = {"message_id": message_id, "body": body, "status": status}

    def authorize(conn, event):
        message = _message(conn, event.source_id, suffix=_lock(conn))
        if message is None or event.actor not in (message["reporter"], message["recipient"]):
            raise PermissionError("Only current participants can reply")

    def apply(conn, event):
        now = dialect.now(dialect.of(conn))
        reply = conn.execute(
            f"INSERT INTO message_replies (message_id, author, note, created_at) VALUES (?, ?, ?, {now})",
            [event.source_id, event.actor, body],
        )
        resolved = f", resolved_by = ?, resolved_at = {now}" if status == "resolved" else ""
        params = [status, *([event.actor] if status == "resolved" else []), event.source_id]
        conn.execute(f"UPDATE messages SET status = COALESCE(?, status), updated_at = {now}{resolved} WHERE id = ?",
                     params)
        snapshot = _message_snapshot(conn, event.source_id)
        if snapshot is None:
            raise ValueError("Message disappeared during its reply")
        return MutationEffect({"message_id": event.source_id, "reply_id": reply.lastrowid,
                               "status": snapshot["message"]["status"]}, snapshot)

    return run_mutation(connect, Mutation(actor, event_id, "message_reply", "message", message_id, data),
                        authorize=authorize, apply=apply, legacy_body=data)


def message_id_for(actor: str, event_id: str) -> str:
    """Derive the message ID from the sender and event, so a retried send names the same message."""
    return "msg_" + uuid.uuid5(uuid.NAMESPACE_URL, f"{actor}:{uuid.UUID(event_id)}").hex


def send_message(
    connect: Callable[[], Any], *, actor: str, event_id: str, recipient: str, title: str, body: str,
    category: str = "team_message", severity: str = "normal", context: Mapping[str, Any] | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Create one message from ``actor`` and queue it for indexing, without any external delivery.

    The caller authenticates ``actor`` and decides who may be a recipient. A retry with the same
    event ID returns the first result, including a retry of a send recorded before this adapter.
    """
    if not isinstance(recipient, str) or not recipient.strip() or not title.strip() or not body.strip():
        raise ValueError("Provide a recipient, a title and a message body")
    if not all(isinstance(value, str) and value.strip() for value in (category, severity)):
        raise ValueError("Message category and severity must be non-empty strings")
    message_id = message_id_for(actor, event_id)
    context = dict(context) if context is not None else None
    data = {"recipient": recipient, "title": title, "body": body, "category": category, "severity": severity,
            "context": context, "project_id": project_id}

    def authorize(conn, event):
        existing = _message(conn, event.source_id, suffix=_lock(conn))
        if existing is not None and existing["reporter"] != event.actor:
            raise PermissionError("The message ID belongs to another sender")

    def apply(conn, event):
        if _message(conn, event.source_id) is not None:
            raise ValueError("The message already exists without a matching receipt")
        now = dialect.now(dialect.of(conn))
        conn.execute(
            "INSERT INTO messages (id, reporter, recipient, title, description, category, severity, status, context, "
            f"project_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, {now}, {now})",
            [event.source_id, event.actor, recipient, title, body, category, severity,
             None if context is None else json.dumps(context, ensure_ascii=False, sort_keys=True), project_id],
        )
        snapshot = _message_snapshot(conn, event.source_id)
        if snapshot is None:
            raise ValueError("Message disappeared during its creation")
        return MutationEffect({"message_id": event.source_id, "status": "open"}, snapshot)

    return run_mutation(connect, Mutation(actor, event_id, "message_send", "message", message_id, data),
                        authorize=authorize, apply=apply, legacy_body=data)


_READ_SOURCE = {"task": _task, "message": _message_snapshot}


def index_pending(connect: Callable[[], Any], *, limit: int = 20) -> list[dict[str, Any]]:
    """Build a keyword document on the same transaction as the A2 index receipt."""
    def prepare(event: index_events.IndexEvent) -> index_events.IndexWrite:
        def write(conn):
            kind, source_id = event.source_kind, event.source_id
            # The producer locks the CORE row before enqueueing. A consumer
            # already holds the queue row and must not wait on that producer.
            snapshot = _READ_SOURCE[kind](conn, source_id, suffix=_lock(conn, nowait=True))
            if snapshot is None:
                conn.execute("DELETE FROM business_search_documents WHERE source_kind = ? AND source_id = ?",
                             [kind, source_id])
                return
            if snapshot_fingerprint(conn, kind, source_id, snapshot) != event.source_version:
                raise IndexSourceChanged("The source changed outside the managed event")
            row = snapshot if kind == "task" else snapshot["message"]
            title = row["name"] if kind == "task" else row["title"]
            pieces = [title, row["description"], row["status"], row.get("resolution")]
            pieces += [reply["note"] for reply in snapshot.get("replies", [])]
            columns = ("source_version", "title", "content", "reporter", "recipient")
            backend = dialect.of(conn)
            upsert = dialect.upsert(backend, ("source_kind", "source_id"), {
                **{column: dialect.incoming(backend, column) for column in columns},
                "updated_at": dialect.now(backend),
            })
            conn.execute(
                "INSERT INTO business_search_documents (source_kind, source_id, source_version, title, content, "
                "reporter, recipient) VALUES (?, ?, ?, ?, ?, ?, ?) " + upsert,
                [kind, source_id, event.source_version, title, "\n".join(piece for piece in pieces if piece),
                 row.get("reporter"), row.get("recipient")],
            )
        return write

    return index_events.process({kind: prepare for kind in _READ_SOURCE}, limit=limit, connect_fn=connect)


def enqueue_existing(
    connect: Callable[[], Any], *, kind: str, actor: str, after_id: str = "", limit: int = 200,
) -> dict[str, Any]:
    """Queue one keyset batch of existing rows for indexing, without changing the rows.

    Use it once after adopting this adapter, and after an upgrade that changes the snapshot
    fingerprint, so rows written earlier become searchable again. Each row is registered at its
    current managed version (zero if it never had a managed write). Message batches include only
    the actor's sent and received messages; the caller authorizes task access.
    """
    if kind not in _READ_SOURCE or not isinstance(actor, str) or not actor:
        raise ValueError("Provide a business kind and an authorized actor")
    table = "tasks" if kind == "task" else "messages"
    participant = " AND (reporter = ? OR recipient = ?)" if kind == "message" else ""
    bound = min(1000, max(1, int(limit)))
    with connect() as conn:
        try:
            backend = dialect.of(conn)
            if backend == dialect.SQLITE:
                conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(f"SELECT id FROM {table} WHERE id > ?{participant} ORDER BY id LIMIT ?",
                                [after_id, *([actor, actor] if kind == "message" else []), bound]).fetchall()
            upsert = dialect.upsert(backend, ("source_kind", "source_id"),
                                    {"source_id": dialect.incoming(backend, "source_id")})
            queued = 0
            for row in rows:
                snapshot = _READ_SOURCE[kind](conn, row["id"], suffix=_lock(conn))
                if snapshot is None:
                    continue
                conn.execute("INSERT INTO business_versions (source_kind, source_id, version) VALUES (?, ?, 0) "
                             + upsert, [kind, row["id"]])
                index_events.enqueue(conn, kind, row["id"], snapshot_fingerprint(conn, kind, row["id"], snapshot))
                queued += 1
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return {"kind": kind, "queued": queued, "scanned": len(rows), "after_id": rows[-1]["id"] if rows else after_id}


class IndexSourceChanged(ValueError):
    """A legacy write changed a snapshot without its matching index event."""


def search(
    conn: Any, *, kind: str, actor: str, query: str, may_read_task: Callable[[str, Mapping[str, Any]], bool],
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return indexed text only if the current, authorized source still matches it."""
    terms = list(dict.fromkeys(query.split()))[:10]
    if kind not in _READ_SOURCE or not actor or not terms:
        return []
    limit = min(100, max(1, limit))
    match = " AND ".join("INSTR(LOWER(content), LOWER(?)) > 0" for _ in terms)
    participants = " AND (reporter = ? OR recipient = ?)" if kind == "message" else ""
    params = [kind, *terms, *([actor, actor] if kind == "message" else []), limit * 4]
    candidates = conn.execute(
        "SELECT source_id, title, content, source_version FROM business_search_documents WHERE source_kind = ? "
        f"AND {match}{participants} ORDER BY updated_at DESC, source_id LIMIT ?", params,
    ).fetchall()
    results = []
    for row in candidates:
        snapshot = _READ_SOURCE[kind](conn, row["source_id"], suffix=_lock(conn))
        if snapshot is None:
            continue
        if kind == "task":
            allowed = may_read_task(actor, snapshot)
        else:
            message = snapshot["message"]
            allowed = actor in (message["reporter"], message["recipient"])
        if (allowed and row["source_version"] == snapshot_fingerprint(conn, kind, row["source_id"], snapshot)
                and indexed_snapshot_is_current(conn, kind, row["source_id"], snapshot)):
            results.append(dict(row))
        if len(results) == limit:
            break
    return results

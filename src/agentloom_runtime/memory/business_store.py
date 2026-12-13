"""Cloud business writes with optimistic versions and transactional indexing.

Write functions take the caller's connection and never commit. The service
must authorize the actor and commit the source, receipt and outbox together.
No business data is loaded from Git or sent to an embedding provider.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, Callable

from agentloom_runtime.db import connect
from agentloom_runtime.db import dialect as sql
from agentloom_runtime.memory import index_events

TASK_FIELDS = frozenset({"name", "description", "status", "priority", "assigned_to_user_id",
                         "project_id", "due_date"})
MESSAGE_STATUSES = frozenset({"open", "in_progress", "resolved", "closed"})
_TASK_COLUMNS = "id, name, description, status, priority, assigned_to_user_id, project_id, due_date"
_MESSAGE_COLUMNS = "id, reporter, recipient, title, description, category, severity, status, context, project_id, resolution"


class TaskConflict(ValueError):
    def __init__(self, expected: int, actual: int):
        self.expected = expected
        self.actual = actual
        super().__init__(f"task version changed from {expected} to {actual}; refresh before editing")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _decoded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _sha(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _lock(conn: Any) -> str:
    return " FOR UPDATE" if sql.of(conn) == sql.MYSQL else ""


def _begin(conn: Any) -> None:
    if sql.of(conn) == sql.SQLITE:
        # An existing caller transaction is intentional; never commit it here.
        if not conn._conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")


def _receipt(conn: Any, actor: str, event_id: str, operation: str, body: dict) -> dict | None:
    if not actor or len(actor) > 191:
        raise ValueError("an authenticated actor is required")
    event_id = str(uuid.UUID(event_id))
    digest = _sha(body)
    d = sql.of(conn)
    tail = sql.upsert(d, ["actor", "event_id"], {"event_id": sql.incoming(d, "event_id")})
    conn.execute("INSERT INTO business_mutations (actor, event_id, operation, body_sha256) VALUES (?, ?, ?, ?) " + tail,
                 [actor, event_id, operation, digest])
    row = conn.execute("SELECT operation, body_sha256, result_json FROM business_mutations "
                       "WHERE actor = ? AND event_id = ?" + _lock(conn), [actor, event_id]).fetchone()
    if row["operation"] != operation or row["body_sha256"] != digest:
        raise ValueError("business event ID was already used for a different operation or body")
    return _decoded(row["result_json"])


def _complete(conn: Any, actor: str, event_id: str, result: dict) -> dict:
    conn.execute("UPDATE business_mutations SET result_json = ? WHERE actor = ? AND event_id = ?",
                 [_json(result), actor, str(uuid.UUID(event_id))])
    return result


def _version(conn: Any, kind: str, source_id: str) -> int:
    row = conn.execute("SELECT version FROM business_versions WHERE source_kind = ? AND source_id = ?" + _lock(conn),
                       [kind, source_id]).fetchone()
    return int(row["version"]) if row else 0


def _bump(conn: Any, kind: str, source_id: str) -> int:
    d = sql.of(conn)
    conn.execute("INSERT INTO business_versions (source_kind, source_id, version) VALUES (?, ?, 1) " +
                 sql.upsert(d, ["source_kind", "source_id"], {"version": "version + 1"}), [kind, source_id])
    return _version(conn, kind, source_id)


def _snapshot(conn: Any, kind: str, source_id: str) -> dict | None:
    if kind not in {"task", "message"}:
        raise ValueError("unknown business source kind")
    table, columns = ("tasks", _TASK_COLUMNS) if kind == "task" else ("messages", _MESSAGE_COLUMNS)
    row = conn.execute(f"SELECT {columns} FROM {table} WHERE id = ?" + _lock(conn), [source_id]).fetchone()
    if row is None:
        return None
    record = dict(row)
    if "context" in record:
        record["context"] = _decoded(record["context"])
    replies = []
    if kind == "message":
        replies = [dict(r) for r in conn.execute("SELECT id, author, note FROM message_replies "
                    "WHERE message_id = ? AND COALESCE(draft, 0) = 0 ORDER BY id", [source_id]).fetchall()]
    return {"record": record, "replies": replies, "version": _version(conn, kind, source_id)}


def _enqueue(conn: Any, kind: str, source_id: str) -> None:
    snapshot = _snapshot(conn, kind, source_id)
    if snapshot:
        index_events.enqueue(conn, kind, source_id, _sha(snapshot))


def get_task(conn: Any, task_id: str) -> dict | None:
    snapshot = _snapshot(conn, "task", task_id)
    return dict(snapshot["record"], version=snapshot["version"]) if snapshot else None


def update_task(conn: Any, *, actor: str, event_id: str, task_id: str,
                expected_version: int, changes: dict[str, Any]) -> dict:
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("expected_version must be a nonnegative integer")
    if not changes or set(changes) - TASK_FIELDS:
        raise ValueError("provide supported task fields only")
    if any(value is not None and not isinstance(value, str) for value in changes.values()):
        raise ValueError("task field values must be strings or null")
    if any(key in changes and not isinstance(changes[key], str) for key in ("name", "status", "priority")):
        raise ValueError("task name, status and priority must be strings")
    _begin(conn)
    body = dict(task_id=task_id, expected_version=expected_version, changes=changes)
    receipt = _receipt(conn, actor, event_id, "task_update", body)
    if receipt is not None:
        return receipt
    task = get_task(conn, task_id)
    if task is None:
        raise ValueError("task not found")
    if task["version"] != expected_version:
        raise TaskConflict(expected_version, task["version"])
    keys = sorted(changes)
    assignments = ", ".join(f"{key} = ?" for key in keys)
    conn.execute(f"UPDATE tasks SET {assignments}, updated_at = {sql.now(sql.of(conn))} WHERE id = ?",
                 [changes[key] for key in keys] + [task_id])
    version = _bump(conn, "task", task_id)
    _enqueue(conn, "task", task_id)
    return _complete(conn, actor, event_id, {"task_id": task_id, "version": version, "index_state": "pending"})


def send_message(conn: Any, *, actor: str, event_id: str, recipient: str, title: str, body: str,
                 category: str = "team_message", severity: str = "normal", context: dict | None = None,
                 project_id: str | None = None) -> dict:
    if not recipient or not title.strip() or not body.strip():
        raise ValueError("recipient, title and message body are required")
    _begin(conn)
    data = dict(recipient=recipient, title=title, body=body, category=category, severity=severity,
                context=context, project_id=project_id)
    receipt = _receipt(conn, actor, event_id, "message_send", data)
    if receipt is not None:
        return receipt
    message_id = "msg_" + uuid.uuid5(uuid.NAMESPACE_URL, actor + ":" + str(uuid.UUID(event_id))).hex
    now = sql.now(sql.of(conn))
    conn.execute("INSERT INTO messages (id, reporter, recipient, title, description, category, severity, status, "
                 f"context, project_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, {now}, {now})",
                 [message_id, actor, recipient, title, body, category, severity, _json(context), project_id])
    _bump(conn, "message", message_id)
    _enqueue(conn, "message", message_id)
    return _complete(conn, actor, event_id, {"message_id": message_id, "status": "open", "index_state": "pending"})


def reply_message(conn: Any, *, actor: str, event_id: str, message_id: str,
                  body: str, status: str | None = None, is_admin: bool = False) -> dict:
    if not body.strip() or (status and status not in MESSAGE_STATUSES):
        raise ValueError("provide a reply body and a supported message status")
    _begin(conn)
    snapshot = _snapshot(conn, "message", message_id)
    if snapshot is None:
        raise ValueError("message not found")
    message = snapshot["record"]
    if not is_admin and actor not in {message["reporter"], message["recipient"]}:
        raise PermissionError("only message participants can reply")
    receipt = _receipt(conn, actor, event_id, "message_reply", dict(message_id=message_id, body=body, status=status))
    if receipt is not None:
        return receipt
    now = sql.now(sql.of(conn))
    cursor = conn.execute(f"INSERT INTO message_replies (message_id, author, note, created_at) VALUES (?, ?, ?, {now})",
                          [message_id, actor, body])
    reply_id = cursor.lastrowid
    final_status = status or message["status"]
    if status == "resolved":
        conn.execute(f"UPDATE messages SET status = ?, resolved_by = ?, resolved_at = {now}, updated_at = {now} WHERE id = ?",
                     [status, actor, message_id])
    else:
        conn.execute(f"UPDATE messages SET status = ?, updated_at = {now} WHERE id = ?", [final_status, message_id])
    _bump(conn, "message", message_id)
    _enqueue(conn, "message", message_id)
    return _complete(conn, actor, event_id, {"message_id": message_id, "reply_id": reply_id,
                    "status": final_status, "index_state": "pending"})


def enqueue_existing(conn: Any, *, kind: str, actor: str, after_id: str = "", limit: int = 200) -> dict:
    """Queue one explicit keyset batch without rewriting existing business rows.

    The adapter authorizes task access. Message backfill includes only the
    actor's sent/received messages. Register version zero as managed so legacy
    vector readers can stop serving the old copy during this cutover.
    """
    if kind not in {"task", "message"} or not actor:
        raise ValueError("provide a business kind and authorized actor")
    _begin(conn)
    table = "tasks" if kind == "task" else "messages"
    participant = " AND (reporter = ? OR recipient = ?)" if kind == "message" else ""
    params = [after_id] + ([actor, actor] if kind == "message" else []) + [min(1000, max(1, int(limit)))]
    rows = conn.execute(f"SELECT id FROM {table} WHERE id > ?{participant} ORDER BY id LIMIT ?", params).fetchall()
    count = 0
    d = sql.of(conn)
    for row in rows:
        snapshot = _snapshot(conn, kind, row["id"])
        if snapshot is None:
            continue
        conn.execute("INSERT INTO business_versions (source_kind, source_id, version) VALUES (?, ?, 0) " +
                     sql.upsert(d, ["source_kind", "source_id"], {"source_id": sql.incoming(d, "source_id")}), [kind, row["id"]])
        index_events.enqueue(conn, kind, row["id"], _sha(snapshot))
        count += 1
    return {"kind": kind, "queued": count, "after_id": rows[-1]["id"] if rows else after_id, "scanned": len(rows)}


def index_pending(*, limit: int = 20, connect_fn: Callable = connect) -> list[dict]:
    def handle(event):
        conn = connect_fn()
        try:
            _begin(conn)
            snapshot = _snapshot(conn, event.source_kind, event.source_id)
            if snapshot is None:
                conn.execute("DELETE FROM business_search_documents WHERE source_kind = ? AND source_id = ?",
                             [event.source_kind, event.source_id])
                conn.commit()
                return
            if _sha(snapshot) != event.source_version:
                _enqueue(conn, event.source_kind, event.source_id)
                conn.commit()
                raise index_events.SourceChanged("business source changed before indexing")
            record = snapshot["record"]
            title = record["name"] if event.source_kind == "task" else record["title"]
            parts = [title, record.get("description"), record.get("status"), record.get("resolution")]
            parts += [r["author"] + ": " + r["note"] for r in snapshot["replies"]]
            content = "\n".join(str(p) for p in parts if p)
            d = sql.of(conn)
            columns = ["source_version", "title", "content", "reporter", "recipient"]
            tail = sql.upsert(d, ["source_kind", "source_id"], {
                **{c: sql.incoming(d, c) for c in columns}, "updated_at": sql.now(d)})
            conn.execute("INSERT INTO business_search_documents (source_kind, source_id, " + ", ".join(columns) +
                         ") VALUES (?, ?, ?, ?, ?, ?, ?) " + tail,
                         [event.source_kind, event.source_id, event.source_version, title, content,
                          record.get("reporter"), record.get("recipient")])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
    return index_events.process({"task": handle, "message": handle}, limit=limit, connect_fn=connect_fn)


def search(conn: Any, *, kind: str, query: str, actor: str, limit: int = 20) -> list[dict]:
    if kind not in {"task", "message"} or not query.strip() or not actor:
        raise ValueError("provide a business kind, query and authenticated actor")
    terms = list(dict.fromkeys(query.strip().split()))[:10]
    limit = min(100, max(1, int(limit)))
    # INSTR treats user wildcards literally on both engines.
    where = " AND ".join("INSTR(LOWER(content), LOWER(?)) > 0" for _ in terms)
    participant = " AND (reporter = ? OR recipient = ?)" if kind == "message" else ""
    params = [kind, *terms] + ([actor, actor] if kind == "message" else []) + [limit * 3]
    rows = conn.execute("SELECT source_id, source_version, title, content FROM business_search_documents "
                        f"WHERE source_kind = ? AND {where}{participant} ORDER BY updated_at DESC LIMIT ?", params).fetchall()
    fresh = []
    for row in rows:
        snapshot = _snapshot(conn, kind, row["source_id"])
        # A pending write or an external writer cannot expose a stale answer.
        if snapshot and _sha(snapshot) == row["source_version"]:
            fresh.append(dict(row))
        if len(fresh) >= limit:
            break
    return fresh

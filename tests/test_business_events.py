"""Run task and reply adapters against the same optional mutation protocol."""

from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest

from agentloom_runtime.db import dialect, migrate
from agentloom_runtime.db.adapter import DatabaseSettings, connect, settings_from_url
from agentloom_runtime.memory import index_events
from agentloom_runtime.memory import core_mutations
from agentloom_runtime.memory.business_events import (
    Mutation, MutationEffect, VersionConflict, indexed_snapshot_is_current, run_mutation, source_version,
)

MYSQL_URL = os.environ.get("AGENTLOOM_TEST_MYSQL_URL")


@pytest.fixture(params=["sqlite", "mysql"] if MYSQL_URL else ["sqlite"])
def world(request, tmp_path):
    settings = (settings_from_url(MYSQL_URL) if request.param == "mysql"
                else DatabaseSettings(driver="sqlite", path=str(tmp_path / "business.db")))

    def open_db():
        return connect(settings=settings)

    key = uuid4().hex
    with open_db() as conn:
        migrate.apply_migrations("events", conn=conn)
        migrate.apply_migrations("business", conn=conn)
        conn.execute("CREATE TABLE IF NOT EXISTS a4_fixture_sources "
                     "(id VARCHAR(64) PRIMARY KEY, editor VARCHAR(64), description TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS a4_fixture_replies "
                     "(id VARCHAR(64) PRIMARY KEY, source_id VARCHAR(64), author VARCHAR(64), note TEXT)")
        for field in ("task", "message"):
            actor = "owner" if field == "task" else "participant"
            conn.execute("INSERT INTO a4_fixture_sources VALUES (?, ?, ?)", [key + field, actor, "original"])
        conn.commit()
    try:
        yield open_db, key
    finally:
        with open_db() as conn:
            for kind in ("task", "message"):
                source_id = key + kind
                conn.execute("DELETE FROM a4_fixture_replies WHERE source_id = ?", [source_id])
                conn.execute("DELETE FROM a4_fixture_sources WHERE id = ?", [source_id])
                for table in ("business_versions", "memory_index_events", "business_search_documents"):
                    conn.execute(f"DELETE FROM {table} WHERE source_kind = ? AND source_id = ?", [kind, source_id])
            conn.commit()


def _mutation(world, kind, actor, body, *, expected=None):
    return Mutation(actor, str(uuid4()), "edit_task" if kind == "task" else "reply_message",
                    kind, world[1] + kind, {"text": body}, expected)


def _authorize(conn, mutation):
    suffix = " FOR UPDATE" if dialect.of(conn) == dialect.MYSQL else ""
    row = conn.execute("SELECT editor FROM a4_fixture_sources WHERE id = ?" + suffix, [mutation.source_id]).fetchone()
    if row is None or row["editor"] != mutation.actor:
        raise PermissionError("This actor cannot change the source")


def _snapshot(conn, mutation):
    source = conn.execute("SELECT id, editor, description FROM a4_fixture_sources WHERE id = ?",
                          [mutation.source_id]).fetchone()
    replies = conn.execute("SELECT id, author, note FROM a4_fixture_replies WHERE source_id = ? ORDER BY id",
                           [mutation.source_id]).fetchall()
    return {"source": dict(source), "replies": [dict(row) for row in replies]}


def _apply(conn, mutation):
    if mutation.kind == "task":
        conn.execute("UPDATE a4_fixture_sources SET description = ? WHERE id = ?",
                     [mutation.body["text"], mutation.source_id])
        result = {"task": mutation.source_id}
    else:
        reply = uuid4().hex
        conn.execute("INSERT INTO a4_fixture_replies VALUES (?, ?, ?, ?)",
                     [reply, mutation.source_id, mutation.actor, mutation.body["text"]])
        result = {"reply": reply}
    return MutationEffect(result, _snapshot(conn, mutation))


def _run(world, mutation):
    return run_mutation(world[0], mutation, authorize=_authorize, apply=_apply)


def test_task_mutation_fences_stale_versions_and_rolls_back_all_side_effects(world, monkeypatch):
    first = _mutation(world, "task", "owner", "new description", expected=0)
    receipt = _run(world, first)
    assert receipt == _run(world, first)
    assert receipt["version"] == 1 and receipt["index_state"] == "pending"
    stale = replace(first, event_id=str(uuid4()), body={"text": "stale writer"})
    with pytest.raises(VersionConflict) as conflict:
        _run(world, stale)
    assert conflict.value.actual == 1
    with pytest.raises(ValueError, match="different mutation"):
        _run(world, replace(first, body={"text": "reused event"}))

    def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic index outage")

    monkeypatch.setattr(index_events, "enqueue", unavailable)
    attempt = _mutation(world, "task", "owner", "not committed", expected=1)
    with pytest.raises(RuntimeError, match="index outage"):
        _run(world, attempt)
    with world[0]() as conn:
        assert _snapshot(conn, first)["source"]["description"] == "new description"
        assert source_version(conn, first.kind, first.source_id) == 1
        assert conn.execute("SELECT 1 FROM business_mutations WHERE event_id = ?", [attempt.event_id]).fetchone() is None
        assert index_events.get_state(conn, first.kind, first.source_id)["revision"] == 1


def test_concurrent_reply_replays_share_a_receipt_and_recheck_authorization(world):
    reply = _mutation(world, "message", "participant", "reply I may send")
    barrier = Barrier(2)

    def send():
        barrier.wait(timeout=10)
        return _run(world, reply)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(send), pool.submit(send)]
        first, retried = [item.result(timeout=15) for item in attempts]
    assert first == retried
    with world[0]() as conn:
        assert len(_snapshot(conn, reply)["replies"]) == 1
        conn.execute("UPDATE a4_fixture_sources SET editor = ? WHERE id = ?", ["new-participant", reply.source_id])
        conn.commit()
    with pytest.raises(PermissionError):
        _run(world, reply)
    accepted = _mutation(world, "message", "new-participant", "now authorized")
    assert _run(world, accepted)["version"] == 2


def test_task_and_reply_search_wait_for_the_current_index_revision(world):
    task = _mutation(world, "task", "owner", "searchable description", expected=0)
    reply = _mutation(world, "message", "participant", "searchable reply")
    lookup = {item.source_id: item for item in (task, reply)}
    for item in lookup.values():
        _run(world, item)

    def prepare(event):
        item = lookup[event.source_id]
        with world[0]() as conn:
            snapshot = _snapshot(conn, item)

        def write(conn):
            conn.execute("INSERT INTO business_search_documents "
                         "(source_kind, source_id, source_version, title, content) VALUES (?, ?, ?, ?, ?)",
                         [item.kind, item.source_id, event.source_version, "fixture", str(snapshot)])

        return write

    with world[0]() as conn:
        assert all(not indexed_snapshot_is_current(conn, item.kind, item.source_id, _snapshot(conn, item))
                   for item in lookup.values())
    indexed = index_events.process({"task": prepare, "message": prepare}, connect_fn=world[0])
    assert {item["source_id"] for item in indexed if item["state"] == "indexed"} >= set(lookup)
    with world[0]() as conn:
        assert all(indexed_snapshot_is_current(conn, item.kind, item.source_id, _snapshot(conn, item))
                   for item in lookup.values())
    _run(world, _mutation(world, "message", "participant", "updated after indexing"))
    with world[0]() as conn:
        assert not indexed_snapshot_is_current(conn, reply.kind, reply.source_id, _snapshot(conn, reply))


def test_core_task_and_reply_use_current_permissions_and_index_state(world):
    connect_db, key = world
    task_id, message_id = key + "-task", key + "-message"
    with connect_db() as conn:
        mysql = dialect.of(conn) == dialect.MYSQL
        if mysql:
            migrate.apply_migrations("core", conn=conn, through="001")
        else:
            conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, data_source_type TEXT, name TEXT, "
                         "description TEXT, status TEXT, priority TEXT, assigned_to_user_id TEXT, "
                         "project_id TEXT, due_date TEXT, updated_at TEXT)")
            conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, reporter TEXT, recipient TEXT, title TEXT, "
                         "description TEXT, category TEXT, status TEXT, context TEXT, project_id TEXT, "
                         "resolution TEXT, resolved_by TEXT, resolved_at TEXT, updated_at TEXT)")
            conn.execute("CREATE TABLE message_replies (id INTEGER PRIMARY KEY, message_id TEXT, "
                         "author TEXT, note TEXT, created_at TEXT, draft INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO tasks (id, data_source_type, name, assigned_to_user_id) "
                     "VALUES (?, 'manual', 'Test task', 'owner')", [task_id])
        conn.execute("INSERT INTO messages (id, reporter, recipient, title, description, category, status) "
                     "VALUES (?, 'sender', 'receiver', 'Test message', 'Synthetic', 'fixture', 'open')", [message_id])
        conn.commit()

    def owns_task(actor, row):
        return actor == row["assigned_to_user_id"]

    edit = dict(actor="owner", event_id=str(uuid4()), task_id=task_id, expected_version=0,
                changes={"description": "a searchable task edit"}, may_edit_task=owns_task)
    assert core_mutations.update_task(connect_db, **edit)["version"] == 1
    assert core_mutations.update_task(connect_db, **edit)["version"] == 1
    with pytest.raises(VersionConflict):
        core_mutations.update_task(connect_db, **dict(edit, event_id=str(uuid4())))

    receipt = dict(actor="receiver", event_id=str(uuid4()), message_id=message_id,
                   body="a searchable response", status="resolved")
    result = core_mutations.reply_message(connect_db, **receipt)
    assert core_mutations.reply_message(connect_db, **receipt) == result

    def search(conn, kind, actor):
        return core_mutations.search(conn, kind=kind, actor=actor, query="searchable", may_read_task=owns_task)

    with connect_db() as conn:
        assert search(conn, "task", "owner") == []
        assert search(conn, "message", "receiver") == []
    processed = core_mutations.index_pending(connect_db)
    assert {item["source_id"] for item in processed if item["state"] == "indexed"} == {task_id, message_id}
    with connect_db() as conn:
        assert [row["source_id"] for row in search(conn, "task", "owner")] == [task_id]
        assert [row["source_id"] for row in search(conn, "message", "receiver")] == [message_id]
        assert search(conn, "task", "receiver") == [] and search(conn, "message", "outsider") == []
        conn.execute("UPDATE messages SET recipient = 'new-participant' WHERE id = ?", [message_id])
        conn.commit()
    with pytest.raises(PermissionError):
        core_mutations.reply_message(connect_db, **receipt)
    with connect_db() as conn:
        assert search(conn, "message", "receiver") == []
        assert search(conn, "message", "new-participant") == []
        assert conn.execute("SELECT COUNT(*) FROM message_replies WHERE message_id = ?", [message_id]).fetchone()[0] == 1

    old_event = str(uuid4())
    old_body = {"task_id": task_id, "expected_version": 0, "changes": edit["changes"]}
    old_hash = hashlib.sha256(json.dumps(old_body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with connect_db() as conn:
        conn.execute("INSERT INTO business_mutations (actor, event_id, operation, body_sha256, result_json) "
                     "VALUES (?, ?, ?, ?, ?)", ["owner", old_event, "task_update", old_hash,
                                               json.dumps({"task_id": task_id, "version": 1, "index_state": "pending"})])
        conn.commit()
    assert core_mutations.update_task(connect_db, **dict(edit, event_id=old_event))["version"] == 1


def test_business_schema_is_optional_in_the_installed_entry_point(monkeypatch, tmp_path):
    from agentloom_runtime.session import cli

    db = tmp_path / "session-only.db"
    for key in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(db))
    assert cli.main(["init", "--group", "session"]) == 0
    with connect() as conn:
        assert not dialect.table_exists(conn, "business_mutations")
    assert cli.main(["init", "--group", "events"]) == 0
    assert cli.main(["init", "--group", "business"]) == 0
    with connect() as conn:
        assert dialect.table_exists(conn, "business_mutations")


def _core_tables(conn):
    if dialect.of(conn) == dialect.MYSQL:
        migrate.apply_migrations("core", conn=conn, through="001")
        return
    conn.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, data_source_type TEXT, name TEXT, "
                 "description TEXT, status TEXT, priority TEXT, assigned_to_user_id TEXT, "
                 "project_id TEXT, due_date TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS messages (id TEXT PRIMARY KEY, reporter TEXT, recipient TEXT, "
                 "title TEXT, description TEXT, category TEXT NOT NULL, severity TEXT DEFAULT 'medium', "
                 "status TEXT, context TEXT, project_id TEXT, resolution TEXT, resolved_by TEXT, "
                 "resolved_at TEXT, created_at TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS message_replies (id INTEGER PRIMARY KEY, message_id TEXT, "
                 "author TEXT, note TEXT, created_at TEXT, draft INTEGER DEFAULT 0)")


def test_send_message_is_idempotent_indexed_and_accepts_receipts_recorded_before_the_adapter(world):
    connect_db, key = world
    with connect_db() as conn:
        _core_tables(conn)
        conn.commit()
    sender, receiver = "sender-" + key, "receiver-" + key
    send = dict(actor=sender, event_id=str(uuid4()), recipient=receiver, title="Plan review",
                body="a searchable note " + key, category="team_message", severity="normal",
                context={"email_message_id": "<synthetic-message-id>"}, project_id=None)
    first = core_mutations.send_message(connect_db, **send)
    assert first == core_mutations.send_message(connect_db, **send)
    assert first["message_id"] == core_mutations.message_id_for(sender, send["event_id"])
    assert first["status"] == "open" and first["version"] == 1
    with pytest.raises(ValueError):
        core_mutations.send_message(connect_db, **dict(send, body="a different body"))
    with connect_db() as conn:
        row = conn.execute("SELECT reporter, recipient, category, severity, context FROM messages WHERE id = ?",
                           [first["message_id"]]).fetchone()
        assert (row["reporter"], row["recipient"], row["category"], row["severity"]) == (
            sender, receiver, "team_message", "normal")
        context = row["context"]
        assert (json.loads(context) if isinstance(context, str) else context) == send["context"]

    reply = core_mutations.reply_message(connect_db, actor=receiver, event_id=str(uuid4()),
                                         message_id=first["message_id"], body="received", status="in_progress")
    assert reply["version"] == 2 and reply["status"] == "in_progress"
    core_mutations.index_pending(connect_db)
    with connect_db() as conn:
        hits = core_mutations.search(conn, kind="message", actor=receiver, query="searchable " + key,
                                     may_read_task=lambda *_: False)
        assert [hit["source_id"] for hit in hits] == [first["message_id"]]
        assert core_mutations.search(conn, kind="message", actor="outsider", query="searchable",
                                     may_read_task=lambda *_: False) == []

    # A send recorded by the earlier adapter stored the SHA-256 of the request body alone.
    old_event = str(uuid4())
    old_body = dict(send, event_id=old_event)
    old_data = {name: old_body[name] for name in
                ("recipient", "title", "body", "category", "severity", "context", "project_id")}
    old_hash = hashlib.sha256(json.dumps(old_data, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest()
    old_result = {"message_id": core_mutations.message_id_for(sender, old_event), "status": "open",
                  "index_state": "pending"}
    with connect_db() as conn:
        conn.execute("INSERT INTO business_mutations (actor, event_id, operation, body_sha256, result_json) "
                     "VALUES (?, ?, 'message_send', ?, ?)", [sender, old_event, old_hash, json.dumps(old_result)])
        conn.commit()
    assert core_mutations.send_message(connect_db, **dict(send, event_id=old_event)) == old_result


def test_enqueue_existing_makes_rows_written_before_the_adapter_searchable(world):
    connect_db, key = world
    owner, other = "owner-" + key, "other-" + key
    task_id, mine, theirs = key + "-t", key + "-m1", key + "-m2"
    with connect_db() as conn:
        _core_tables(conn)
        conn.execute("INSERT INTO tasks (id, data_source_type, name, description, assigned_to_user_id) "
                     "VALUES (?, 'manual', 'Legacy task', ?, ?)", [task_id, "findable " + key, owner])
        for message_id, reporter, recipient in ((mine, other, owner), (theirs, other, "third-" + key)):
            conn.execute("INSERT INTO messages (id, reporter, recipient, title, description, category, status) "
                         "VALUES (?, ?, ?, 'Legacy', ?, 'team_message', 'open')",
                         [message_id, reporter, recipient, "findable " + key])
        # An index document left by an earlier fingerprint format must not be served.
        conn.execute("INSERT INTO business_search_documents (source_kind, source_id, source_version, title, "
                     "content, reporter, recipient) VALUES ('message', ?, ?, 'Legacy', ?, ?, ?)",
                     [mine, "0" * 64, "findable " + key, other, owner])
        conn.commit()

    def owns(actor, row):
        return actor == row["assigned_to_user_id"]

    def search(kind):
        with connect_db() as conn:
            return [hit["source_id"] for hit in core_mutations.search(
                conn, kind=kind, actor=owner, query="findable " + key, may_read_task=owns)]

    assert search("message") == [] and search("task") == []
    with connect_db() as conn:
        assert core_mutations.get_task(conn, task_id)["version"] == 0
    batch = core_mutations.enqueue_existing(connect_db, kind="message", actor=owner, after_id=key)
    assert batch["queued"] == 1 and batch["after_id"] == mine
    assert core_mutations.enqueue_existing(connect_db, kind="task", actor=owner, after_id=key)["queued"] >= 1
    core_mutations.index_pending(connect_db, limit=100)
    assert search("message") == [mine] and search("task") == [task_id]
    with connect_db() as conn:
        assert core_mutations.get_task(conn, task_id)["version"] == 0
        assert source_version(conn, "message", mine) == 0
        conn.execute("DELETE FROM business_search_documents WHERE source_id IN (?, ?, ?)", [task_id, mine, theirs])
        conn.execute("DELETE FROM memory_index_events WHERE source_id IN (?, ?, ?)", [task_id, mine, theirs])
        conn.execute("DELETE FROM business_versions WHERE source_id IN (?, ?, ?)", [task_id, mine, theirs])
        conn.commit()


def test_message_vectors_skip_managed_messages_when_business_reads_are_on(monkeypatch):
    import numpy as np
    from agentloom_runtime.memory import message_index

    meta = [{"message_id": mid, "chunk_type": "body", "reply_id": None} for mid in ("managed", "legacy")]
    monkeypatch.setattr(message_index, "_ensure_matrix", lambda model=None: (np.eye(2, dtype=np.float32), meta))
    monkeypatch.setattr(message_index, "_managed_message_ids", lambda rows: {"managed"})
    monkeypatch.delenv("AGENTLOOM_BUSINESS_READS", raising=False)
    assert {m["message_id"] for m, _ in message_index.search_message_chunks_by_vector([1.0, 1.0])} == {
        "managed", "legacy"}
    monkeypatch.setenv("AGENTLOOM_BUSINESS_READS", "1")
    assert [m["message_id"] for m, _ in message_index.search_message_chunks_by_vector([1.0, 1.0])] == ["legacy"]

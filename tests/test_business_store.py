"""Transactional business behavior on SQLite and optional disposable MySQL."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from agentloom_runtime.db import migrate
from agentloom_runtime.memory import business_store as business
from agentloom_runtime.memory import index_events
from agentloom_runtime.session import store
from test_session_store_backends import backend


@pytest.fixture
def business_db(backend):
    with store.connect() as conn:
        if backend == "sqlite":
            conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT, status TEXT, "
                         "priority TEXT, assigned_to_user_id TEXT, project_id TEXT, due_date TEXT, updated_at TEXT)")
            conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, reporter TEXT NOT NULL, recipient TEXT, title TEXT, "
                         "description TEXT, category TEXT, severity TEXT, status TEXT, context TEXT, project_id TEXT, "
                         "resolution TEXT, resolved_by TEXT, resolved_at TEXT, created_at TEXT, updated_at TEXT)")
            conn.execute("CREATE TABLE message_replies (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT, "
                         "author TEXT, note TEXT, created_at TEXT, draft INTEGER DEFAULT 0)")
            conn.commit()
        else:
            migrate.apply_migrations("core", conn=conn, through="001")
        migrate.apply_migrations("events", conn=conn)
        migrate.apply_migrations("business", conn=conn)
        for table in ("message_replies", "messages", "tasks", "business_mutations", "business_versions",
                      "business_search_documents", "memory_index_events"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("INSERT INTO tasks (id, name, data_source_type, description, status, priority) "
                     "VALUES ('task-one', 'Synthetic acceptance task', 'manual', 'original description', 'pending', 'medium')"
                     if backend == "mysql" else
                     "INSERT INTO tasks (id, name, description, status, priority) VALUES "
                     "('task-one', 'Synthetic acceptance task', 'original description', 'pending', 'medium')")
        conn.commit()
    return backend


def write(fn, **kwargs):
    with store.connect() as conn:
        try:
            result = fn(conn, **kwargs)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def task():
    with store.connect() as conn:
        return business.get_task(conn, "task-one")


def send(**kwargs):
    return write(business.send_message, actor="alice", event_id=str(uuid4()), recipient="bob",
                 title="Synthetic message", body="Message content for isolated acceptance testing", **kwargs)


def test_task_versions_conflict_and_event_retry_is_idempotent(business_db):
    assert task()["version"] == 0
    args = dict(actor="owner", event_id=str(uuid4()), task_id="task-one", expected_version=0,
                changes={"description": "updated on host A"})
    result = write(business.update_task, **args)
    assert result["version"] == 1 and task()["description"] == "updated on host A"
    assert write(business.update_task, **args) == result
    with pytest.raises(business.TaskConflict) as conflict:
        write(business.update_task, **dict(args, event_id=str(uuid4()), changes={"description": "stale host B"}))
    assert conflict.value.actual == 1 and task()["version"] == 1
    with pytest.raises(ValueError, match="different operation or body"):
        write(business.update_task, **dict(args, changes={"description": "rewritten event"}))


def test_two_task_writers_cannot_both_advance_the_same_version(business_db):
    barrier = Barrier(2)
    def update(actor):
        barrier.wait(timeout=5)
        try:
            return write(business.update_task, actor=actor, event_id=str(uuid4()), task_id="task-one",
                         expected_version=0, changes={"description": actor})["version"]
        except business.TaskConflict:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, ["host-a", "host-b"]))
    assert sorted(results, key=str) == [1, "conflict"]
    assert task()["version"] == 1


def test_source_receipt_and_index_event_roll_back_together(business_db, monkeypatch):
    def fail(*a, **kw):
        raise RuntimeError("synthetic queue outage")
    monkeypatch.setattr(index_events, "enqueue", fail)
    with pytest.raises(RuntimeError):
        write(business.update_task, actor="owner", event_id=str(uuid4()), task_id="task-one",
              expected_version=0, changes={"description": "must roll back"})
    assert task()["version"] == 0 and task()["description"] == "original description"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM business_mutations").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM memory_index_events").fetchone()["n"] == 0


def test_send_and_reply_retries_do_not_duplicate_business_rows(business_db):
    args = dict(actor="alice", event_id=str(uuid4()), recipient="bob", title="Synthetic message", body="isolated body")
    first = write(business.send_message, **args)
    assert write(business.send_message, **args) == first
    reply = dict(actor="bob", event_id=str(uuid4()), message_id=first["message_id"], body="accepted reply", status="resolved")
    result = write(business.reply_message, **reply)
    assert write(business.reply_message, **reply) == result
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"] == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM message_replies").fetchone()["n"] == 1
        assert conn.execute("SELECT status FROM messages").fetchone()["status"] == "resolved"
        state = index_events.get_state(conn, "message", first["message_id"])
        assert state["revision"] == 2 and state["state"] == "pending"
    with pytest.raises(PermissionError):
        write(business.reply_message, **dict(reply, actor="mallory", event_id=str(uuid4())))


def test_concurrent_send_retries_share_one_receipt(business_db):
    barrier = Barrier(2)
    args = dict(actor="alice", event_id=str(uuid4()), recipient="bob", title="Concurrent fixture", body="synthetic message body")
    def attempt(_):
        barrier.wait(timeout=5)
        return write(business.send_message, **args)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, [0, 1]))
    assert results[0] == results[1]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"] == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM business_mutations").fetchone()["n"] == 1


def test_business_search_is_scoped_and_suppresses_stale_index_answers(business_db):
    message = send()
    write(business.update_task, actor="owner", event_id=str(uuid4()), task_id="task-one", expected_version=0,
          changes={"description": "searchable task revision one"})
    with store.connect() as conn:
        assert business.search(conn, kind="task", query="searchable", actor="owner") == []
    results = business.index_pending(connect_fn=store.connect)
    assert len(results) == 2 and all(r["state"] == "indexed" for r in results)
    with store.connect() as conn:
        assert business.search(conn, kind="task", query="searchable", actor="owner")
        assert business.search(conn, kind="message", query="isolated acceptance", actor="alice")
        assert business.search(conn, kind="message", query="isolated acceptance", actor="bob")
        assert business.search(conn, kind="message", query="isolated acceptance", actor="mallory") == []
    write(business.update_task, actor="owner", event_id=str(uuid4()), task_id="task-one", expected_version=1,
          changes={"description": "fresh replacement revision two"})
    with store.connect() as conn:
        assert business.search(conn, kind="task", query="searchable", actor="owner") == []
    assert business.index_pending(connect_fn=store.connect)[0]["state"] == "indexed"
    with store.connect() as conn:
        assert business.search(conn, kind="task", query="fresh replacement", actor="owner")
    assert message["message_id"]


def test_business_index_catches_unannounced_external_source_change(business_db):
    write(business.update_task, actor="owner", event_id=str(uuid4()), task_id="task-one", expected_version=0,
          changes={"description": "queued old content"})
    with store.connect() as conn:
        conn.execute("UPDATE tasks SET description = 'external latest content' WHERE id = 'task-one'")
        conn.commit()
    results = business.index_pending(connect_fn=store.connect)
    assert [r["state"] for r in results] == ["pending", "indexed"]
    with store.connect() as conn:
        assert business.search(conn, kind="task", query="external latest", actor="owner")


def test_business_cutover_excludes_stale_vectors_even_from_a_warm_cache(business_db, monkeypatch):
    import numpy as np
    from agentloom_runtime.memory import message_index
    message = send()
    row = {"message_id": message["message_id"], "chunk_type": "message", "reply_id": None}
    monkeypatch.setattr(message_index, "_ensure_matrix", lambda model: (np.array([[1., 0.]]), [row]))
    monkeypatch.setattr(message_index, "connect", store.connect)
    monkeypatch.setenv("AGENTLOOM_BUSINESS_READS", "1")
    assert message_index.search_message_chunks_by_vector([1., 0.]) == []


def test_existing_task_backfill_keeps_source_version_and_is_idempotent(business_db):
    assert task()["version"] == 0
    before = task()
    first = write(business.enqueue_existing, kind="task", actor="owner", limit=1)
    assert first["queued"] == 1 and task() == before
    assert business.index_pending(connect_fn=store.connect)[0]["state"] == "indexed"
    second = write(business.enqueue_existing, kind="task", actor="owner", limit=1)
    assert second == first and business.index_pending(connect_fn=store.connect) == []
    assert write(business.enqueue_existing, kind="task", actor="owner", after_id=first["after_id"])["scanned"] == 0
    with store.connect() as conn:
        assert business.search(conn, kind="task", query="original description", actor="owner")


def test_message_backfill_is_participant_scoped_and_registers_version_zero(business_db, monkeypatch):
    import numpy as np
    from agentloom_runtime.memory import message_index
    with store.connect() as conn:
        for identity, sender, recipient in (("owner-seed", "alice", "bob"), ("other-seed", "charlie", "dave")):
            conn.execute("INSERT INTO messages (id, reporter, recipient, title, description, category, severity, status) "
                         "VALUES (?, ?, ?, 'Synthetic', 'existing synthetic message content', 'team_message', 'normal', 'open')",
                         [identity, sender, recipient])
        conn.commit()
    assert write(business.enqueue_existing, kind="message", actor="alice")["queued"] == 1
    with store.connect() as conn:
        rows = conn.execute("SELECT source_id, version FROM business_versions").fetchall()
        assert [(row["source_id"], row["version"]) for row in rows] == [("owner-seed", 0)]
    row = {"message_id": "owner-seed", "chunk_type": "message", "reply_id": None}
    monkeypatch.setattr(message_index, "_ensure_matrix", lambda model: (np.array([[1., 0.]]), [row]))
    monkeypatch.setattr(message_index, "connect", store.connect)
    monkeypatch.setenv("AGENTLOOM_BUSINESS_READS", "1")
    assert message_index.search_message_chunks_by_vector([1., 0.]) == []

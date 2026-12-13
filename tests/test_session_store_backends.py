"""Working-session memory against real databases: SQLite always, MySQL when configured.

The session store's other tests use fakes and check SQL text. These run the public
API against a real engine, so they check behaviour: the same assertions must hold
on the local SQLite store and on MySQL.

MySQL runs when ``AGENTLOOM_TEST_MYSQL_URL`` is a ``mysql://`` URL for a **disposable**
database, such as a throwaway local server. The tests delete every row in the
session tables there. Never point it at a database whose data matters.
"""

from __future__ import annotations

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime

import pytest

from agentloom_runtime.db import connect, migrate
from agentloom_runtime.session import store
from agentloom_runtime.session.identity import HostContext

MYSQL_URL = os.environ.get("AGENTLOOM_TEST_MYSQL_URL", "").strip()
MYSQL_SOCKET = os.environ.get("AGENTLOOM_TEST_OWNER_MYSQL_SOCKET", "").strip()
BACKENDS = ["sqlite"] + (["mysql"] if MYSQL_URL or MYSQL_SOCKET else [])

#: Deleted before each MySQL test, children first (foreign keys are off meanwhile).
_MYSQL_TABLES = (
    "session_hosts", "session_checkpoints", "session_transcript_chunks",
    "session_transcripts", "agent_sessions", "workspace_aliases",
)

A, OP, WS = "agent-x", "keven", "git.example.org/lab/repo"
HOST_A = HostContext("host-a", "cursor", "/work/a")
HOST_B = HostContext("host-b", "vscode", "/work/b")


@pytest.fixture(params=BACKENDS)
def backend(request, tmp_path, monkeypatch):
    disposable_database = None
    admin = None
    for name in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL", "AGENTLOOM_DB_DRIVER", "AGENTLOOM_DB_PATH",
                 "AGENTLOOM_DB_HOST", "AGENTLOOM_DB_NAME", "AGENTLOOM_DB_USER", "AGENTLOOM_DB_PASSWORD",
                 "AGENTLOOM_SESSION_LIVE_MINUTES", "AGENTLOOM_SESSION_STALE_LANE_HOURS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    if request.param == "sqlite":
        monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
        monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "local.db"))
        migrate.apply_migrations(group="session")
    elif MYSQL_SOCKET:
        import pymysql
        from agentloom_runtime.db.adapter import MySQLConnectionAdapter
        disposable_database = "session_events_test_" + uuid.uuid4().hex
        admin = pymysql.connect(unix_socket=MYSQL_SOCKET, user="root", autocommit=True)
        with admin.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{disposable_database}`")
        def open_db():
            return MySQLConnectionAdapter(pymysql.connect(unix_socket=MYSQL_SOCKET, user="root",
                database=disposable_database, charset="utf8mb4"))
        monkeypatch.setattr(store, "connect", open_db)
        with open_db() as conn:
            migrate.apply_migrations(group="session", conn=conn)
    else:
        monkeypatch.setenv("DATABASE_URL", MYSQL_URL)
        migrate.apply_migrations(group="session")
        conn = connect()
        try:
            conn.execute("SET FOREIGN_KEY_CHECKS = 0")
            for table in _MYSQL_TABLES:
                conn.execute(f"DELETE FROM {table}")
            conn.execute("SET FOREIGN_KEY_CHECKS = 1")
            conn.commit()
        finally:
            conn.close()
    try:
        yield request.param
    finally:
        if admin:
            with admin.cursor() as cursor:
                cursor.execute(f"DROP DATABASE `{disposable_database}`")
            admin.close()


@pytest.fixture
def event_backend(backend):
    with store.connect() as conn:
        migrate.apply_migrations(group="events", conn=conn)
        conn.execute("DELETE FROM memory_index_events")
        conn.commit()
    return backend


def _open(lane="default", host=HOST_A, **kw):
    return store.open_session(A, OP, WS, host=host, lane=lane, **kw)


def _updated_at(session_id: str) -> datetime:
    return datetime.fromisoformat(store.get_session(session_id).updated_at)


def test_open_is_idempotent_per_identity_and_lane(backend):
    first, created = _open(title="main work")
    again, created_again = _open()
    assert created and not created_again
    assert again.session_id == first.session_id
    other, created_other = _open(lane="review")
    assert created_other and other.session_id != first.session_id


def test_identity_compares_case_insensitively_like_mysql(backend):
    session, _ = _open()
    found = store.resume(A, OP, WS.upper(), host=HOST_A)
    assert found is not None and found.session.session_id == session.session_id


def test_checkpoint_resume_and_age(backend):
    session, _ = _open()
    assert store.hours_since_last_checkpoint(session.session_id) is None
    created_updated = _updated_at(session.session_id)
    time.sleep(0.02)
    cp = store.checkpoint(session.session_id, next_action="apply the migration to dev",
                          decisions=["use lanes"], host=HOST_A)
    pack = store.resume(A, OP, WS, host=HOST_A)
    assert pack.checkpoint["checkpoint_id"] == cp
    assert pack.checkpoint["next_action"] == "apply the migration to dev"
    assert pack.checkpoint["decisions"] == ["use lanes"]
    assert pack.session.last_checkpoint_at is not None
    assert _updated_at(session.session_id) > created_updated, "a checkpoint moves updated_at"
    age = store.hours_since_last_checkpoint(session.session_id)
    assert age is not None and 0 <= age < 0.1


def test_checkpoint_retry_is_idempotent_and_binds_body_to_event(backend):
    session, _ = _open()
    args = dict(event_id=str(uuid.uuid4()), occurred_at="2026-12-12T10:00:00+00:00",
                next_action="original", expected_checkpoint_id=None, check_previous=True, host=HOST_A)
    cp = store.checkpoint(session.session_id, **args)
    assert store.checkpoint(session.session_id, **args) == cp
    assert len(store.list_checkpoints(session.session_id)) == 1
    event = store.get_checkpoint(session.session_id, cp)["payload"]["checkpoint_event"]
    assert event["occurred_at"] == args["occurred_at"]
    with pytest.raises(ValueError, match="different body"):
        store.checkpoint(session.session_id, **dict(args, next_action="changed"))


def test_old_offline_progress_cannot_replace_head_or_supersede_decisions(backend):
    session, _ = _open()
    first = store.checkpoint(session.session_id, next_action="old", decisions=["first"])
    current = store.checkpoint(session.session_id, next_action="new from host B", host=HOST_B)
    updated = _updated_at(session.session_id)
    old = store.checkpoint(session.session_id, next_action="offline host A", decisions=["stale"],
                           payload={"supersedes": [first]}, host=HOST_A,
                           expected_checkpoint_id=first, check_previous=True)
    assert store.get_checkpoint(session.session_id, old)["payload"]["checkpoint_event"]["historical"]
    assert store.resume(A, OP, WS).checkpoint["checkpoint_id"] == current
    assert _updated_at(session.session_id) == updated
    assert store.list_checkpoints(session.session_id, include_history=False)[0]["checkpoint_id"] == current
    assert {d["decision"] for d in store.list_decisions(session.session_id)} == {"first"}
    assert store.list_decisions(session.session_id)[0]["superseded_by"] is None


def test_two_hosts_racing_the_same_predecessor_keep_one_current_head(backend):
    session, _ = _open()
    first = store.checkpoint(session.session_id, next_action="start")
    barrier = Barrier(2)
    def write(host):
        barrier.wait(timeout=5)
        return store.checkpoint(session.session_id, next_action=host.host_hint, host=host,
                                expected_checkpoint_id=first, check_previous=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(write, [HOST_A, HOST_B]))
    rows = [store.get_checkpoint(session.session_id, cp) for cp in ids]
    assert sum(row["payload"]["checkpoint_event"]["historical"] for row in rows) == 1
    winner = next(row for row in rows if not row["payload"]["checkpoint_event"]["historical"])
    assert store.resume(A, OP, WS).checkpoint["checkpoint_id"] == winner["checkpoint_id"]


def test_spool_retries_lost_acknowledgement_and_keeps_offline_order(backend, tmp_path):
    from agentloom_runtime.session.remote import Spool
    from agentloom_runtime.session.codec import RemoteUnavailable
    identity = dict(agent_id=A, operator_id=OP, workspace_key=WS, lane="default")
    session, _ = _open()
    first = store.checkpoint(session.session_id, next_action="start")
    spool = Spool(tmp_path / "spool")
    spool.remember(identity, session.session_id, first)
    spool.add({"identity": identity, "checkpoint": {"next_action": "offline one", "host": HOST_A}})
    spool.add({"identity": identity, "checkpoint": {"next_action": "offline two", "host": HOST_A}})
    # Reverse filename timestamps to simulate a clock correction. The causal
    # chain, rather than lexical filename order, still determines replay.
    first_path, second_path = spool.entries()
    second_path.rename(second_path.with_name("00000000-" + second_path.name))
    assert spool.entries()[0] == first_path
    class LostAck:
        failed = False
        def __getattr__(self, name):
            return getattr(store, name)
        def checkpoint(self, *a, **kw):
            result = store.checkpoint(*a, **kw)
            if not self.failed:
                self.failed = True
                raise RemoteUnavailable("acknowledgement lost")
            return result
    remote = LostAck()
    with pytest.raises(RemoteUnavailable):
        spool.flush(remote)
    assert len(spool.entries()) == 2
    results = spool.flush(remote)
    assert [r["status"] for r in results] == ["saved", "saved"]
    assert spool.entries() == []
    assert len(store.list_checkpoints(session.session_id)) == 3
    assert store.resume(A, OP, WS).checkpoint["next_action"] == "offline two"


def test_spool_unknown_baseline_and_parked_sessions_cannot_change_progress(backend, tmp_path):
    from agentloom_runtime.session.remote import Spool
    identity = dict(agent_id=A, operator_id=OP, workspace_key=WS, lane="default")
    session, _ = _open()
    current = store.checkpoint(session.session_id, next_action="current")
    spool = Spool(tmp_path / "spool")
    spool.add({"identity": identity, "checkpoint": {"next_action": "unknown baseline"}})
    assert spool.flush(store)[0]["status"] == "history_conflict"
    assert store.resume(A, OP, WS).checkpoint["checkpoint_id"] == current
    store.park_session(session.session_id)
    parked = store.checkpoint(session.session_id, next_action="late event",
                              expected_checkpoint_id=current, check_previous=True)
    assert store.get_checkpoint(session.session_id, parked)["payload"]["checkpoint_event"]["historical"]


def test_index_event_rolls_back_with_the_source_transaction(event_backend):
    from agentloom_runtime.memory import index_events as events
    session, _ = _open()
    with store.connect() as conn:
        conn.execute("UPDATE agent_sessions SET title = 'uncommitted' WHERE session_id = ?", [session.session_id])
        events.enqueue(conn, "transcript", "one", "a" * 64)
        conn.rollback()
    with store.connect() as conn:
        assert events.get_state(conn, "transcript", "one") is None
    assert store.get_session(session.session_id).title != "uncommitted"


def test_index_failure_replays_without_rewriting_source(event_backend):
    from agentloom_runtime.memory import index_events as events
    with store.connect() as conn:
        events.enqueue(conn, "transcript", "one", "a" * 64)
        conn.commit()
    def broken(event):
        raise RuntimeError("private source text must not enter the outbox error")
    result = events.process({"transcript": broken}, connect_fn=store.connect)
    assert result[0]["state"] == "pending" and result[0]["error_code"] == "RuntimeError"
    with store.connect() as conn:
        row = events.get_state(conn, "transcript", "one")
        assert row["attempts"] == 1 and row["error_code"] == "RuntimeError"
        conn.execute("UPDATE memory_index_events SET available_at = '2000-01-01 00:00:00'")
        conn.commit()
    seen = []
    result = events.process({"transcript": seen.append}, connect_fn=store.connect)
    assert len(seen) == 1 and result[0]["state"] == "indexed"
    with store.connect() as conn:
        events.enqueue(conn, "transcript", "one", "a" * 64)
        conn.commit()
        assert events.get_state(conn, "transcript", "one")["revision"] == 1
    assert events.process({"transcript": seen.append}, connect_fn=store.connect) == []


def test_source_edit_during_indexing_preserves_new_revision(event_backend):
    from agentloom_runtime.memory import index_events as events
    with store.connect() as conn:
        events.enqueue(conn, "transcript", "one", "a" * 64)
        conn.commit()
    old = events.claim(["transcript"], connect_fn=store.connect)
    with store.connect() as conn:
        events.enqueue(conn, "transcript", "one", "b" * 64)
        conn.commit()
    assert events.claim(["transcript"], connect_fn=store.connect) is None
    assert events.finish(old, connect_fn=store.connect) == "pending"
    new = events.claim(["transcript"], connect_fn=store.connect)
    assert new.source_version == "b" * 64 and new.revision == 2
    assert events.finish(new, connect_fn=store.connect) == "indexed"


def test_expired_worker_cannot_acknowledge_a_replacement_lease(event_backend):
    from agentloom_runtime.memory import index_events as events
    with store.connect() as conn:
        events.enqueue(conn, "transcript", "one", "a" * 64)
        conn.commit()
    old = events.claim(["transcript"], connect_fn=store.connect)
    with store.connect() as conn:
        conn.execute("UPDATE memory_index_events SET lease_until = '2000-01-01 00:00:00'")
        conn.commit()
    new = events.claim(["transcript"], connect_fn=store.connect)
    assert old.lease_token != new.lease_token
    assert events.finish(old, connect_fn=store.connect) == "lease_lost"
    assert events.finish(new, connect_fn=store.connect) == "indexed"


def test_summary_checkpoint_does_not_discover_or_upload_transcripts(backend, monkeypatch, tmp_path, capsys):
    from agentloom_runtime.session import cli
    monkeypatch.setenv("AGENTLOOM_SESSION_SPOOL", str(tmp_path / "spool"))
    def unexpected(*a, **kw):
        pytest.fail("summary checkpoint attempted transcript discovery")
    monkeypatch.setattr(cli, "discover_transcripts", unexpected)
    assert cli.main(["checkpoint", "--agent", A, "--operator", OP, "--workspace", WS,
                     "--next", "summary only", "--no-vcs", "--json"]) == 0
    import json
    result = json.loads(capsys.readouterr().out)
    assert result["checkpoint_state"] == "saved" and result["archive_state"] == "not_requested"
    assert result["transcripts"] == []


def test_archive_selection_uses_exact_host_ref_and_source_workspace(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from agentloom_runtime.session import cli
    seen = []
    newest = SimpleNamespace(host="cursor", ref="newest")
    chosen = SimpleNamespace(host="cursor", ref="chosen")
    def discover(path, host=None):
        seen.append((path, host))
        return [newest, chosen]
    monkeypatch.setattr(cli, "discover_transcripts", discover)
    assert cli._selected_sources(tmp_path / "actual-ide-workspace", "cursor", "chosen") == [chosen]
    assert seen == [(tmp_path / "actual-ide-workspace", "cursor")]
    for host, ref in [(None, "chosen"), ("cursor", None), ("cursor", "missing")]:
        with pytest.raises(SystemExit):
            cli._selected_sources(tmp_path, host, ref)


def test_archive_and_index_are_separate_durable_states(event_backend):
    if event_backend != "mysql":
        pytest.skip("archive needs MySQL")
    from agentloom_runtime.session.transcript import TranscriptDocument, TranscriptTurn, TranscriptBlock
    doc = TranscriptDocument(source_host="cursor", source_ref="authorized-conversation", turns=[
        TranscriptTurn(seq=1, role="human", blocks=[TranscriptBlock(type="text", text="synthetic archival acceptance fixture")])])
    transcript_id, changed = store.store_transcript(doc, WS, agent_id=A)
    assert changed and store.load_transcript(transcript_id=transcript_id).turn_count == 1
    assert store.get_transcript_index_state(transcript_id)["state"] == "pending"
    assert store.index_pending()[0]["state"] == "indexed"
    state = store.get_transcript_index_state(transcript_id)
    assert state["indexed_version"] == state["source_version"]
    assert store.search_archive("archival acceptance", workspace_key=WS, agent_id=A)
    assert store.store_transcript(doc, WS, agent_id=A) == (transcript_id, False)
    assert store.index_pending() == []
    with pytest.raises(PermissionError):
        store.store_transcript(doc, WS, agent_id="other-agent")


def test_archive_job_is_atomic_and_a_stale_indexer_cannot_write_old_chunks(event_backend, monkeypatch):
    if event_backend != "mysql":
        pytest.skip("archive needs MySQL")
    from agentloom_runtime.memory import index_events as events
    from agentloom_runtime.session.transcript import TranscriptDocument, TranscriptTurn, TranscriptBlock
    def document(text):
        return TranscriptDocument(source_host="cursor", source_ref="atomic-fixture", turns=[
            TranscriptTurn(seq=1, role="human", blocks=[TranscriptBlock(type="text", text=text + " with enough synthetic prose to enter the search index")])])
    original_enqueue = events.enqueue
    def fail(*a, **kw):
        raise RuntimeError("queue temporarily unavailable")
    monkeypatch.setattr(events, "enqueue", fail)
    with pytest.raises(RuntimeError):
        store.store_transcript(document("first synthetic revision"), WS, agent_id=A)
    assert store.load_transcript(source_ref="atomic-fixture") is None
    monkeypatch.setattr(events, "enqueue", original_enqueue)
    transcript_id, _ = store.store_transcript(document("first synthetic revision"), WS, agent_id=A)
    captured = store._load_transcript_row(transcript_id=transcript_id)
    store.store_transcript(document("second synthetic revision"), WS, agent_id=A)
    original_load = store._load_transcript_row
    monkeypatch.setattr(store, "_load_transcript_row", lambda **kw: captured)
    with pytest.raises(events.SourceChanged):
        store.index_transcript(transcript_id, model="test-model")
    monkeypatch.setattr(store, "_load_transcript_row", original_load)
    assert store.index_pending()[0]["state"] == "indexed"
    hits = store.search_archive("second synthetic revision", workspace_key=WS, agent_id=A)
    assert hits and "second synthetic revision" in hits[0].snippet


def test_park_and_resume_fall_back_to_the_most_recently_parked(backend):
    older, _ = _open(title="older")
    assert store.park_session(older.session_id) is True
    assert store.park_session(older.session_id) is False, "parking a parked session is a no-op"
    time.sleep(0.02)
    newer, created = _open(title="newer")
    assert created and newer.session_id != older.session_id
    time.sleep(0.02)
    assert store.park_session(newer.session_id) is True
    pack = store.resume(A, OP, WS, host=HOST_A)
    assert pack.session.session_id == newer.session_id, "the session parked last is resumed"
    assert pack.session.status == "parked"


def test_renaming_does_not_move_updated_at(backend):
    session, _ = _open(title="first name")
    before = _updated_at(session.session_id)
    time.sleep(0.02)
    renamed = store.set_session_title(session.session_id, "what it became")
    assert renamed.title == "what it became"
    assert _updated_at(session.session_id) == before, "a rename must not look like activity"


def test_fork_is_refused_while_another_host_is_active_unless_forced(backend):
    session, _ = _open(host=HOST_A)
    assert [h["host"] for h in store.live_hosts(session.session_id)] == ["host-a"]
    with pytest.raises(store.SessionInUseError):
        _open(host=HOST_B, parent_session_id=session.session_id, fork_reason="host_switch")
    child, created = _open(host=HOST_B, parent_session_id=session.session_id,
                           fork_reason="host_switch", force=True)
    assert created and child.parent_session_id == session.session_id
    assert store.get_session(session.session_id).status == "parked"
    lineage = store.get_session_lineage(child.session_id)
    assert [a["session_id"] for a in lineage["ancestors"]] == [session.session_id]
    roots = store.get_workspace_session_tree(WS)
    assert [r["session_id"] for r in roots] == [session.session_id]
    assert [c["session_id"] for c in roots[0]["children"]] == [child.session_id]


def test_resume_lists_other_open_lanes(backend):
    _open(lane="default")
    _open(lane="review", host=HOST_B)
    pack = store.resume(A, OP, WS, lane="default", host=HOST_A)
    assert [lane["lane"] for lane in pack.other_lanes] == ["review"]
    assert pack.other_lanes[0]["idle_hours"] == 0 and pack.other_lanes[0]["stale"] is False


def test_decisions_are_listed_newest_first(backend):
    session, _ = _open()
    store.checkpoint(session.session_id, decisions=["first"])
    time.sleep(0.02)
    store.checkpoint(session.session_id, decisions=["second"])
    assert [d["decision"] for d in store.list_decisions(session.session_id)] == ["second", "first"]


def test_workspace_alias_refiles_sessions_without_dating_them(backend):
    old_ws = "git.example.org/old/repo"
    session, _ = store.open_session(A, OP, old_ws, host=HOST_A)
    before = _updated_at(session.session_id)
    time.sleep(0.02)
    result = store.add_workspace_alias(old_ws, WS, note="remote moved", migrate_existing=True)
    assert result["moved"]["agent_sessions"] == 1
    assert store.resolve_workspace_key(old_ws) == WS
    moved = store.get_session(session.session_id)
    assert moved.workspace_key == WS
    assert _updated_at(session.session_id) == before, "re-filing must not look like activity"
    with pytest.raises(ValueError):
        store.add_workspace_alias(old_ws, "elsewhere")


def test_search_sessions_filters(backend):
    _open(lane="default")
    _open(lane="review")
    assert {s.lane for s in store.search_sessions(agent_id=A)} == {"default", "review"}
    assert [s.lane for s in store.search_sessions(agent_id=A, lane="review")] == ["review"]


@pytest.mark.parametrize("backend", ["sqlite"], indirect=True)
def test_the_archive_explains_that_it_needs_mysql(backend):
    with pytest.raises(store.ArchiveUnavailableError, match="needs MySQL"):
        store.list_transcripts(WS)

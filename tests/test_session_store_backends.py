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
from datetime import datetime

import pytest

from agentloom_runtime.db import connect, migrate
from agentloom_runtime.session import store
from agentloom_runtime.session.identity import HostContext

MYSQL_URL = os.environ.get("AGENTLOOM_TEST_MYSQL_URL", "").strip()
BACKENDS = ["sqlite"] + (["mysql"] if MYSQL_URL else [])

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
    for name in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL", "AGENTLOOM_DB_DRIVER", "AGENTLOOM_DB_PATH",
                 "AGENTLOOM_DB_HOST", "AGENTLOOM_DB_NAME", "AGENTLOOM_DB_USER", "AGENTLOOM_DB_PASSWORD",
                 "AGENTLOOM_SESSION_LIVE_MINUTES", "AGENTLOOM_SESSION_STALE_LANE_HOURS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    if request.param == "sqlite":
        monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
        monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "local.db"))
        migrate.apply_migrations(group="session")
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
    return request.param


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

"""migrate-store: local SQLite history moves to another store intact.

The target is SQLite always, and MySQL when ``AGENTLOOM_TEST_MYSQL_URL`` names a
**disposable** database (its session tables are emptied).
"""

from __future__ import annotations

import os
import time

import pytest

from agentloom_runtime.db import connect, get_database_settings, migrate
from agentloom_runtime.db.adapter import settings_from_url
from agentloom_runtime.session import store
from agentloom_runtime.session.identity import HostContext
from agentloom_runtime.session.migrate_store import migrate_store

MYSQL_URL = os.environ.get("AGENTLOOM_TEST_MYSQL_URL", "").strip()
TARGETS = ["sqlite"] + (["mysql"] if MYSQL_URL else [])
A, OP, WS = "agent-x", "keven", "git.example.org/lab/repo"
HOST_A = HostContext("host-a", "cursor", "/work/a")
HOST_B = HostContext("host-b", "vscode", "/work/b")


def _use(monkeypatch, url: str) -> None:
    monkeypatch.setenv("DATABASE_URL", url)


def _empty_mysql() -> None:
    conn = connect(settings=settings_from_url(MYSQL_URL))
    try:
        migrate.apply_migrations(group="session", conn=conn)
        conn.execute("SET FOREIGN_KEY_CHECKS = 0")
        for table in ("session_hosts", "session_checkpoints", "session_transcript_chunks",
                      "session_transcripts", "agent_sessions", "workspace_aliases"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("SET FOREIGN_KEY_CHECKS = 1")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(params=TARGETS)
def stores(request, tmp_path, monkeypatch):
    for name in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL", "AGENTLOOM_DB_DRIVER", "AGENTLOOM_DB_PATH",
                 "AGENTLOOM_DB_HOST", "AGENTLOOM_DB_NAME", "AGENTLOOM_DB_USER", "AGENTLOOM_DB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    source = f"sqlite:///{(tmp_path / 'local.db').as_posix()}"
    if request.param == "sqlite":
        target = f"sqlite:///{(tmp_path / 'shared.db').as_posix()}"
    else:
        target = MYSQL_URL
        _empty_mysql()
    _use(monkeypatch, source)
    migrate.apply_migrations(group="session")
    return source, target


def _history():
    """A small but complete history in the current store."""
    main, _ = store.open_session(A, OP, WS, title="main", host=HOST_A)
    store.checkpoint(main.session_id, next_action="first", decisions=["use lanes"], host=HOST_A)
    time.sleep(0.02)
    child, _ = store.open_session(A, OP, WS, host=HOST_B, parent_session_id=main.session_id,
                                  fork_reason="host_switch", force=True)
    store.checkpoint(child.session_id, next_action="apply the migration to dev",
                     decisions=["start local"], host=HOST_B)
    review, _ = store.open_session(A, OP, WS, lane="review", host=HOST_A)
    store.add_workspace_alias("git.example.org/old/repo", WS, note="moved")
    return main, child, review


def test_history_moves_intact_and_resume_continues(stores, monkeypatch):
    source, target = stores
    main, child, review = _history()
    before = store.resume(A, OP, WS, peek=True)

    report = migrate_store(target)
    assert (report.sessions, report.checkpoints, report.aliases) == (3, 2, 1)
    assert report.hosts == 3 and report.imported_as_parked == []

    _use(monkeypatch, target)
    after = store.resume(A, OP, WS, peek=True)
    assert after.session.session_id == child.session_id
    assert after.checkpoint["checkpoint_id"] == before.checkpoint["checkpoint_id"]
    assert after.checkpoint["next_action"] == "apply the migration to dev"
    assert after.session.updated_at == before.session.updated_at, "timestamps are kept, not re-stamped"
    assert store.get_session(main.session_id).status == "parked"
    lineage = store.get_session_lineage(child.session_id)
    assert [a["session_id"] for a in lineage["ancestors"]] == [main.session_id]
    assert lineage["session"]["fork_checkpoint_id"] is not None
    decisions = [d["decision"] for d in store.list_decisions(child.session_id, include_lineage=True)]
    assert decisions == ["start local", "use lanes"]
    assert store.resolve_workspace_key("git.example.org/old/repo") == WS
    assert [lane["lane"] for lane in after.other_lanes] == ["review"]


def test_rerunning_copies_nothing(stores):
    _, target = stores
    _history()
    migrate_store(target)
    again = migrate_store(target)
    assert (again.sessions, again.checkpoints, again.hosts, again.aliases) == (0, 0, 0, 0)
    assert again.skipped_existing == 9


def test_an_open_lane_in_the_target_is_never_displaced(stores, monkeypatch):
    source, target = stores
    _use(monkeypatch, target)
    if target.startswith("sqlite"):
        migrate.apply_migrations(group="session")
    theirs, _ = store.open_session(A, OP, WS, title="already working here", host=HOST_B)
    _use(monkeypatch, source)
    mine, _ = store.open_session(A, OP, WS, title="mine", host=HOST_A)

    report = migrate_store(target)
    assert report.imported_as_parked == [mine.session_id]
    _use(monkeypatch, target)
    assert store.resume(A, OP, WS, peek=True).session.session_id == theirs.session_id
    assert store.get_session(mine.session_id).status == "parked"


def test_dry_run_writes_nothing(stores, monkeypatch):
    _, target = stores
    _history()
    report = migrate_store(target, dry_run=True)
    assert report.sessions == 3 and report.dry_run
    if target.startswith("sqlite"):
        # The target file was never given a schema.
        _use(monkeypatch, target)
        conn = connect()
        try:
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM sqlite_master WHERE name = 'agent_sessions'"
            ).fetchone()["n"] == 0
        finally:
            conn.close()


def test_the_same_store_is_refused(stores):
    source, _ = stores
    with pytest.raises(ValueError, match="already uses"):
        migrate_store(source)

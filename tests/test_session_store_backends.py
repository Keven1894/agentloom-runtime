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
import re
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

import pytest

from agentloom_runtime.db import connect, migrate
from agentloom_runtime.memory import index_events
from agentloom_runtime.session import elsewhere, identity, store
from agentloom_runtime.session.backend import store as chosen_store
from agentloom_runtime.session.identity import HostContext
from agentloom_runtime.session.service import SessionService
from agentloom_runtime.session.tokens import MemoryAuditSink, MemoryTokenStore
from agentloom_runtime.session.transcript import TranscriptBlock, TranscriptDocument, TranscriptTurn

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


@pytest.mark.skipif(not MYSQL_URL, reason="transcript archive needs disposable MySQL")
@pytest.mark.parametrize("backend", ["mysql"], indirect=True)
def test_explicit_archive_recovers_missing_jobs_and_fences_old_index_writes(backend, monkeypatch):
    migrate.apply_migrations("events")
    doc = TranscriptDocument(source_host="claude-code", source_ref="synthetic-archive",
                             turns=[TranscriptTurn(1, "human", [TranscriptBlock(
                                 type="text", text="We selected the prototype reflector and kept a copy as old prose.",
                             )])])

    def fail_enqueue(*_args):
        raise RuntimeError("simulated enqueue failure")

    with monkeypatch.context() as patch:
        patch.setattr(index_events, "enqueue", fail_enqueue)
        with pytest.raises(RuntimeError, match="enqueue failure"):
            store.archive_transcript(doc, WS, A)
    assert store.count_transcripts(workspace_key=WS) == 0

    receipt = store.archive_transcript(doc, WS, A)
    transcript_id = receipt["transcript_id"]
    assert receipt["archive_state"] == "stored" and receipt["search_state"] == "pending"
    with connect() as conn:
        conn.execute("DELETE FROM memory_index_events WHERE source_kind = 'transcript' AND source_id = ?", [transcript_id])
        conn.commit()
    assert store.get_transcript_search_state(transcript_id) == "untracked"
    assert store.archive_transcript(doc, WS, A) == {
        "transcript_id": transcript_id, "archive_state": "unchanged", "search_state": "pending",
    }

    # A newer upload arrives after the worker prepared old chunks.
    apply_index = index_events.apply_index

    def upload_then_apply(event, write, **kwargs):
        doc.turns[0].blocks[0].text = "The astronomy telescope was refocused on the far side of the field."
        assert store.archive_transcript(doc, WS, A)["search_state"] == "pending"
        return apply_index(event, write, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(index_events, "apply_index", upload_then_apply)
        result, = store.index_pending_transcripts(limit=1)
    assert result["state"] == "lease_lost"
    assert not store.search_archive("old prose", workspace_key=WS, agent_id=A)
    result, = store.index_pending_transcripts(limit=1)
    assert result["state"] == "indexed"
    assert store.get_transcript_search_state(transcript_id) == "lexical_ready"
    assert store.archive_transcript(doc, WS, A)["search_state"] == "lexical_ready"
    hits = store.search_archive("telescope", workspace_key=WS, agent_id=A)
    assert hits and {hit.transcript_id for hit in hits} == {transcript_id}

    tokens = MemoryTokenStore()
    service = SessionService(tokens, MemoryAuditSink())
    token, _ = tokens.issue("another-agent")
    args = {"doc": {"__transcript__": doc.to_dict()}, "workspace_key": WS, "agent_id": A}
    assert service.handle(token, "archive_transcript", args)[0] == 409
    assert service.handle(token, "get_transcript_search_state", {"transcript_id": transcript_id})[0] == 403
    assert service.handle(token, "index_pending_transcripts", {"limit": 1})[0] == 403
    with pytest.raises(store.TranscriptConflictError):
        store.store_transcript(doc, WS + "/elsewhere", agent_id=A)
    assert store.count_transcripts(workspace_key=WS) == 1

    # A legacy writer can update the source without recording an index event.
    with connect() as conn:
        conn.execute("UPDATE session_transcripts SET content_sha256 = ? WHERE transcript_id = ?",
                     ["0" * 64, transcript_id])
        conn.commit()
    assert store.get_transcript_search_state(transcript_id) == "stale"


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


def _event(previous, *, event_id=None, occurred_at="2026-12-13T15:00:00+00:00"):
    return {"event_id": event_id or str(uuid.uuid4()), "occurred_at": occurred_at,
            "check_previous": True, "expected_checkpoint_id": previous}


def test_concurrent_checkpoints_keep_one_current_result_and_the_other_in_history(backend):
    session, _ = _open()
    initial = store.checkpoint(session.session_id, next_action="before concurrent writers", decisions=["baseline"])
    barrier = Barrier(2)

    def write(action, occurred_at, host):
        barrier.wait(timeout=5)
        return store.checkpoint(session.session_id, next_action=action, decisions=[action], host=host,
                                **_event(initial, occurred_at=occurred_at))

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(write, "device A", "2026-12-13T15:00:00+00:00", HOST_A)
        b = pool.submit(write, "device B", "2026-12-12T15:00:00+00:00", HOST_B)
        ids = {a.result(timeout=10), b.result(timeout=10)}

    current = store.resume(A, OP, WS, peek=True).checkpoint
    history = store.list_checkpoints(session.session_id, include_history=True)
    assert {row["checkpoint_id"] for row in history} == ids | {initial}
    stale = next(row for row in history if row["checkpoint_id"] == (ids - {current["checkpoint_id"]}).pop())
    assert stale["payload"]["checkpoint_event"]["historical"] is True
    assert stale["payload"]["checkpoint_event"]["observed_checkpoint_id"] == current["checkpoint_id"]
    assert [row["decision"] for row in store.list_decisions(session.session_id)].count(stale["next_action"]) == 0


def test_stale_checkpoint_and_its_retry_do_not_change_progress_or_host_activity(backend):
    session, _ = _open()
    winner = store.checkpoint(session.session_id, next_action="current", **_event(None))
    before = store.get_session(session.session_id).to_dict()
    args = _event(None)
    stale = store.checkpoint(session.session_id, next_action="offline", host=HOST_B, **args)
    assert store.checkpoint(session.session_id, next_action="offline", host=HOST_B, **args) == stale
    with pytest.raises(ValueError, match="different body"):
        store.checkpoint(session.session_id, next_action="changed", host=HOST_B, **args)
    assert store.get_session(session.session_id).to_dict() == before
    assert all(row["host"] != HOST_B.host_hint for row in store.live_hosts(session.session_id))
    assert [row["checkpoint_id"] for row in store.list_checkpoints(session.session_id)] == [winner]
    assert len(store.list_checkpoints(session.session_id, include_history=True)) == 2
    assert store.close_session(session.session_id)
    store.checkpoint(session.session_id, next_action="late", host=HOST_B, **_event(winner))
    assert store.get_session(session.session_id).status == "closed"
    assert store.list_checkpoints(session.session_id)[0]["checkpoint_id"] == winner


def test_guarded_checkpoint_requires_an_explicit_predecessor(backend):
    session, _ = _open()
    args = _event(None)
    args.pop("expected_checkpoint_id")
    with pytest.raises(ValueError, match="observed predecessor"):
        store.checkpoint(session.session_id, **args)
    assert store.list_checkpoints(session.session_id) == []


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


def test_work_under_the_misread_name_of_a_folder_can_be_brought_back(backend, monkeypatch, tmp_path):
    """On Windows 0.12 read ``Prüfung``, as Git prints it, in the encoding of the country."""
    folder = tmp_path / "Prüfung"
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    monkeypatch.setattr(identity.locale, "getencoding", lambda: "cp1252")
    key = identity.detect_workspace_key(folder)
    assert elsewhere.render_empty_lane(chosen_store, A, OP, key, folder=folder) == ""
    store.open_session(A, OP, identity.folder_workspace_key(folder, misread=True), host=HOST_A)
    said = elsewhere.render_empty_lane(chosen_store, A, OP, key, folder=folder)
    old, new = re.search(r'--add "(.+)" --to "(.+)" --migrate', said).groups()
    assert (old, new) == ("local:prã¼fung", "local:prüfung")
    store.add_workspace_alias(old, new, migrate_existing=True)
    assert store.search_sessions(agent_id=A, workspace_key=key) and elsewhere.render_misread(store, A, key, folder) == ""


def test_search_sessions_filters(backend):
    _open(lane="default")
    _open(lane="review")
    assert {s.lane for s in store.search_sessions(agent_id=A)} == {"default", "review"}
    assert [s.lane for s in store.search_sessions(agent_id=A, lane="review")] == ["review"]


@pytest.mark.parametrize("backend", ["sqlite"], indirect=True)
def test_the_archive_explains_that_it_needs_mysql(backend):
    with pytest.raises(store.ArchiveUnavailableError, match="needs MySQL"):
        store.list_transcripts(WS)


# --- provenance: which device token wrote a checkpoint (issue #40) --------------------------------------


def _add_token(backend, token_id, agent_id, note, revoked=False):
    """A row in the token table the provenance lookup reads. The local SQLite store has no session
    service and so no such table; the test makes the minimal one the lookup's SQL needs."""
    conn = connect()
    try:
        if backend == "sqlite":
            conn.execute("CREATE TABLE IF NOT EXISTS session_service_tokens "
                         "(token_id TEXT PRIMARY KEY, agent_id TEXT, note TEXT, revoked_at TEXT)")
            conn.execute("DELETE FROM session_service_tokens WHERE token_id = ?", [token_id])
            conn.execute("INSERT INTO session_service_tokens (token_id, agent_id, note, revoked_at) VALUES (?, ?, ?, ?)",
                         [token_id, agent_id, note, "2026-12-01 00:00:00" if revoked else None])
        else:
            conn.execute("DELETE FROM session_service_tokens WHERE token_id = ?", [token_id])
            conn.execute("INSERT INTO session_service_tokens (token_id, agent_id, secret_sha256, scopes, note, revoked_at) "
                         "VALUES (?, ?, ?, 'agent', ?, ?)",
                         [token_id, agent_id, "0" * 64, note, datetime(2026, 12, 1) if revoked else None])
        conn.commit()
    finally:
        conn.close()


def _revoke_token(backend, token_id):
    conn = connect()
    try:
        conn.execute("UPDATE session_service_tokens SET revoked_at = ? WHERE token_id = ?",
                     ["2026-12-02 00:00:00" if backend == "sqlite" else datetime(2026, 12, 2), token_id])
        conn.commit()
    finally:
        conn.close()


def _provenance(**checkpoint_kw):
    pack = store.resume(A, OP, WS, host=HOST_A)
    return pack.checkpoint["provenance"], store.render_resume_pack(pack, current_host="host-a")


def test_a_checkpoint_names_the_device_of_the_token_that_wrote_it(backend):
    """Acceptance 1: B resumes and sees laptop-a, even after laptop-a's host name changes."""
    session, _ = _open()
    _add_token(backend, "tok-laptop-a", A, "device:laptop-a")
    store.checkpoint(session.session_id, next_action="carry on", host=HostContext("renamed-on-hotel-wifi", "cursor", "/w"),
                     source_token_id="tok-laptop-a")
    provenance, text = _provenance()
    assert provenance == {"source": "device:laptop-a", "revoked": False}
    assert "recorded on: laptop-a  (reported as renamed-on-hotel-wifi / cursor)" in text


def test_revoking_a_token_does_not_hide_its_checkpoints(backend):
    """Acceptance 2."""
    session, _ = _open()
    _add_token(backend, "tok-laptop-a", A, "device:laptop-a")
    store.checkpoint(session.session_id, next_action="carry on", host=HOST_A, source_token_id="tok-laptop-a")
    _revoke_token(backend, "tok-laptop-a")
    provenance, text = _provenance()
    assert provenance == {"source": "device:laptop-a", "revoked": True}
    assert "recorded on: laptop-a (token revoked)" in text and "carry on" in text


def test_retry_with_rotated_token_preserves_original_provenance(backend):
    session, _ = _open()
    _add_token(backend, "tok-original", A, "device:original")
    _add_token(backend, "tok-rotated", A, "device:rotated")
    args = _event(None)
    first = store.checkpoint(session.session_id, source_token_id="tok-original", **args)
    _revoke_token(backend, "tok-original")
    assert store.checkpoint(session.session_id, source_token_id="tok-rotated", **args) == first
    assert _provenance()[0] == {"source": "device:original", "revoked": True}
    legacy = store.checkpoint(session.session_id, next_action="legacy advances in compatibility mode")
    assert store.resume(A, OP, WS, peek=True).checkpoint["checkpoint_id"] == legacy


def test_the_newest_checkpoint_decides_which_device_is_shown(backend):
    session, _ = _open()
    _add_token(backend, "tok-a", A, "device:laptop-a")
    _add_token(backend, "tok-b", A, "device:laptop-b")
    store.checkpoint(session.session_id, next_action="from a", host=HOST_A, source_token_id="tok-a")
    time.sleep(0.02)
    store.checkpoint(session.session_id, next_action="from b", host=HOST_B, source_token_id="tok-b")
    assert _provenance()[0]["source"] == "device:laptop-b"


def test_another_agents_device_names_are_never_shown(backend):
    """Acceptance 3: a partner's resume never shows the owner's device names."""
    session, _ = _open()
    _add_token(backend, "tok-owner", "someone-else", "device:owners-private-laptop")
    store.checkpoint(session.session_id, next_action="x", host=HOST_A, source_token_id="tok-owner")
    provenance, text = _provenance()
    assert provenance == {"source": "unknown"}
    assert "owners-private-laptop" not in text and "recorded on: host-a / cursor" in text


@pytest.mark.parametrize("token_id", [None, "tok-purged"])
def test_an_unstamped_or_purged_origin_is_unknown_and_falls_back_to_the_hints(backend, token_id):
    session, _ = _open()
    store.checkpoint(session.session_id, next_action="x", host=HOST_A, source_token_id=token_id)
    provenance, text = _provenance()
    assert provenance == {"source": "unknown"} and "recorded on: host-a / cursor" in text


def test_a_token_without_a_note_is_unknown_rather_than_nameless(backend):
    session, _ = _open()
    _add_token(backend, "tok-nonote", A, "")
    store.checkpoint(session.session_id, next_action="x", host=HOST_A, source_token_id="tok-nonote")
    assert _provenance()[0] == {"source": "unknown"}


def test_lookups_stay_device_agnostic(backend):
    """Provenance is shown, never a filter: a second device resumes the same session, host switch included."""
    session, _ = _open()
    _add_token(backend, "tok-a", A, "device:laptop-a")
    store.checkpoint(session.session_id, next_action="x", host=HOST_A, source_token_id="tok-a")
    pack = store.resume(A, OP, WS, host=HOST_B)
    assert pack.session.session_id == session.session_id and pack.checkpoint["next_action"] == "x"


def test_a_writer_that_names_no_token_still_works_on_a_database_without_the_column(backend):
    """Direct-DB clients and older databases: the column is part of the INSERT only when a token is given."""
    if backend != "sqlite":
        pytest.skip("drops a column; run on the disposable SQLite store only")
    conn = connect()
    try:
        conn.execute("ALTER TABLE session_checkpoints DROP COLUMN source_token_id")
        conn.commit()
    except Exception:  # noqa: BLE001 - SQLite older than 3.35 cannot drop a column
        pytest.skip("this SQLite cannot drop a column")
    finally:
        conn.close()
    session, _ = _open()
    cp = store.checkpoint(session.session_id, next_action="still works", host=HOST_A)
    pack = store.resume(A, OP, WS, host=HOST_A)
    assert pack.checkpoint["checkpoint_id"] == cp and pack.checkpoint["provenance"] == {"source": "unknown"}
    with pytest.raises(Exception):
        store.checkpoint(session.session_id, next_action="x", host=HOST_A, source_token_id="tok")

"""Session memory: identity normalization, redaction, rendering, and the
host-neutrality invariants that keep this layer IDE-independent.

These tests require no database. Database-backed behavior is exercised
separately against a dedicated test database.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from agentloom_runtime.session import store
from agentloom_runtime.session.identity import (
    HostContext,
    normalize_workspace_key,
    resolve_lane,
)
from agentloom_runtime.session.store import ResumePack, SessionRecord, render_resume_pack
from agentloom_runtime.session.vcs import _summarize_status

SESSION_PKG = Path(__file__).resolve().parents[1] / "src" / "agentloom_runtime" / "session"
MIGRATION = (
    Path(__file__).resolve().parents[1] / "src" / "agentloom_runtime" / "migrations" / "mysql" / "004_session_memory.sql"
)

HINT_COLUMNS = ("host_hint", "ide_hint", "workspace_path_hint")


# --------------------------------------------------------------------------
# workspace identity
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:Acme/widget.git",
        "https://github.com/Acme/widget",
        "https://github.com/Acme/widget.git",
        "ssh://git@github.com:22/Acme/widget.git",
        "https://token@github.com/Acme/widget.git",
        "GIT@GITHUB.COM:acme/Widget.git",
    ],
)
def test_transports_collapse_to_one_workspace_key(url):
    assert normalize_workspace_key(url) == "github.com/acme/widget"


def test_self_hosted_remote_is_supported():
    assert (
        normalize_workspace_key("https://gitea.example.org/team/repo.git")
        == "gitea.example.org/team/repo"
    )


def test_distinct_repositories_do_not_collide():
    assert normalize_workspace_key("git@github.com:acme/a.git") != normalize_workspace_key(
        "git@github.com:acme/b.git"
    )


def test_empty_remote_is_rejected():
    with pytest.raises(ValueError):
        normalize_workspace_key("  ")


# --------------------------------------------------------------------------
# host neutrality — the property that makes this work in any IDE
# --------------------------------------------------------------------------


def _sources() -> dict[str, str]:
    """Every module in the session package, including host readers.

    Readers are the one place that touches host-specific storage, so they are
    exactly where a host-neutrality violation would show up first.
    """
    return {
        str(p.relative_to(SESSION_PKG)): p.read_text(encoding="utf-8")
        for p in SESSION_PKG.rglob("*.py")
    }


def test_hints_are_never_used_as_lookup_predicates():
    """Provenance hints may be written and displayed, never filtered on.

    If a hint ever reaches a WHERE clause, resuming from a second machine
    silently stops working, because that machine has different hints.
    """
    store_sql = _sources()["store.py"]
    for column in HINT_COLUMNS:
        assert not re.search(rf"\b{column}\s*=\s*\?", store_sql), (
            f"{column} is used as a query predicate; session lookup must key only on "
            "(agent_id, operator_id, workspace_key)"
        )


def test_session_layer_never_touches_a_hosts_private_chat_store():
    """Reading a host's plain transcript file is fine; opening its internal
    chat database is not. The latter is keyed by absolute path, changes shape
    between releases, and is held open by the running editor."""
    forbidden = ("state.vscdb", "workspaceStorage", "globalStorage", "composerData")
    for name, source in _sources().items():
        for token in forbidden:
            assert token not in source, f"{name} references a private chat store: {token}"


def _deployment_denylist() -> re.Pattern[str]:
    """Generic leak shapes, plus a deployment's own patterns from a private file.

    A public test cannot name the deployment it protects (that would publish the
    very strings it forbids). A maintainer points AGENTLOOM_DEPLOYMENT_DENYLIST at
    a file outside the repository: one regular expression per line, ``#`` comments.
    """
    patterns = [
        r"@[\w-]+\.edu\b",                        # institutional email addresses
        r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",          # private network addresses
    ]
    extra = os.environ.get("AGENTLOOM_DEPLOYMENT_DENYLIST", "").strip()
    if extra and Path(extra).is_file():
        for line in Path(extra).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                patterns.append(line)
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)


def test_session_layer_carries_no_deployment_identity():
    """The public runtime stays framework-only: no institution or instance names.

    Agent and operator names belong to a deployment, not to the framework. A
    hardcoded default is worse than a missing one: it does not fail, it quietly
    reads some other identity's session.
    """
    forbidden = _deployment_denylist()
    for name, source in _sources().items():
        match = forbidden.search(source)
        assert not match, f"{name} leaks deployment-specific identity: {match.group(0)!r}"


def test_lexical_search_never_selects_the_embedding_column():
    """The single change that took search from 16 s to under a second.

    ``search_archive`` selected the embedding column unconditionally, so a
    lexical-only query transferred and parsed every vector in the workspace:
    measured at 12.8 s of a 13 s search, against 115 ms of actual ranking.
    Nothing about the result changed, which is why it went unnoticed.
    """
    store._fulltext_index_present = None
    store._search_fallback_warned = False
    captured: list[str] = []

    class _Conn:
        def execute(self, sql, params=None):
            captured.append(sql)
            return self

        def fetchall(self):
            return []

        def close(self):
            pass

    with patch("agentloom_runtime.session.store.connect", return_value=_Conn()):
        store.search_archive("anything", workspace_key="github.com/acme/repo")
    assert captured, "expected a query to be issued"
    assert "embedding" not in captured[0], (
        "lexical-only search must not pay for vectors it will not rank with"
    )

    captured.clear()
    with patch("agentloom_runtime.session.store.connect", return_value=_Conn()):
        store.search_archive(
            "anything", workspace_key="github.com/acme/repo", query_vec=[0.1, 0.2]
        )
    assert "embedding_f32" in captured[0], "vector search must request the vectors"


def _reset_fulltext_probe() -> None:
    store._fulltext_index_present = None
    store._search_fallback_warned = False


class _SearchConn:
    def __init__(self, rows=None, fail_match: bool = False):
        self.sql: list[str] = []
        self.rows = rows if rows is not None else []
        self.fail_match = fail_match

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if self.fail_match and "MATCH" in sql:
            raise RuntimeError(1191, "Can't find FULLTEXT index matching the column list")
        return self

    def fetchall(self):
        return self.rows

    def close(self):
        pass


def _chunk_row() -> dict:
    return {
        "chunk_id": "c-1",
        "transcript_id": "t-1",
        "workspace_key": "github.com/acme/repo",
        "source_host": "cursor",
        "source_ref": "abc",
        "granularity": "window",
        "locale": "en",
        "seq_start": 1,
        "seq_end": 2,
        "captured_at": None,
        "content": "session memory lives in MySQL",
        "ft_score": 1.0,
    }


def test_fulltext_candidate_sql_is_bounded_natural_language(monkeypatch):
    monkeypatch.setenv("AGENTLOOM_SEARCH_FULLTEXT", "1")
    _reset_fulltext_probe()
    conn = _SearchConn(rows=[_chunk_row()])
    with patch("agentloom_runtime.session.store.connect", return_value=conn):
        hits = store.search_archive("session memory", workspace_key="github.com/acme/repo")
    assert hits, "a MATCH that returns a row is the result"
    assert len(conn.sql) == 1, "a non-empty MATCH must not fall back to a scan"
    sql = conn.sql[0]
    assert "MATCH (content) AGAINST (? IN NATURAL LANGUAGE MODE)" in sql
    assert "LIMIT ?" in sql
    assert "embedding" not in sql


def test_empty_fulltext_match_falls_back_to_the_scan(monkeypatch):
    """Emptiness is what falls back, not a short query string.

    ``ab`` is under the server's minimum token size. The ranker still asks the
    index. Only an empty MATCH, or a missing index, scans the workspace.
    """
    monkeypatch.setenv("AGENTLOOM_SEARCH_FULLTEXT", "1")
    _reset_fulltext_probe()
    conn = _SearchConn(rows=[])
    with patch("agentloom_runtime.session.store.connect", return_value=conn):
        store.search_archive("ab", workspace_key="github.com/acme/repo")
    assert "MATCH" in conn.sql[0]
    assert "NATURAL LANGUAGE MODE" in conn.sql[0]
    assert "MATCH" not in conn.sql[1]


def test_a_missing_fulltext_index_is_remembered(monkeypatch):
    """Errno 1191 means migration 020 is not applied yet.

    The next query in this process must not try MATCH again. Retrying a
    statement that cannot succeed is how a fallback becomes the hot path.
    """
    monkeypatch.setenv("AGENTLOOM_SEARCH_FULLTEXT", "1")
    _reset_fulltext_probe()
    conn = _SearchConn(fail_match=True)
    with patch("agentloom_runtime.session.store.connect", return_value=conn):
        store.search_archive("session memory", workspace_key="github.com/acme/repo")
        store.search_archive("redaction of secrets", workspace_key="github.com/acme/repo")
    match_statements = [sql for sql in conn.sql if "MATCH" in sql]
    assert len(match_statements) == 1
    assert store._fulltext_index_present is False


def test_fulltext_stays_off_until_the_recall_gate_passes(monkeypatch):
    """Cap 400 and cap 800 both missed the recall gate on 2026-09-22.

    The index is allowed to exist. Search must keep scanning until a candidate
    set is shown to keep the hits the baseline recorded.
    """
    monkeypatch.delenv("AGENTLOOM_SEARCH_FULLTEXT", raising=False)
    _reset_fulltext_probe()
    conn = _SearchConn(rows=[])
    with patch("agentloom_runtime.session.store.connect", return_value=conn):
        store.search_archive("session memory", workspace_key="github.com/acme/repo")
    assert conn.sql
    assert "MATCH" not in conn.sql[0]


def test_reindex_tests_for_a_vector_rather_than_selecting_it():
    """Re-indexing only needs to know whether a vector exists.

    Selecting the column to check it for NULL would move the whole archive's
    embeddings on a run that changes nothing.
    """
    source = (SESSION_PKG / "store.py").read_text(encoding="utf-8")
    reindex_query = re.search(
        r"SELECT chunk_id, locale, granularity.*?FROM session_transcript_chunks",
        source,
        re.DOTALL,
    )
    assert reindex_query, "could not locate the re-index lookup"
    selected = reindex_query.group(0)
    assert "IS NOT NULL) AS has_vector" in selected, "must test for a vector"
    assert not re.search(r"\bembedding(_f32)?\s*,", selected), (
        "re-index must not select an embedding column, only test for one"
    )


def test_write_paths_do_not_name_the_column_009_dropped():
    """Only reads may mention the legacy JSON embedding column, and only guarded.

    Migration 009 drops ``embedding``. A write that still names it fails against
    a migrated database, and it would fail at index time — long after the change
    that introduced it looked fine.
    """
    source = (SESSION_PKG / "store.py").read_text(encoding="utf-8")
    for statement in re.findall(r"(?:INSERT INTO|UPDATE)\s+session_transcript_chunks.*?\"\"\"",
                                source, re.DOTALL):
        assert not re.search(r"\bembedding\b\s*(?:,|=)", statement), (
            "a write statement still names the dropped `embedding` column:\n"
            + statement[:300]
        )

    # The one read that may touch it must first check that it exists.
    legacy_reader = source[source.index("def _fill_legacy_embeddings"):]
    legacy_reader = legacy_reader[: legacy_reader.index("\ndef ", 1)]
    assert "_has_legacy_embedding_column()" in legacy_reader


def test_schema_keeps_hint_columns_out_of_lookup_indexes():
    ddl = MIGRATION.read_text(encoding="utf-8")
    index_lines = [
        line
        for line in ddl.splitlines()
        if re.search(r"\b(KEY|INDEX)\b", line) and "FOREIGN KEY" not in line
    ]
    assert index_lines, "expected index declarations in the migration"
    for line in index_lines:
        for column in HINT_COLUMNS:
            assert column not in line, f"hint column {column} indexed for lookup: {line.strip()}"


def test_schema_enforces_single_open_session_per_identity():
    ddl = MIGRATION.read_text(encoding="utf-8")
    assert "uq_agent_sessions_open" in ddl
    assert "open_key" in ddl


# --------------------------------------------------------------------------
# redaction
# --------------------------------------------------------------------------


def test_sensitive_paths_are_withheld_from_checkpoints():
    porcelain = "\n".join(
        [
            " M src/app.py",
            " M .env",
            "?? secrets/token.json",
            " M deploy/server.pem",
            "?? .ssh/id_rsa",
            " M docs/plan/todo/thing.md",
        ]
    )
    summary = _summarize_status(porcelain)
    assert "src/app.py" in summary
    assert "docs/plan/todo/thing.md" in summary
    assert ".env" not in summary
    assert "token.json" not in summary
    assert "server.pem" not in summary
    assert "id_rsa" not in summary
    assert "4 sensitive path(s) withheld" in summary


def test_renamed_destination_is_checked_for_sensitivity():
    assert ".env" not in _summarize_status(' R  config.sample -> .env')


def test_long_status_is_truncated():
    porcelain = "\n".join(f" M file_{i}.py" for i in range(120))
    summary = _summarize_status(porcelain)
    assert "more changed path(s)" in summary
    assert len(summary.splitlines()) < 60


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def _pack() -> ResumePack:
    return ResumePack(
        session=SessionRecord(
            session_id="s-1",
            agent_id="demo-builder",
            operator_id="alice",
            workspace_key="github.com/acme/widget",
            status="open",
            title="Session memory",
            updated_at="2026-08-14T00:00:00",
        ),
        checkpoint={
            "created_at": "2026-08-14T00:05:00",
            "host_hint": "laptop-a",
            "ide_hint": "cursor",
            "vcs_head": "abcdef1234567890",
            "vcs_branch": "main",
            "vcs_status_summary": " M src/app.py",
            "open_plan_path": "docs/plan/todo/thing.md",
            "next_action": "Apply the migration to the dev database.",
            "decisions": ["Store sessions in their own database"],
            "transcript_citations": ["uuid-1"],
            "payload": None,
        },
    )


def test_resume_pack_renders_next_action_as_plain_text():
    text = render_resume_pack(_pack())
    assert "NEXT ACTION:" in text
    assert "Apply the migration to the dev database." in text
    assert "github.com/acme/widget" in text
    assert "docs/plan/todo/thing.md" in text


def test_missing_session_renders_a_usable_message():
    assert "Starting fresh" in render_resume_pack(None)


def test_resume_on_another_machine_stops_and_asks():
    text = render_resume_pack(_pack(), current_host="laptop-b")
    assert "HOST SWITCH" in text
    assert "laptop-a" in text and "laptop-b" in text
    assert "--reason host_switch" in text
    assert "Do not choose for them." in text
    # The banner must precede the pack, or an agent skimming the head misses it.
    assert text.index("HOST SWITCH") < text.index("NEXT ACTION:")


def test_resume_on_the_same_machine_is_unchanged():
    assert "HOST SWITCH" not in render_resume_pack(_pack(), current_host="laptop-a")


def test_resume_without_a_current_host_does_not_guess():
    assert "HOST SWITCH" not in render_resume_pack(_pack())


def test_host_switch_detection_needs_a_checkpoint():
    pack = _pack()
    pack.checkpoint = None
    assert store.detect_host_switch(pack, "laptop-b") is None
    assert store.detect_host_switch(None, "laptop-b") is None


def test_host_switch_reports_the_fork_target():
    switch = store.detect_host_switch(_pack(), "laptop-b")
    assert switch["session_id"] == "s-1"
    assert switch["checkpoint_host"] == "laptop-a"
    assert switch["current_host"] == "laptop-b"


def test_host_context_is_only_provenance():
    host = HostContext(host_hint="h", ide_hint="i", workspace_path_hint="p")
    assert (host.host_hint, host.ide_hint, host.workspace_path_hint) == ("h", "i", "p")


def test_session_record_supports_dag_lineage_fields():
    rec = SessionRecord(
        session_id="s-child",
        agent_id="test-agent",
        operator_id="test-op",
        workspace_key="github.com/acme/widget",
        status="open",
        parent_session_id="s-parent",
        fork_checkpoint_id="cp-123",
        fork_reason="host_switch",
        title="Child session",
    )
    d = rec.to_dict()
    assert d["parent_session_id"] == "s-parent"
    assert d["fork_checkpoint_id"] == "cp-123"
    assert d["fork_reason"] == "host_switch"
    from_d = SessionRecord.from_row(d)
    assert from_d.parent_session_id == "s-parent"
    assert from_d.fork_checkpoint_id == "cp-123"
    assert from_d.fork_reason == "host_switch"


# --------------------------------------------------------------------------
# lanes — concurrent work streams in one repository
# --------------------------------------------------------------------------


def test_lane_defaults_to_the_shared_lane(monkeypatch):
    """Every session that predates lanes lives in 'default'.

    A host that never passes a lane has to keep resuming exactly what it
    resumed before, or this becomes a breaking change for every deployment.
    """
    monkeypatch.delenv("AGENTLOOM_SESSION_LANE", raising=False)
    assert resolve_lane() == "default"
    assert resolve_lane("  ") == "default"


def test_lane_can_be_pinned_per_checkout(monkeypatch):
    monkeypatch.setenv("AGENTLOOM_SESSION_LANE", "medialoom")
    assert resolve_lane() == "medialoom"
    assert resolve_lane("explicit") == "explicit", "an explicit lane outranks the environment"


def test_open_session_lookup_keys_only_on_identity_and_lane():
    """The positive form of the host-neutrality invariant.

    The name-based prohibition elsewhere catches a hint reaching a predicate.
    This catches the other direction: that the lookup keys on the whole
    identity and nothing else, so a second machine resolves the same session.
    """
    import inspect

    source = inspect.getsource(store._find_open)
    where = source[source.index("WHERE") : source.index("LIMIT")]
    predicates = set(re.findall(r"(\w+)\s*=\s*[?']", where))
    assert predicates == {"agent_id", "operator_id", "workspace_key", "lane", "status"}


def test_session_record_defaults_to_the_shared_lane():
    rec = SessionRecord(
        session_id="s-1",
        agent_id="a",
        operator_id="o",
        workspace_key="github.com/acme/widget",
        status="open",
    )
    assert rec.lane == "default"
    assert SessionRecord.from_row(rec.to_dict()).lane == "default"


def test_session_record_reads_a_row_written_before_lanes_existed():
    """016 backfills every row, but hand-built rows and older callers do not."""
    row = {
        "session_id": "s-1",
        "agent_id": "a",
        "operator_id": "o",
        "workspace_key": "github.com/acme/widget",
        "status": "open",
        "title": None,
        "workspace_path_hint": None,
        "host_hint": None,
        "ide_hint": None,
        "created_at": None,
        "updated_at": None,
        "last_checkpoint_at": None,
    }
    assert SessionRecord.from_row(row).lane == "default"


def test_resume_pack_shows_the_lane():
    assert "lane:      default" in render_resume_pack(_pack())


# --------------------------------------------------------------------------
# concurrent hosts — the case a hostname comparison alone cannot see
# --------------------------------------------------------------------------


def _busy_pack() -> ResumePack:
    pack = _pack()
    pack.live_hosts = [
        {
            "host": "laptop-a",
            "ide": "cursor",
            "first_seen_at": "2026-08-14T00:00:00",
            "last_seen_at": "2026-08-14T00:31:00",
        }
    ]
    return pack


def test_a_live_second_machine_is_contention_not_a_handoff():
    """The distinction the whole guard rests on.

    Same two hostnames either way. Only recent activity separates "they left,
    take over" from "they are typing, do not park them".
    """
    assert store.detect_host_switch(_pack(), "laptop-b")["kind"] == "handoff"
    assert store.detect_host_switch(_busy_pack(), "laptop-b")["kind"] == "contention"


def test_contention_banner_refuses_the_fork_and_offers_a_lane():
    text = render_resume_pack(_busy_pack(), current_host="laptop-b")
    assert "ANOTHER MACHINE IS WORKING HERE" in text
    assert "HOST SWITCH" not in text, "the handoff advice would park a live session"
    assert "--lane" in text
    assert "Do not do it." in text
    assert "--force" in text, "taking over must stay possible, just never silent"
    assert text.index("ANOTHER MACHINE") < text.index("NEXT ACTION:")


def test_our_own_heartbeat_is_not_company():
    """A host that only ever sees itself in session_hosts must not be warned."""
    pack = _pack()
    pack.live_hosts = [{"host": "laptop-a", "ide": "cursor", "last_seen_at": "x"}]
    assert store.detect_host_switch(pack, "laptop-a") is None


def test_contention_is_reported_even_without_a_checkpoint():
    """Liveness does not depend on anyone having checkpointed yet.

    A machine that opened a session an hour ago and has not checkpointed is
    still working there; requiring a checkpoint would hide exactly that case.
    """
    pack = _busy_pack()
    pack.checkpoint = None
    switch = store.detect_host_switch(pack, "laptop-b")
    assert switch["kind"] == "contention"
    assert switch["live_hosts"][0]["host"] == "laptop-a"


def test_live_window_is_generous_and_overridable(monkeypatch):
    """Erring toward "still live" costs a spare lane; erring the other way
    parks somebody's session. The default reflects that asymmetry."""
    monkeypatch.delenv("AGENTLOOM_SESSION_LIVE_MINUTES", raising=False)
    assert store._live_window_minutes() >= 60
    monkeypatch.setenv("AGENTLOOM_SESSION_LIVE_MINUTES", "15")
    assert store._live_window_minutes() == 15
    monkeypatch.setenv("AGENTLOOM_SESSION_LIVE_MINUTES", "not-a-number")
    assert store._live_window_minutes() == store.DEFAULT_LIVE_WINDOW_MINUTES


def test_the_fork_guard_does_not_depend_on_the_other_host_being_upgraded():
    """The guard's floor is data every release writes.

    `session_hosts` only fills up once a host runs lane-aware code, so during a
    rollout the heartbeat is empty for exactly the machine most at risk of
    being parked. The guard has to fall back to the session row, which every
    version of the client updates.
    """
    import inspect

    source = inspect.getsource(store.open_session)
    guard = source[source.index("if not force:") : source.index("raise SessionInUseError")]
    assert "_live_hosts" in guard
    assert "_implied_activity" in guard, "no fallback: an un-upgraded host is invisible"

    implied = inspect.getsource(store._implied_activity)
    assert "host_hint" in implied and "last_checkpoint_at" in implied
    assert "agent_sessions" in implied


def test_session_in_use_error_names_the_machine_to_ask_about():
    exc = store.SessionInUseError(
        "s-1", [{"host": "host-a", "last_seen_at": "2026-09-02T19:29:09"}]
    )
    assert "host-a" in str(exc)
    assert "s-1" in str(exc)
    assert exc.hosts[0]["host"] == "host-a"


def test_agent_id_resolves_from_the_repository_env_file(tmp_path, monkeypatch, capsys):
    """A checkout's `.env` supplies the agent id, so no command needs `--agent`.

    Identity is read from the environment before any command opens a
    connection, so the entry point has to load `.env` itself. Leaving it to the
    database adapter is invisible on the commands that never connect: `whoami`
    and `tree` fail with "no agent id" on a machine whose `.env` is correct,
    while `doctor` reports the id as fine because it loads config on its own.
    """
    from agentloom_runtime import config
    from agentloom_runtime.session import cli

    (tmp_path / ".env").write_text("AGENTLOOM_AGENT_ID=env-file-agent\n", encoding="utf-8")
    monkeypatch.delenv("AGENTLOOM_AGENT_ID", raising=False)
    monkeypatch.delenv("AGENTLOOM_ENV_FILE", raising=False)
    monkeypatch.setattr(config, "_loaded", set())

    assert cli.main(["whoami", "--path", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent_id"] == "env-file-agent"


def test_an_explicit_agent_outranks_the_env_file(tmp_path, monkeypatch, capsys):
    """`.env` fills a gap; it never overrides what the caller asked for."""
    from agentloom_runtime import config
    from agentloom_runtime.session import cli

    (tmp_path / ".env").write_text("AGENTLOOM_AGENT_ID=env-file-agent\n", encoding="utf-8")
    monkeypatch.delenv("AGENTLOOM_AGENT_ID", raising=False)
    monkeypatch.delenv("AGENTLOOM_ENV_FILE", raising=False)
    monkeypatch.setattr(config, "_loaded", set())

    assert cli.main(["whoami", "--agent", "explicit", "--path", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent_id"] == "explicit"


def test_cli_render_tree_node():
    from agentloom_runtime.session.cli import _render_tree_node

    root = {
        "session_id": "11111111-0000-0000-0000-000000000000",
        "agent_id": "example-builder",
        "operator_id": "alice",
        "status": "parked",
        "title": "Root task",
        "children": [
            {
                "session_id": "22222222-0000-0000-0000-000000000000",
                "agent_id": "example-builder",
                "operator_id": "alice",
                "status": "open",
                "title": "Child continuation",
                "fork_reason": "host_switch",
                "children": [],
            }
        ],
    }
    lines = _render_tree_node(root)
    assert len(lines) == 2
    assert "11111111" in lines[0]
    assert "Root task" in lines[0]
    assert "22222222" in lines[1]
    assert "forked: host_switch" in lines[1]


# --------------------------------------------------------------------------
# lane lifecycle — nothing expires a session, so resume has to say so
# --------------------------------------------------------------------------


def test_other_open_lanes_are_reported_after_the_next_action():
    """Housekeeping must never come between the reader and the next action."""
    pack = _pack()
    pack.other_lanes = [
        {
            "session_id": "6d670a1f-0000-0000-0000-000000000000",
            "lane": "master",
            "title": "Lane concurrency work",
            "idle_hours": 400,
            "stale": True,
        }
    ]
    text = render_resume_pack(pack)
    assert "master" in text
    assert "6d670a1f" in text
    assert "park" in text
    assert text.index("NEXT ACTION:") < text.index("your other open lanes")


def test_only_a_stale_lane_is_flagged():
    fresh = store.render_other_lanes(
        [{"session_id": "s-1", "lane": "aip", "title": "t", "idle_hours": 2, "stale": False}]
    )
    stale = store.render_other_lanes(
        [{"session_id": "s-1", "lane": "aip", "title": "t", "idle_hours": 400, "stale": True}]
    )
    assert not any("park it" in line for line in fresh)
    assert any("park it" in line for line in stale)


def test_a_single_lane_prints_nothing():
    """The common case is one lane. Saying so every time trains people to skip."""
    assert store.render_other_lanes([]) == []
    assert "other open lanes" not in render_resume_pack(_pack())


def test_stale_lane_threshold_is_days_not_minutes(monkeypatch):
    """Liveness and staleness answer different questions at different scales."""
    monkeypatch.delenv("AGENTLOOM_SESSION_STALE_LANE_HOURS", raising=False)
    assert store._stale_lane_hours() >= 24
    assert store._stale_lane_hours() > store._live_window_minutes() / 60
    monkeypatch.setenv("AGENTLOOM_SESSION_STALE_LANE_HOURS", "5")
    assert store._stale_lane_hours() == 5
    monkeypatch.setenv("AGENTLOOM_SESSION_STALE_LANE_HOURS", "soon")
    assert store._stale_lane_hours() == store.DEFAULT_STALE_LANE_HOURS


def test_idle_time_is_shown_at_a_readable_scale():
    assert store._format_idle(3) == "3h"
    assert store._format_idle(400) == "16d"


def test_other_lanes_query_is_scoped_to_this_identity_and_excludes_this_lane():
    import inspect

    source = inspect.getsource(store._other_open_lanes)
    where = source[source.index("WHERE") : source.index("ORDER BY")]
    assert "agent_id = ?" in where and "operator_id = ?" in where
    assert "workspace_key = ?" in where
    assert "lane <> ?" in where, "the lane being resumed must not list itself"
    assert "status = 'open'" in where, "parked lanes are already accounted for"


# --------------------------------------------------------------------------
# peek — reading a lane is not the same as working in it
# --------------------------------------------------------------------------


class _RecordingConn:
    """A connection that answers every SELECT with nothing and remembers writes."""

    def __init__(self):
        self.sql: list[str] = []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def commit(self):
        pass

    def close(self):
        pass


def _resume_sql(peek: bool) -> list[str]:
    conn = _RecordingConn()
    with patch("agentloom_runtime.session.store.connect", return_value=conn):
        store.resume(
            "example-builder",
            "alice",
            "github.com/acme/widget",
            host=HostContext(
                host_hint="laptop-b", ide_hint="cursor", workspace_path_hint=None
            ),
            peek=peek,
        )
    return conn.sql


def test_peek_never_writes_session_hosts():
    """Looking at a lane from a second machine must not manufacture contention.

    Without this, checking where work stands is indistinguishable from working
    there, and the machine that actually holds the lane gets warned about a
    colleague who only read.
    """
    assert not any("session_hosts" in sql and "INSERT" in sql for sql in _resume_sql(True))


def test_a_normal_resume_still_records_this_host():
    """The guard would be equally satisfied by never recording at all."""
    conn = _RecordingConn()
    row = {
        "session_id": "s-1",
        "agent_id": "example-builder",
        "operator_id": "alice",
        "workspace_key": "github.com/acme/widget",
        "lane": "default",
        "status": "open",
        "parent_session_id": None,
        "fork_checkpoint_id": None,
        "fork_reason": None,
        "title": "Some work",
        "workspace_path_hint": None,
        "host_hint": None,
        "ide_hint": None,
        "created_at": None,
        "updated_at": None,
        "last_checkpoint_at": None,
    }
    # Only the session lookup finds anything; a checkpoint row has other columns.
    conn.fetchone = lambda: row if "agent_sessions" in conn.sql[-1] else None  # type: ignore[method-assign]
    with patch("agentloom_runtime.session.store.connect", return_value=conn):
        store.resume(
            "example-builder",
            "alice",
            "github.com/acme/widget",
            host=HostContext(
                host_hint="laptop-b", ide_hint="cursor", workspace_path_hint=None
            ),
        )
    assert any("session_hosts" in sql and "INSERT" in sql for sql in conn.sql)


# --------------------------------------------------------------------------
# retitling — the only human-readable field in the DAG
# --------------------------------------------------------------------------


def test_retitle_does_not_float_the_session_to_the_top():
    """`updated_at` carries ON UPDATE CURRENT_TIMESTAMP.

    Letting it move would stamp a lane as active for the one operation most
    often used to correct a lane nobody has touched in weeks.
    """
    import inspect

    source = inspect.getsource(store.set_session_title)
    update = source[source.index("UPDATE agent_sessions") :]
    assert "updated_at = updated_at" in update


def test_session_turns_is_gone_and_nothing_still_reaches_for_it():
    """Retired 2026-09-20 after eighteen days and zero rows.

    Migration 018 drops the table, so a surviving reference is not a dead
    branch — it is a query against a table that no longer exists, in the one
    command an agent runs before doing anything else.
    """
    source = (SESSION_PKG / "store.py").read_text(encoding="utf-8")
    assert "session_turns" not in source
    assert not hasattr(store, "add_turn")

    cli = (SESSION_PKG / "cli.py").read_text(encoding="utf-8")
    assert "add_turn" not in cli and "turn_limit" not in cli


def test_an_empty_title_is_refused():
    """Clearing the title would leave `tree` with nothing to render at all."""
    with pytest.raises(ValueError):
        store.set_session_title("s-1", "   ")


# --------------------------------------------------------------------------
# workspace aliases — deriving identity from a remote that can move
# --------------------------------------------------------------------------


def test_an_alias_cannot_point_at_itself():
    with pytest.raises(ValueError):
        store.add_workspace_alias("github.com/acme/widget", "github.com/acme/widget")


def test_an_alias_needs_both_halves():
    with pytest.raises(ValueError):
        store.add_workspace_alias("", "github.com/acme/widget")
    with pytest.raises(ValueError):
        store.add_workspace_alias("github.com/acme/widget", "   ")


def test_resolution_is_one_hop_and_chains_are_refused_at_write_time():
    """A cycle should be impossible to create, not something the reader detects.

    Resolution runs on the identity path of every command, so it has to stay a
    single indexed lookup. That only holds if a canonical key is never itself
    an alias, which is a writer's job to enforce.
    """
    import inspect

    resolve = inspect.getsource(store.resolve_workspace_key)
    assert resolve.count("SELECT") == 1, "more than one lookup means more than one hop"

    add = inspect.getsource(store.add_workspace_alias)
    assert "chained" in add
    assert "is itself an alias" in add


def test_resolution_fails_open_when_the_database_is_unreachable():
    """`whoami` must keep working offline, and used to.

    Anything that actually touches session state opens its own connection a
    moment later and reports a better error than this function could.
    """
    with patch(
        "agentloom_runtime.session.store.connect", side_effect=RuntimeError("no db")
    ):
        assert store.resolve_workspace_key("github.com/acme/widget") == (
            "github.com/acme/widget"
        )


def test_a_remap_moves_the_archive_too():
    """Sessions without their conversations is a half-migrated workspace.

    Moving the sessions alone leaves the transcripts searchable only under a
    key nobody derives any more.
    """
    assert "session_transcripts" in store._WORKSPACE_KEYED_TABLES
    assert "session_transcript_chunks" in store._WORKSPACE_KEYED_TABLES
    assert "agent_sessions" in store._WORKSPACE_KEYED_TABLES


def test_a_remap_does_not_date_every_moved_row_to_today():
    """`updated_at` carries ON UPDATE CURRENT_TIMESTAMP on two of these tables.

    Worse here than for a rename: `resume` falls back to the most recently
    updated *parked* session in a lane, so an old session recovered by an alias
    would outrank the one somebody actually paused yesterday.
    """
    import inspect

    assert store._WORKSPACE_KEYED_TABLES["agent_sessions"] == "updated_at"
    source = inspect.getsource(store.add_workspace_alias)
    assert "{pinned} = {pinned}" in source


def test_a_remap_checks_the_open_session_collision_before_the_update():
    """`open_key` enforces one open session per identity and lane.

    Re-filing an open session into a lane that already has one hits a unique
    index, and the raw error is a duplicate-entry message about a generated
    column. The check exists to name the fix instead.
    """
    import inspect

    source = inspect.getsource(store.add_workspace_alias)
    assert source.index("Park one of them first") < source.index("UPDATE {table}")


def test_both_surfaces_resolve_the_alias():
    """The CLI and the MCP server must not disagree about which session this is."""
    cli_source = (SESSION_PKG / "cli.py").read_text(encoding="utf-8")
    mcp_source = (SESSION_PKG / "mcp.py").read_text(encoding="utf-8")
    assert "resolve_workspace_key" in cli_source
    assert "resolve_workspace_key" in mcp_source


# --------------------------------------------------------------------------
# automatic checkpoints — refreshing state without speaking for a human
# --------------------------------------------------------------------------


def _auto_pack() -> ResumePack:
    pack = _pack()
    pack.checkpoint = dict(pack.checkpoint or {})
    pack.checkpoint["payload"] = dict(store.AUTO_CHECKPOINT_PAYLOAD)
    return pack


def test_an_automatic_checkpoint_says_so_where_the_next_action_is_read():
    """The safety property the whole feature rests on.

    An automatic checkpoint inherits the next action rather than authoring it.
    A reader who cannot tell the difference will treat a carried-forward
    instruction as one a person left them *after* the work that followed it.
    """
    text = render_resume_pack(_auto_pack())
    assert "automation" in text
    assert "carried forward" in text.lower()
    assert text.index("automation") < text.index("NEXT ACTION")


def test_a_human_checkpoint_carries_no_such_label():
    """The marker only means something if it is rare."""
    text = render_resume_pack(_pack())
    assert "automation" not in text
    assert "carried forward" not in text.lower()


def test_auto_detection_tolerates_a_checkpoint_with_no_payload():
    assert store.is_auto_checkpoint(None) is False
    assert store.is_auto_checkpoint({}) is False
    assert store.is_auto_checkpoint({"payload": None}) is False
    assert store.is_auto_checkpoint({"payload": {"other": 1}}) is False


def test_auto_refuses_to_coexist_with_an_authored_next_action():
    """--auto and --next are contradictory, not mergeable.

    Silently preferring one of them is how automation ends up overwriting the
    field it was built never to touch.
    """
    import inspect

    from agentloom_runtime.session import cli

    guard = inspect.getsource(cli.cmd_checkpoint)
    guard = guard[: guard.index("if args.session:")]
    assert "args.auto and (args.next or args.decision)" in guard


def test_auto_carries_the_plan_forward_but_never_the_decisions():
    """Decisions are append-only events; next action and plan are state.

    Copying a decision into every automatic checkpoint would repeat it once
    per run in `agentloom-session decisions`, turning the corpus B2 made
    readable back into noise.
    """
    import inspect

    from agentloom_runtime.session import cli

    source = inspect.getsource(cli.cmd_checkpoint)
    block = source[source.index("if args.auto:") : source.index("# Summary checkpoints")]
    code = "\n".join(
        line for line in block.splitlines() if not line.lstrip().startswith("#")
    )
    assert "next_action" in code and "open_plan_path" in code
    assert "decision" not in code, "an inherited decision would be recorded twice"


def test_a_superseded_checkpoint_marks_its_decisions():
    class _Conn:
        def execute(self, sql, params=None):
            return self

        def fetchall(self):
            return [
                {
                    "checkpoint_id": "cp-new",
                    "session_id": "s",
                    "created_at": None,
                    "host_hint": "h",
                    "decisions_json": json.dumps(["Use the channel search"]),
                    "payload_json": json.dumps({"supersedes": ["cp-old"]}),
                },
                {
                    "checkpoint_id": "cp-old",
                    "session_id": "s",
                    "created_at": None,
                    "host_hint": "h",
                    "decisions_json": json.dumps(["Use the FULLTEXT candidate path"]),
                    "payload_json": None,
                },
            ]

        def close(self):
            pass

    with patch("agentloom_runtime.session.store.connect", return_value=_Conn()):
        rows = store.list_decisions("s")
    by_text = {row["decision"]: row for row in rows}
    assert by_text["Use the FULLTEXT candidate path"]["superseded_by"] == "cp-new"
    assert by_text["Use the channel search"]["superseded_by"] is None


def test_checkpoint_payload_records_supersedes_and_keeps_auto():
    import argparse

    from agentloom_runtime.session import cli

    args = argparse.Namespace(auto=False, supersedes=["cp-1", " "])
    assert cli._checkpoint_payload(args) == {"supersedes": ["cp-1"]}
    args = argparse.Namespace(auto=True, supersedes=None)
    assert cli._checkpoint_payload(args) == dict(store.AUTO_CHECKPOINT_PAYLOAD)


def test_staleness_is_checked_before_the_expensive_work():
    """Most --if-stale runs do nothing, so that must be the cheap path."""
    import inspect

    from agentloom_runtime.session import cli

    source = inspect.getsource(cli.cmd_checkpoint)
    assert source.index("args.if_stale") < source.index("_selected_sources")


def test_checkpoint_age_is_measured_on_the_server():
    """Same reasoning as the liveness window.

    Subtracting a server-written timestamp from the calling machine's clock
    makes staleness depend on how well two hosts agree about the time.
    """
    import inspect

    from agentloom_runtime.db import dialect

    source = inspect.getsource(store.hours_since_last_checkpoint)
    assert "datetime" not in source, "no client-side clock in the comparison"
    # The arithmetic is done by the database, against its own clock.
    assert dialect.minutes_since(dialect.MYSQL, "x") == "TIMESTAMPDIFF(MINUTE, x, NOW(3))"
    assert "'now', 'localtime'" in dialect.minutes_since(dialect.SQLITE, "x")

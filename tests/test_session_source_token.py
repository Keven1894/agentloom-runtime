"""Provenance (issue #40) without a database: the transcript writer's SQL, the person-facing text, the migrations.

The transcript archive needs MySQL; no disposable MySQL is assumed here, so the writer is exercised through a
connection that records the statements it is given.
"""

from __future__ import annotations

import pytest

from agentloom_runtime.db import migrate
from agentloom_runtime.session import store
from agentloom_runtime.session.transcript import TranscriptDocument


class _Cursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _RecordingConn:
    """Stands in for the archive's MySQL connection; remembers every statement and its parameters."""

    def __init__(self, existing=None):
        self.existing = existing
        self.statements: list[tuple[str, list]] = []

    def execute(self, statement, params=()):
        self.statements.append((" ".join(statement.split()), list(params)))
        if "information_schema.tables" in statement:
            return _Cursor({"n": 0})
        return _Cursor(self.existing if statement.lstrip().upper().startswith("SELECT") else None)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _store(monkeypatch, conn, **kw):
    monkeypatch.setattr(store, "_archive_connect", lambda: conn)
    doc = TranscriptDocument(source_host="editor", source_ref="ref-1")
    return store.store_transcript(doc, "w", session_id="s", agent_id="alice", operator_id="op", **kw)


def _write(conn, verb):
    return next((s, p) for s, p in conn.statements if s.startswith(verb))


def test_a_new_transcript_is_inserted_with_the_token_and_without_it_when_none_is_given(monkeypatch):
    stamped, plain = _RecordingConn(), _RecordingConn()
    _store(monkeypatch, stamped, source_token_id="tok-a")
    _store(monkeypatch, plain)
    sql, params = _write(stamped, "INSERT INTO session_transcripts")
    assert "captured_at, source_token_id)" in sql and sql.endswith("CURRENT_TIMESTAMP(3)), ?)")
    assert params[-1] == "tok-a" and len(params) == sql.count("?")
    sql, params = _write(plain, "INSERT INTO session_transcripts")
    assert "source_token_id" not in sql and len(params) == sql.count("?")


def test_a_changed_transcript_records_the_latest_uploader(monkeypatch):
    existing = {"transcript_id": "t-1", "content_sha256": "different", "title": "t", "title_source": "derived",
                "workspace_key": "w", "agent_id": "alice"}
    stamped, plain = _RecordingConn(existing), _RecordingConn(existing)
    _store(monkeypatch, stamped, source_token_id="tok-b")
    _store(monkeypatch, plain)
    sql, params = _write(stamped, "UPDATE session_transcripts")
    assert "captured_at = COALESCE(?, captured_at), source_token_id = ? WHERE transcript_id = ?" in sql
    assert params[-2:] == ["tok-b", "t-1"] and len(params) == sql.count("?")
    sql, params = _write(plain, "UPDATE session_transcripts")
    assert "source_token_id" not in sql and params[-1] == "t-1" and len(params) == sql.count("?")


def test_an_unchanged_transcript_writes_nothing_new(monkeypatch):
    import hashlib
    import json

    doc = TranscriptDocument(source_host="editor", source_ref="ref-1")
    body = json.dumps(doc.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    conn = _RecordingConn({"transcript_id": "t-1", "content_sha256": hashlib.sha256(body).hexdigest(),
                           "title": "t", "title_source": "derived", "workspace_key": "w", "agent_id": None})
    monkeypatch.setattr(store, "_archive_connect", lambda: conn)
    assert store.store_transcript(doc, "w", source_token_id="tok-c") == ("t-1", False)
    assert not any("session_transcripts" in s and s.startswith(("INSERT", "UPDATE")) for s, _ in conn.statements)


@pytest.mark.parametrize("provenance,expected", [
    ({"source": "device:laptop-b", "revoked": False}, "laptop-b"),
    ({"source": "Device:Laptop-B", "revoked": False}, "Laptop-B"),
    ({"source": "my old desktop", "revoked": False}, "my old desktop"),
    ({"source": "device:laptop-a", "revoked": True}, "laptop-a (token revoked)"),
    ({"source": "device:", "revoked": False}, "device:"),
    ({"source": "unknown"}, None), ({"source": ""}, None), ({}, None), (None, None), ("device:x", None),
])
def test_the_device_line_shown_to_a_person(provenance, expected):
    assert store._provenance_device(provenance) == expected


def test_a_resume_without_provenance_renders_as_before():
    from agentloom_runtime.session.store import ResumePack, SessionRecord

    session = SessionRecord(session_id="s", agent_id="a", operator_id="o", workspace_key="w", status="open")
    pack = ResumePack(session=session, checkpoint={"created_at": "2026-12-12", "host_hint": "h", "ide_hint": "i",
                                                   "next_action": "n"})
    text = store.render_resume_pack(pack)
    assert "recorded on: h / i" in text and "token revoked" not in text


def test_the_migrations_are_registered_for_both_stores():
    mysql = {m.filename for m in migrate.MIGRATIONS}
    sqlite = {m.filename for m in migrate.SQLITE_MIGRATIONS}
    assert "026_session_source_token.sql" in mysql and "0004_session_source_token.sql" in sqlite
    for dialect, name in (("mysql", "026_session_source_token.sql"), ("sqlite", "0004_session_source_token.sql")):
        assert (migrate.migrations_dir(dialect) / name).is_file()


def test_the_mysql_migration_is_additive_nullable_and_has_no_foreign_key():
    text = (migrate.migrations_dir("mysql") / "026_session_source_token.sql").read_text(encoding="utf-8").upper()
    statements = [line for line in text.splitlines() if not line.lstrip().startswith("--")]
    code = "\n".join(statements)
    assert code.count("ADD COLUMN") == 2 and "VARCHAR(32) NULL" in code
    assert "FOREIGN KEY" not in code and "REFERENCES" not in code and "NOT NULL" not in code
    assert "DROP" not in code


def test_provenance_survives_the_wire_and_an_older_reader_ignores_it():
    from agentloom_runtime.session import codec
    from agentloom_runtime.session.store import ResumePack, SessionRecord

    session = SessionRecord(session_id="s", agent_id="a", operator_id="o", workspace_key="w", status="open")
    checkpoint = {"created_at": "2026-12-12", "host_hint": "h", "ide_hint": "i", "next_action": "n",
                  "provenance": {"source": "device:laptop-a", "revoked": False}}
    pack = codec.decode_result("resume", codec.encode_result("resume", ResumePack(session=session, checkpoint=checkpoint)))
    assert pack.checkpoint["provenance"] == {"source": "device:laptop-a", "revoked": False}
    assert "recorded on: laptop-a" in store.render_resume_pack(pack)
    # a reader that knows nothing about provenance only sees an extra key in a plain dict
    assert pack.checkpoint["next_action"] == "n"

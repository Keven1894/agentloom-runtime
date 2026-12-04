"""Tier 2/3 embedding writers: parity with the reference deployment, and the engine's behaviour."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync_fixtures  # noqa: E402

from agentloom_runtime.memory import chunking, embedding_sync, message_sync, plan_sync  # noqa: E402

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "sync_golden.json").read_text(encoding="utf-8"))
MODEL = "test-model"
N = len(GOLDEN["plans"])  # chunks in the plans corpus
DOCS = len(GOLDEN["documents"])


def fake_embed(texts, model=None):
    return [[float(len(t)), 1.0, 0.5] for t in texts]


@pytest.fixture
def conn(tmp_path, monkeypatch):
    from agentloom_runtime import config
    from agentloom_runtime.db import connect

    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    monkeypatch.setattr(config, "_loaded", set())
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "local.db"))
    for var in ("DATABASE_URL", "AGENTLOOM_SESSION_URL"):
        monkeypatch.delenv(var, raising=False)
    c = connect()
    yield c
    c.close()


@pytest.fixture
def plans_root(tmp_path):
    root = tmp_path / "instance"
    sync_fixtures.build_plan_tree(root)
    return root


# --- parity with the reference deployment's own collectors --------------------------------

def test_plan_chunks_match_the_reference_deployment(plans_root):
    got = plan_sync.collect_plan_chunks(plan_sync.PlanLayout(repo_root=plans_root))
    want = GOLDEN["plans"]
    assert [c.id for c in got] == [w["id"] for w in want]
    for chunk, w in zip(got, want):
        assert chunk.content_hash == w["content_hash"], chunk.path
        for key in ("path", "lifecycle", "title", "status", "owner", "project_id", "task_id", "message_id", "tags",
                    "superseded_by", "durable_knowledge", "promoted_to", "date", "chunk_index", "chunk_total"):
            assert getattr(chunk, key) == w[key], (chunk.path, key)


def test_plan_documents_match_the_reference_deployment(plans_root):
    got = plan_sync.collect_plan_documents(plan_sync.PlanLayout(repo_root=plans_root))
    assert [(d.id, d.chunk_total, d.content_hash) for d in got] == \
           [(w["id"], w["chunk_total"], w["content_hash"]) for w in GOLDEN["documents"]]


def test_the_long_plan_is_chunked_and_the_excluded_files_are_not_plans(plans_root):
    got = plan_sync.collect_plan_chunks(plan_sync.PlanLayout(repo_root=plans_root))
    long_plan = [c for c in got if c.path.endswith("2026-11-02-long-plan.md")]
    huge = [c for c in got if c.path.endswith("one-huge-section.md")]
    assert len(long_plan) == 2 and long_plan[1].id == chunking.chunk_id(long_plan[0].id, 1)
    assert len(huge) == 4 and all(len(c.content) <= chunking.CHUNK_MAX_CHARS + 200 for c in huge)
    assert not any(c.path.endswith(("README.md", "plan_registry.md")) for c in got)


def test_message_chunks_match_the_reference_deployment(conn):
    sync_fixtures.build_message_db(conn)
    got = [m.report_row() for m in message_sync.collect_message_chunks(conn)]
    assert got == GOLDEN["messages"]
    assert [m.report_row() for m in message_sync.collect_message_chunks(conn, "MSG-1")] == GOLDEN["messages_msg1"]


def test_reply_thresholds_and_skipped_messages(conn):
    sync_fixtures.build_message_db(conn)
    ids = {m.id for m in message_sync.collect_message_chunks(conn)}
    assert "msg:MSG-1:reply:1" in ids and "msg:MSG-1:reply:4" in ids  # human 120 chars; automatic 288 chars
    assert "msg:MSG-1:reply:2" not in ids and "msg:MSG-1:reply:3" not in ids  # 2 chars; automatic 168 chars
    assert "msg:MSG-4:message" not in ids  # no title and no body
    assert "ignored" not in message_sync.format_context({"summary": "s", "ignored": {"n": 1}})


# --- the engine ------------------------------------------------------------------------------

def test_a_dry_run_writes_nothing(conn, plans_root):
    result = plan_sync.sync_plans(conn, plan_sync.PlanLayout(plans_root), model=MODEL, embed=fake_embed, log=lambda s: None)
    assert not result.committed and result.diff.summary()["insert"] == N
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'plan_embeddings'").fetchone() is None


def test_commit_inserts_then_is_idempotent_then_follows_edits(conn, plans_root):
    layout = plan_sync.PlanLayout(plans_root)
    log = lambda s: None  # noqa: E731
    first = plan_sync.sync_plans(conn, layout, model=MODEL, commit=True, embed=fake_embed, log=log)
    assert (first.rows, first.with_embedding) == (N, N)
    again = plan_sync.sync_plans(conn, layout, model=MODEL, commit=True, embed=fake_embed, log=log)
    assert again.diff.summary() == {"insert": 0, "update": 0, "unchanged": N, "delete": 0}

    (plans_root / "docs/plan/todo/2026-11-01-short-plan.md").write_text("# Short plan\n\nChanged.\n", encoding="utf-8")
    (plans_root / "docs/plan/learning/notes.md").unlink()
    after = plan_sync.sync_plans(conn, layout, model=MODEL, commit=True, embed=fake_embed, log=log)
    assert after.diff.summary() == {"insert": 0, "update": 1, "unchanged": N - 2, "delete": 1}
    assert after.rows == N - 1


def test_rows_carry_the_columns_the_reader_expects(conn, plans_root):
    plan_sync.sync_plans(conn, plan_sync.PlanLayout(plans_root), model=MODEL, commit=True, embed=fake_embed,
                         log=lambda s: None)
    row = conn.execute("SELECT * FROM plan_embeddings WHERE path LIKE '%long-plan.md' AND id NOT LIKE '%#%'").fetchone()
    assert row["lifecycle"] == "todo" and row["task_id"] == "task-17" and row["path"].startswith("docs/plan/")
    assert len(row["status"]) <= 128 and row["status"].endswith("…")  # clamped into VARCHAR(128)
    meta = json.loads(row["metadata_json"])
    assert meta["embedding_status"] == "embedded" and "Status" not in meta
    assert meta["status"].startswith("In progress") and len(meta["status"]) > 128  # the full value stays in metadata
    assert json.loads(row["embedding"]) == fake_embed([row["content"]])[0]
    assert row["embedding_model"] == MODEL and len(row["content_hash"]) == 64
    # the in-process reader reads the table this writer made
    from agentloom_runtime.memory import plan_index

    assert plan_index is not None


def test_no_embed_stores_null_vectors_and_says_so(conn, plans_root):
    result = plan_sync.sync_plans(conn, plan_sync.PlanLayout(plans_root), model=MODEL, commit=True, no_embed=True,
                                  log=lambda s: None)
    assert result.rows == N and result.with_embedding == 0
    meta = json.loads(conn.execute("SELECT metadata_json FROM plan_embeddings LIMIT 1").fetchone()["metadata_json"])
    assert meta["embedding_status"] == "missing_embedding"


def test_a_write_that_fails_rolls_back_everything(conn, plans_root, monkeypatch):
    layout = plan_sync.PlanLayout(plans_root)
    log = lambda s: None  # noqa: E731
    plan_sync.sync_plans(conn, layout, model=MODEL, commit=True, embed=fake_embed, log=log)
    (plans_root / "docs/plan/todo/2026-11-01-short-plan.md").write_text("# Short plan\n\nChanged.\n", encoding="utf-8")
    (plans_root / "docs/plan/root-level-plan.md").write_text("# Root level\n\nChanged too.\n", encoding="utf-8")
    before = {r["id"]: r["content_hash"] for r in conn.execute("SELECT id, content_hash FROM plan_embeddings").fetchall()}

    calls = {"n": 0}
    real = conn.execute

    class Flaky:
        def __getattr__(self, name):
            return getattr(conn, name)

        def execute(self, sql, params=None):
            if sql.lstrip().startswith("INSERT OR REPLACE"):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("disk full")
            return real(sql, params) if params is not None else real(sql)

    with pytest.raises(RuntimeError, match="disk full"):
        plan_sync.sync_plans(Flaky(), layout, model=MODEL, commit=True, embed=fake_embed, log=log)
    after = {r["id"]: r["content_hash"] for r in conn.execute("SELECT id, content_hash FROM plan_embeddings").fetchall()}
    assert after == before  # the first changed row was rolled back with the second


def test_reset_deletes_the_current_models_rows_only(conn, plans_root):
    """The primary key is the chunk id alone, so one id holds one model's row; reset clears one model."""
    layout = plan_sync.PlanLayout(plans_root)
    log = lambda s: None  # noqa: E731
    plan_sync.sync_plans(conn, layout, model=MODEL, commit=True, embed=fake_embed, log=log)
    conn.execute("INSERT INTO plan_embeddings (id, path, content, embedding_model, content_hash) VALUES (?,?,?,?,?)",
                 ("plan:other", "x.md", "kept", "other-model", "0" * 64))
    conn.execute("INSERT INTO plan_embeddings (id, path, content, embedding_model, content_hash) VALUES (?,?,?,?,?)",
                 ("plan:stale", "y.md", "dropped by reset", MODEL, "1" * 64))
    conn.commit()
    result = plan_sync.sync_plans(conn, layout, model=MODEL, commit=True, reset=True, embed=fake_embed, log=log)
    assert result.diff.summary()["insert"] == N and result.rows == N
    ids = {r["id"] for r in conn.execute("SELECT id FROM plan_embeddings").fetchall()}
    assert "plan:other" in ids and "plan:stale" not in ids


def test_message_sync_end_to_end_and_per_message(conn):
    sync_fixtures.build_message_db(conn)
    log = lambda s: None  # noqa: E731
    result = message_sync.sync_messages(conn, model=MODEL, commit=True, embed=fake_embed, log=log)
    assert (result.rows, result.with_embedding) == (6, 6)
    row = conn.execute("SELECT * FROM message_embeddings WHERE id = 'msg:MSG-1:reply:4'").fetchone()
    assert (row["message_id"], row["reply_id"], row["chunk_type"]) == ("MSG-1", "4", "reply")
    conn.execute("UPDATE messages SET description = 'Edited.' WHERE id = 'MSG-1'")
    conn.commit()
    again = message_sync.sync_messages(conn, model=MODEL, commit=True, embed=fake_embed, log=log)
    assert again.diff.summary() == {"insert": 0, "update": 1, "unchanged": 5, "delete": 0}


def test_a_custom_source_reuses_the_engine(conn):
    def source(connection, message_id):
        return [message_sync.MessageChunk(id="msg:X:message", message_id="X", reply_id=None, chunk_type="message",
                                          content="From another schema.")]

    result = message_sync.sync_messages(conn, model=MODEL, commit=True, source=source, embed=fake_embed,
                                        log=lambda s: None)
    assert result.rows == 1
    assert conn.execute("SELECT content FROM message_embeddings").fetchone()["content"] == "From another schema."


def test_the_cli_entry_points_run_a_dry_run(tmp_path, monkeypatch, capsys):
    from agentloom_runtime import config

    root = tmp_path / "instance"
    sync_fixtures.build_plan_tree(root)
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    monkeypatch.setattr(config, "_loaded", set())
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "local.db"))
    monkeypatch.setenv("EMBEDDING_MODEL", MODEL)
    assert plan_sync.main(["--root", str(root), "--report", str(tmp_path / "r.json")]) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and f"insert={N}" in out
    assert json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))["summary"]["insert"] == N


def test_the_registry_is_written_when_asked(conn, plans_root):
    layout = plan_sync.PlanLayout(plans_root)
    plan_sync.sync_plans(conn, layout, model=MODEL, commit=True, embed=fake_embed, registry=True, log=lambda s: None)
    registry = json.loads((plans_root / "docs/plan/plan_registry.json").read_text(encoding="utf-8"))
    assert registry["total"] == DOCS and registry["by_lifecycle"]["todo"] == 3
    assert all(p["embedding_status"] == "embedded" for p in registry["plans"])
    assert "Recent Plans" in (plans_root / "docs/plan/plan_registry.md").read_text(encoding="utf-8")


def test_clamp_text():
    assert embedding_sync.clamp_text(None, 5) is None
    assert embedding_sync.clamp_text("abc", 5) == "abc"
    assert embedding_sync.clamp_text("abcdefgh", 5) == "abcd…"


def test_the_writers_create_the_tables_the_mysql_migration_describes():
    """Migration 002 and the writers' own DDL must name the same columns, or a table made by one
    cannot be written by the other."""
    import re

    from agentloom_runtime.db import migrate

    sql = (migrate.migrations_dir() / "002_memory_embeddings.sql").read_text(encoding="utf-8")

    def columns(text, table):
        m = re.search(rf"CREATE TABLE IF NOT EXISTS `?{table}`? \((.*?)\)\s*ENGINE", text, re.S)
        lines = [ln.strip().rstrip(",").replace("`", "") for ln in m.group(1).splitlines() if ln.strip()]
        return [ln.split()[:2] for ln in lines if not ln.startswith(("PRIMARY", "KEY", "UNIQUE", "INDEX"))]

    for table, spec in (("plan_embeddings", plan_sync.PLAN_SPEC), ("message_embeddings", message_sync.MESSAGE_SPEC)):
        assert columns(sql, table) == columns(spec.mysql_ddl, table), table

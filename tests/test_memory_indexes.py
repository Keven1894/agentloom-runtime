"""agentloom_runtime.memory (G3 R2): the store indexes on a real SQLite database through an injected connection.

Covers the forward-ported behaviour (KG partition filtering, incremental message
patching, the database watermark), connection injection, the dialect-safe
query-embedding cache, and the rule that an optional read never creates a store.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agentloom_runtime.db.adapter import connect as db_connect
from agentloom_runtime.db.adapter import settings_from_url
from agentloom_runtime.memory import (
    connection,
    docshare_index,
    embedding_provider,
    kg_index,
    message_index,
    partition,
    plan_index,
    sync,
)

MODEL = "text-embedding-3-small"
SCHEMA = """
CREATE TABLE knowledge_embeddings (id TEXT, node_id TEXT, node_type TEXT, source_file TEXT, topic TEXT,
  content TEXT, embedding TEXT, updated_at TEXT);
CREATE TABLE plan_embeddings (id TEXT, path TEXT, title TEXT, lifecycle TEXT, status TEXT, owner TEXT,
  project_id TEXT, task_id TEXT, message_id TEXT, tags TEXT, content TEXT, embedding TEXT, embedding_model TEXT,
  updated_at TEXT);
CREATE TABLE docshare_embeddings (doc_id TEXT, embedding TEXT, embedding_model TEXT, updated_at TEXT);
CREATE TABLE messages (id TEXT, title TEXT, reporter TEXT, recipient TEXT, category TEXT, severity TEXT,
  status TEXT, project_id TEXT, task_id TEXT, created_at TEXT);
CREATE TABLE message_embeddings (id TEXT, message_id TEXT, reply_id TEXT, chunk_type TEXT, content TEXT,
  embedding TEXT, embedding_model TEXT, updated_at TEXT);
CREATE TABLE query_embedding_cache (cache_key TEXT PRIMARY KEY, embedding_model TEXT, dimensions INTEGER,
  query_norm TEXT, embedding TEXT);
"""


def _vec(*xs):
    return json.dumps(list(xs))


MYSQL_URL = os.environ.get("AGENTLOOM_TEST_MYSQL_URL", "").strip()
BACKENDS = ["sqlite", pytest.param("mysql", marks=pytest.mark.skipif(
    not MYSQL_URL, reason="set AGENTLOOM_TEST_MYSQL_URL=mysql://user@host:port/db (a disposable database)"))]
TABLES = ("knowledge_embeddings", "plan_embeddings", "docshare_embeddings", "messages", "message_embeddings",
          "query_embedding_cache")


@pytest.fixture(params=BACKENDS)
def store(request, tmp_path, monkeypatch):
    """A store with a few rows of each kind, injected into every index: SQLite, and MySQL when configured."""
    monkeypatch.setenv("EMBEDDING_MODEL", MODEL)
    if request.param == "mysql":
        settings = settings_from_url(MYSQL_URL)
        schema = SCHEMA.replace("cache_key TEXT PRIMARY KEY", "cache_key VARCHAR(64) PRIMARY KEY")
    else:
        settings = settings_from_url(f"sqlite:///{(tmp_path / 'mem.db').as_posix()}")
        schema = SCHEMA
    conn = db_connect(settings=settings)
    for table in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for statement in schema.strip().split(";"):
        if statement.strip():
            conn.execute(statement)
    rows = [
        ("knowledge_embeddings", ("k1", "kg:doc:guide", "document", "docs/guides/curate.md", "curation", "how to curate",
                                  _vec(1, 0, 0), "2026-12-01")),
        ("knowledge_embeddings", ("k2", "kg:doc:biosketch", "document", "docs/x/biosketch.md", "biosketch", "personal",
                                  _vec(0.9, 0.1, 0), "2026-12-01")),
        ("knowledge_embeddings", ("k3", "kg:skill:s1", "skill", "agents/skills/s1.md", "skill", "a skill",
                                  _vec(0, 1, 0), "2026-12-01")),
        ("plan_embeddings", ("p1", "docs/plan/todo/a.md", "Plan A", "todo", "Draft", "keven", "proj-1", None, None, "[]",
                             "plan a", _vec(1, 0, 0), MODEL, "2026-12-01")),
        ("plan_embeddings", ("p2", "docs/plan/todo/b.md", "Plan B", "todo", "Draft", "hong", "proj-2", None, None, "[]",
                             "plan b", _vec(0, 1, 0), MODEL, "2026-12-01")),
        ("docshare_embeddings", ("d1", _vec(1, 0, 0), MODEL, "2026-12-01")),
        ("docshare_embeddings", ("d2", _vec(0, 0, 1), MODEL, "2026-12-01")),
        ("messages", ("M1", "flood question", "alice", "agent", "question", "low", "open", "proj-1", None, "2026-12-01")),
        ("messages", ("M2", "budget", "bob", "agent", "question", "low", "open", "proj-2", None, "2026-12-01")),
        ("message_embeddings", ("e1", "M1", None, "message", "flood", _vec(1, 0, 0), MODEL, "2026-12-01")),
        ("message_embeddings", ("e2", "M2", None, "message", "budget", _vec(0.8, 0.2, 0), MODEL, "2026-12-01")),
    ]
    for table, values in rows:
        conn.execute(f"INSERT INTO {table} VALUES ({', '.join('?' for _ in values)})", list(values))
    conn.commit()
    conn.close()

    connection.set_connection_factory(lambda: db_connect(settings=settings))
    sync.clear_watermark_cache()
    embedding_provider._TABLE_PROBE.clear()
    embedding_provider._QUERY_MEMORY.clear()
    for invalidate in (kg_index.invalidate_kg_embedding_index, plan_index.invalidate_plan_embedding_index,
                       docshare_index.invalidate_docshare_embedding_index,
                       message_index.invalidate_message_embedding_index):
        invalidate()
    yield settings
    connection.set_connection_factory(None)
    partition.set_partition_resolver(None)
    sync.clear_watermark_cache()
    embedding_provider._TABLE_PROBE.clear()
    embedding_provider._QUERY_MEMORY.clear()


# --- the indexes read the injected database -------------------------------------------------

def test_kg_index_ranks_and_filters_by_type(store):
    hits = kg_index.search_kg_ids_by_vector([1, 0, 0], limit=5)
    assert [h[0] for h in hits] == ["k1", "k2", "k3"]
    assert [h[0] for h in kg_index.search_kg_ids_by_vector([1, 0, 0], node_types=["skill"])] == ["k3"]


def test_kg_partition_uses_the_registered_resolver(store):
    def resolver(node_id, source_file, topic, *, category_id=None, visibility_tier=None):
        return ("cat-guides", "private_pii" if "biosketch" in (source_file or "") else "internal_research")

    partition.set_partition_resolver(resolver)
    kg_index.invalidate_kg_embedding_index()
    capped = kg_index.search_kg_ids_by_vector([1, 0, 0], max_visibility="internal_ops")
    assert [h[0] for h in capped] == ["k1", "k3"]
    assert capped[0][2]["visibility_tier"] == "internal_research" and capped[0][2]["category_id"] == "cat-guides"
    assert kg_index.search_kg_ids_by_vector([1, 0, 0], allowed_categories=["cat-other"]) == []
    assert len(kg_index.search_kg_ids_by_vector([1, 0, 0])) == 3  # no partition requested: no filtering


def test_default_partition_fails_closed(store):
    kg_index.invalidate_kg_embedding_index()
    hits = kg_index.search_kg_ids_by_vector([1, 0, 0])
    assert {h[2]["visibility_tier"] for h in hits} == {"internal_ops"}
    assert kg_index.search_kg_ids_by_vector([1, 0, 0], max_visibility="internal_research") == []


def test_plan_and_docshare_indexes(store):
    plans = plan_index.search_plan_chunks_by_vector([1, 0, 0], limit=5)
    assert [row["id"] for row, _ in plans] == ["p1", "p2"]
    assert [row["id"] for row, _ in plan_index.search_plan_chunks_by_vector([1, 0, 0], filters={"owner": None,
                                                                                               "project_id": "proj-2"})] == ["p2"]
    docs = docshare_index.search_doc_ids_by_vector([1, 0, 0], min_score=0.5)
    assert [d for d, _ in docs] == ["d1"]


def test_message_index_viewer_filter(store):
    hits = message_index.search_message_chunks_by_vector([1, 0, 0])
    assert [row["message_id"] for row, _ in hits] == ["M1", "M2"]
    alice = message_index.search_message_chunks_by_vector([1, 0, 0], filters={"agent_name": "alice"})
    assert [row["message_id"] for row, _ in alice] == ["M1"]


def test_message_index_patches_one_message_in_place(store):
    message_index.search_message_chunks_by_vector([1, 0, 0])  # load
    conn = db_connect(settings=store)
    conn.execute("INSERT INTO message_embeddings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 ["e3", "M1", "R1", "reply", "flood reply", _vec(0.95, 0.05, 0), MODEL, "2026-12-02"])
    conn.commit()
    conn.close()
    message_index.update_message_chunks("M1")
    hits = message_index.search_message_chunks_by_vector([1, 0, 0])
    assert ("M1", "R1") in {(row["message_id"], row["reply_id"]) for row, _ in hits}
    conn = db_connect(settings=store)
    conn.execute("DELETE FROM message_embeddings WHERE message_id = ?", ["M1"])
    conn.commit()
    conn.close()
    message_index.update_message_chunks("M1")
    assert [row["message_id"] for row, _ in message_index.search_message_chunks_by_vector([1, 0, 0])] == ["M2"]


def test_the_db_watermark_reloads_after_another_host_writes(store, monkeypatch):
    monkeypatch.setenv("AGENTLOOM_INDEX_WATERMARK_TTL_S", "0")
    assert len(kg_index.search_kg_ids_by_vector([0, 0, 1], limit=10)) == 3
    conn = db_connect(settings=store)
    conn.execute("INSERT INTO knowledge_embeddings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 ["k4", "kg:doc:new", "document", "docs/new.md", "new", "new", _vec(0, 0, 1), "2026-12-02"])
    conn.commit()
    conn.close()
    hits = kg_index.search_kg_ids_by_vector([0, 0, 1], limit=10)
    assert hits[0][0] == "k4"  # no restart, no marker file: the watermark changed
    token = sync.embeddings_sync_mtime("kg")
    assert isinstance(token, tuple) and token[1][0] == 4


def test_register_embedding_table_turns_the_watermark_off(store):
    sync.register_embedding_table("kg", None)
    try:
        assert sync.embeddings_sync_mtime("kg") is None
    finally:
        sync.register_embedding_table("kg", "knowledge_embeddings")


# --- the query-embedding cache --------------------------------------------------------------------

def test_query_cache_is_dialect_safe_and_shared(store, monkeypatch):
    calls = []
    monkeypatch.setattr(embedding_provider, "embed_texts", lambda texts, model=None: calls.append(list(texts)) or [[0.1, 0.2]])
    assert embedding_provider.embed_query("  flood   risk ") == [0.1, 0.2]
    assert embedding_provider.embed_query("flood risk") == [0.1, 0.2]  # same normalized key: memory
    embedding_provider._QUERY_MEMORY.clear()
    assert embedding_provider.embed_query("flood risk") == [0.1, 0.2]  # from the table (INSERT OR IGNORE on SQLite)
    assert len(calls) == 1
    conn = db_connect(settings=store)
    row = conn.execute("SELECT cache_key, dimensions, query_norm FROM query_embedding_cache").fetchone()
    conn.close()
    assert row["cache_key"] == embedding_provider._query_cache_key(MODEL, "flood risk")
    assert (row["dimensions"], row["query_norm"]) == (2, "flood risk")


def test_query_memory_is_bounded(store, monkeypatch):
    monkeypatch.setattr(embedding_provider, "_query_cache_table", lambda: False)
    monkeypatch.setattr(embedding_provider, "embed_texts", lambda texts, model=None: [[1.0]])
    for i in range(embedding_provider._QUERY_MEMORY_LIMIT + 20):
        embedding_provider.embed_query(f"q{i}")
    assert len(embedding_provider._QUERY_MEMORY) == embedding_provider._QUERY_MEMORY_LIMIT


# --- an optional read never creates a store -----------------------------------------------------------

def test_optional_reads_never_create_a_sqlite_store(tmp_path, monkeypatch):
    target = tmp_path / ".agentloom" / "local.db"
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(target))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    connection.set_connection_factory(None)
    sync.clear_watermark_cache()
    embedding_provider._TABLE_PROBE.clear()
    assert connection.would_create_store() is True
    assert sync.db_watermark("kg") is None
    assert embedding_provider._query_cache_table() is False
    assert not target.exists() and not target.parent.exists()
    connection.set_connection_factory(lambda: None)
    assert connection.would_create_store() is False  # a host factory is the host's business
    connection.set_connection_factory(None)
    embedding_provider._TABLE_PROBE.clear()

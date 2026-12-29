"""A team of instances (kg.team, kg.store_owner, service.team_tools), on the local SQLite store.

The exit tests of the design: two instances sync into one store in any order and neither loses a
row; identical pack chunk ids coexist; a partner never receives a row outside its view, on the
vector path or the keyword path; a stale clone cannot erase newer knowledge; a partner works with
only a token; the owner's table cannot be rebuilt by another instance.
"""

from __future__ import annotations

import json
import os
import threading
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agentloom_runtime.db import dialect as sql_dialect
from agentloom_runtime.db.migrate import apply_migrations
from agentloom_runtime.kg import retrieval, store_owner, team
from agentloom_runtime.memory import embedding_sync, kg_index
from agentloom_runtime.memory.partition import set_partition_resolver
from agentloom_runtime.service import MemoryTokenStore, ServicePolicy, ToolService
from agentloom_runtime.service.mcp_http import Unauthorized
from agentloom_runtime.service.team_tools import team_tools

OWNER = "owner-inst"
MODEL = "test-model"
C1 = "a" * 40
C2 = "b" * 40
C3 = "c" * 40


def fake_embed(texts, model=None):
    return [[1.0, float(len(t) % 7), 0.5] for t in texts]


def one_vec(_text):
    return [1.0, 1.0, 1.0]


MYSQL_URL = os.environ.get("AGENTLOOM_TEST_MYSQL_URL", "").strip()
BACKENDS = ["sqlite", pytest.param("mysql", marks=pytest.mark.skipif(
    not MYSQL_URL, reason="set AGENTLOOM_TEST_MYSQL_URL=mysql://user@host:port/db (a disposable database)"))]
#: Emptied before each MySQL test. The tests delete every row in them: never point at data that matters.
_MYSQL_TABLES = (team.TEAM_TABLE, team.STATE_TABLE, team.SHARE_TABLE, store_owner.MARKER_TABLE)


@pytest.fixture(params=BACKENDS)
def db(request, tmp_path, monkeypatch):
    from agentloom_runtime import config
    from agentloom_runtime.db import connect

    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    monkeypatch.setattr(config, "_loaded", set())
    for var in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL", "AGENTLOOM_SESSION_URL", "AGENTLOOM_INSTANCE_ID",
                "AGENTLOOM_DB_DRIVER", "AGENTLOOM_DB_PATH", "AGENTLOOM_DB_HOST", "AGENTLOOM_DB_NAME",
                "AGENTLOOM_DB_USER", "AGENTLOOM_DB_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    if request.param == "mysql":
        monkeypatch.setenv("DATABASE_URL", MYSQL_URL)
    else:
        monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
        monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "local.db"))
    c = connect()
    apply_migrations("team", conn=c)
    if request.param == "mysql":
        for table in _MYSQL_TABLES:
            if sql_dialect.table_exists(c, table):
                c.execute(f"DELETE FROM {table}")
        c.execute("DROP TABLE IF EXISTS knowledge_embeddings")
        c.commit()
    kg_index.invalidate_kg_embedding_index()
    yield connect
    c.close()
    set_partition_resolver(None)
    kg_index.invalidate_kg_embedding_index()


@pytest.fixture
def conn(db):
    c = db()
    yield c
    c.close()


SETTINGS = team.TeamSettings(owner_instance=OWNER, embedding_model=MODEL)


def chunks(*ids, body="knowledge about the coastal sensors"):
    return [{"chunk_id": cid, "source_file": "domain-skills-graph.json", "node_id": cid.split(":")[-1],
             "node_type": "skill", "topic": cid, "content": f"{body} ({cid})"} for cid in ids]


def rows(conn, instance=None):
    sql = f"SELECT id, instance_id, chunk_id FROM {team.TEAM_TABLE}"
    params = []
    if instance:
        sql += " WHERE instance_id = ?"
        params = [instance]
    return {r["id"] for r in conn.execute(sql, params).fetchall()}


def sync(conn, instance, items, commit, expected=None, **kw):
    return team.sync_instance(conn, instance, items, settings=SETTINGS, commit_sha=commit,
                              expected_last_commit=expected, embed=fake_embed, **kw)


# --- the shared writer engine: scope ------------------------------------------------------------


def test_the_engine_scope_confines_diff_and_delete(conn):
    spec = team.team_spec()
    a = team.parse_chunks(chunks("kg:skill:x", "kg:skill:y"), "a", SETTINGS)
    b = team.parse_chunks(chunks("kg:skill:x"), "b", SETTINGS)
    for slice_, items in (("a", a), ("b", b)):
        embedding_sync.rebuild(conn, spec, items, model=MODEL, commit=True, embed=fake_embed,
                               scope={"instance_id": slice_}, log=lambda s: None)
    result = embedding_sync.rebuild(conn, spec, a[:1], model=MODEL, commit=True, embed=fake_embed,
                                    scope={"instance_id": "a"}, log=lambda s: None)
    assert result.diff.to_delete == ["a::kg:skill:y"]
    assert rows(conn) == {"a::kg:skill:x", "b::kg:skill:x"}
    embedding_sync.rebuild(conn, spec, [], model=MODEL, commit=True, reset=True, scope={"instance_id": "a"},
                           log=lambda s: None)
    assert rows(conn) == {"b::kg:skill:x"}


def test_a_scope_column_must_be_a_plain_name(conn):
    with pytest.raises(ValueError):
        embedding_sync.load_existing(conn, team.team_spec(), MODEL, {"instance_id = 1 OR 1": "a"})


# --- writing ----------------------------------------------------------------------------------------


def test_two_instances_sync_in_any_order_and_neither_loses_a_row(conn):
    sync(conn, "alice", chunks("kg:skill:shared", "kg:skill:a1"), C1)
    sync(conn, "bob", chunks("kg:skill:shared", "kg:skill:b1"), C1)
    sync(conn, "alice", chunks("kg:skill:shared", "kg:skill:a1"), C2, expected=C1)
    sync(conn, "bob", chunks("kg:skill:shared", "kg:skill:b1"), C2, expected=C1)
    assert rows(conn) == {"alice::kg:skill:shared", "alice::kg:skill:a1", "bob::kg:skill:shared", "bob::kg:skill:b1"}


def test_an_unchanged_resync_writes_nothing(conn):
    sync(conn, "alice", chunks("kg:skill:a1"), C1)
    again = sync(conn, "alice", chunks("kg:skill:a1"), C2, expected=C1)
    assert again.summary == {"insert": 0, "update": 0, "unchanged": 1, "delete": 0}


def test_content_hash_is_computed_by_the_server(conn):
    item = chunks("kg:skill:a1")[0] | {"content_hash": "0" * 64}
    sync(conn, "alice", [item], C1)
    stored = conn.execute(f"SELECT content_hash FROM {team.TEAM_TABLE}").fetchone()["content_hash"]
    assert stored != "0" * 64 and len(stored) == 64


def test_an_empty_set_is_refused_unless_meant_and_then_deletes_only_that_instance(conn):
    sync(conn, "alice", chunks("kg:skill:a1"), C1)
    sync(conn, "bob", chunks("kg:skill:b1"), C1)
    with pytest.raises(team.TeamSyncRefused) as exc:
        sync(conn, "alice", [], C2, expected=C1)
    assert exc.value.code == "empty"
    sync(conn, "alice", [], C2, expected=C1, allow_empty=True)
    assert rows(conn) == {"bob::kg:skill:b1"}


@pytest.mark.parametrize("secret", [
    "als_abc123_" + "x" * 20,
    "sk-" + "A" * 30,
    "glpat-" + "B" * 20,
    "ghp_" + "C" * 36,
    "xoxb-1234567890-abc",
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "-----BEGIN RSA PRIVATE KEY-----",
])
def test_credential_like_content_is_refused_and_not_echoed(conn, secret):
    with pytest.raises(team.TeamSyncRefused) as exc:
        sync(conn, "alice", chunks("kg:skill:a1", body=f"token {secret} here"), C1)
    assert exc.value.code == "credential"
    assert secret not in str(exc.value)
    assert rows(conn) == set()


def test_the_owner_and_bad_requests_are_refused(conn):
    for instance, items, commit, code in (
        (OWNER, chunks("kg:skill:x"), C1, "owner"),
        ("../evil", chunks("kg:skill:x"), C1, "bad_instance"),
        ("alice", chunks("kg:skill:x"), None, "no_commit"),
        ("alice", chunks("kg:skill:x"), "not-a-sha", "no_commit"),
        ("alice", [{"chunk_id": "x", "content": "y"}], C1, "bad_request"),
    ):
        with pytest.raises(team.TeamSyncRefused) as exc:
            sync(conn, instance, items, commit)
        assert exc.value.code == code, instance
    small = team.TeamSettings(owner_instance=OWNER, embedding_model=MODEL, max_chunks=1)
    with pytest.raises(team.TeamSyncRefused) as exc:
        team.sync_instance(conn, "alice", chunks("kg:a", "kg:b"), settings=small, commit_sha=C1, embed=fake_embed)
    assert exc.value.code == "too_many"


def test_a_stale_clone_cannot_erase_newer_knowledge(conn):
    sync(conn, "alice", chunks("kg:skill:old", "kg:skill:new"), C2)
    # the other machine has not pulled C2: it would send a set without kg:skill:new
    with pytest.raises(team.TeamSyncRefused) as exc:
        sync(conn, "alice", chunks("kg:skill:old"), C3, expected=C1)
    assert exc.value.code == "stale" and C2 in exc.value.message
    with pytest.raises(team.TeamSyncRefused):
        sync(conn, "alice", chunks("kg:skill:old"), C3, expected=None)
    assert rows(conn, "alice") == {"alice::kg:skill:old", "alice::kg:skill:new"}
    forced = sync(conn, "alice", chunks("kg:skill:old"), C3, expected=C1, force=True)
    assert forced.forced and team.sync_status(conn, "alice")["forced"] is True
    assert team.sync_status(conn, "alice")["last_commit"] == C3


def _concurrent_syncs(db, commit_a, commit_b, expected):
    """Two syncs of one instance that overlap between the version check and the write."""
    barrier = threading.Barrier(2)
    outcome = {}

    def slow_embed(texts, model=None):
        try:
            barrier.wait(timeout=1)  # breaks, harmlessly, when the other sync is held at the lock
        except threading.BrokenBarrierError:
            pass
        return fake_embed(texts)

    def run(name, commit):
        c = db()
        try:
            team.sync_instance(c, "alice", chunks("kg:skill:base", f"kg:skill:{name}"), settings=SETTINGS,
                               commit_sha=commit, expected_last_commit=expected, embed=slow_embed)
            outcome[name] = "committed"
        except team.TeamSyncRefused as exc:
            outcome[name] = exc.code
        except Exception as exc:  # noqa: BLE001
            outcome[name] = type(exc).__name__
        finally:
            c.close()

    threads = [threading.Thread(target=run, args=a) for a in (("x", commit_a), ("y", commit_b))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return outcome


def test_concurrent_syncs_from_the_same_state_commit_only_once(db, conn):
    sync(conn, "alice", chunks("kg:skill:base"), C1)
    outcome = _concurrent_syncs(db, C2, C3, expected=C1)
    assert sorted(outcome.values()) == ["committed", "stale"]
    winner = next(k for k, v in outcome.items() if v == "committed")
    conn.commit()
    assert rows(conn, "alice") == {"alice::kg:skill:base", f"alice::kg:skill:{winner}"}
    assert team.sync_status(conn, "alice")["chunk_count"] == 2


def test_concurrent_first_syncs_commit_only_once(db, conn):
    outcome = _concurrent_syncs(db, C1, C2, expected=None)
    assert sorted(outcome.values()) == ["committed", "stale"]
    conn.commit()
    assert len(rows(conn, "alice")) == team.sync_status(conn, "alice")["chunk_count"] == 2


def test_an_open_read_view_does_not_hide_a_newer_sync(db, conn):
    sync(conn, "alice", chunks("kg:skill:x"), C1)
    other = db()
    try:
        assert team.sync_status(other, "alice")["last_commit"] == C1  # opens a read view on MySQL
        sync(conn, "alice", chunks("kg:skill:x", "kg:skill:y"), C2, expected=C1)
        with pytest.raises(team.TeamSyncRefused) as exc:
            sync(other, "alice", chunks("kg:skill:x"), C3, expected=C1)
        assert exc.value.code == "stale"
    finally:
        other.close()


def test_a_dry_run_writes_nothing(conn):
    result = sync(conn, "alice", chunks("kg:skill:a1"), C1, dry_run=True)
    assert not result.committed and result.summary["insert"] == 1
    assert rows(conn) == set() and team.sync_status(conn, "alice") is None


def test_one_table_one_embedding_model(conn):
    sync(conn, "alice", chunks("kg:skill:a1"), C1)
    other = team.TeamSettings(owner_instance=OWNER, embedding_model="another-model")
    with pytest.raises(team.TeamSyncRefused) as exc:
        team.sync_instance(conn, "bob", chunks("kg:skill:b1"), settings=other, commit_sha=C1, embed=fake_embed)
    assert exc.value.code == "model_mismatch"


def test_sync_needs_the_team_migrations(tmp_path, monkeypatch):
    from agentloom_runtime import config
    from agentloom_runtime.db import connect

    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    monkeypatch.setattr(config, "_loaded", set())
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "bare.db"))
    c = connect()
    try:
        with pytest.raises(team.TeamSyncRefused) as exc:
            sync(c, "alice", chunks("kg:skill:a1"), C1)
        assert exc.value.code == "not_installed"
    finally:
        c.close()


def test_leaving_the_team_removes_rows_and_state(conn):
    sync(conn, "alice", chunks("kg:skill:a1", "kg:skill:a2"), C1)
    sync(conn, "bob", chunks("kg:skill:b1"), C1)
    assert team.remove_instance(conn, "alice") == {"rows_deleted": 2}
    assert rows(conn) == {"bob::kg:skill:b1"} and team.sync_status(conn, "alice") is None


def test_the_spec_columns_exist_in_the_migration(conn):
    if sql_dialect.of(conn) == "sqlite":
        columns = {r["name"] for r in conn.execute(f"PRAGMA table_info({team.TEAM_TABLE})").fetchall()}
    else:
        columns = {r["COLUMN_NAME"] for r in conn.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?",
            [team.TEAM_TABLE]).fetchall()}
    assert set(team.team_spec().insert_columns()) | {"created_at", "updated_at"} <= columns
    assert "CREATE TABLE IF NOT EXISTS `team_kg_embeddings`" in team.team_spec().mysql_ddl


# --- the owner marker ---------------------------------------------------------------------------


def test_the_owner_marker_refuses_another_instance(conn):
    assert store_owner.check_owner(conn, "envita").ok  # unclaimed
    store_owner.claim(conn, "envita")
    assert store_owner.read_marker(conn) == "envita"
    assert store_owner.check_owner(conn, "envita").ok
    other = store_owner.check_owner(conn, "partner-a")
    assert not other.ok and "would delete" in other.reason
    assert not store_owner.check_owner(conn, None).ok
    with pytest.raises(store_owner.StoreOwnedByAnotherInstance):
        store_owner.claim(conn, "partner-a")


def test_rebuild_exits_4_on_another_instances_store(conn, tmp_path, monkeypatch, capsys):
    from agentloom_runtime.kg.sync import rebuild

    store_owner.claim(conn, "envita")
    kg_dir = tmp_path / "kg"
    kg_dir.mkdir()
    monkeypatch.setattr(rebuild, "KG_DIR", kg_dir)
    monkeypatch.setattr(rebuild, "EXTRACTORS", {})
    monkeypatch.setenv("AGENTLOOM_INSTANCE_ID", "partner-a")
    for argv in (["rebuild"], ["rebuild", "--commit", "--reset", "--no-embed"]):
        monkeypatch.setattr(sys, "argv", argv)
        assert rebuild.main() == 4
    assert "belongs to instance 'envita'" in capsys.readouterr().out
    monkeypatch.setenv("AGENTLOOM_INSTANCE_ID", "envita")
    monkeypatch.setattr(sys, "argv", ["rebuild", "--commit", "--no-embed"])
    monkeypatch.setattr(rebuild, "REPORT", tmp_path / "report.json")
    assert rebuild.main() == 0


# --- reading: the owner's own search, both paths ----------------------------------------------


def _owner_rows(conn, items):
    from agentloom_runtime.kg.sync.rebuild import ensure_table

    ensure_table(conn)
    for node, content, vec in items:
        conn.execute("INSERT INTO knowledge_embeddings (id, source_file, node_id, node_type, topic, content, embedding) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)",
                     [f"kg:doc:{node}", "domain-knowledge-graph.json", node, "document", node, content,
                      json.dumps(vec) if vec else None])
    conn.commit()
    kg_index.invalidate_kg_embedding_index()


TIERS = {"methods": "internal_research", "runbook": "internal_ops", "salaries": "private_pii",
         "public-page": "public"}


def _resolver(node_id, source_file=None, topic=None, **_kw):
    return None, TIERS.get(node_id, "internal_ops")


def test_search_kg_filters_the_vector_path(conn, monkeypatch):
    _owner_rows(conn, [(n, f"coastal sensors {n}", [1.0, 1.0, 1.0]) for n in TIERS])
    set_partition_resolver(_resolver)
    monkeypatch.setattr(retrieval, "embed_query", lambda q, model=None: [1.0, 1.0, 1.0])
    hits = retrieval.search_kg("coastal sensors", top_k=10, max_visibility="internal_research")
    assert {h["node_id"] for h in hits} == {"methods", "public-page"}
    hits = retrieval.search_kg("coastal sensors", top_k=10, node_ids={"runbook", "methods"})
    assert {h["node_id"] for h in hits} == {"runbook", "methods"}
    assert retrieval.search_kg("coastal sensors", node_ids=set()) == []


def test_search_kg_filters_the_keyword_fallback_and_can_turn_it_off(conn, monkeypatch):
    _owner_rows(conn, [(n, f"coastal sensors {n}", None) for n in TIERS])
    set_partition_resolver(_resolver)
    monkeypatch.setattr(retrieval, "embed_query", lambda q, model=None: None)
    unfiltered = retrieval.search_kg("coastal sensors", top_k=10)
    assert {h["node_id"] for h in unfiltered} == set(TIERS)
    hits = retrieval.search_kg("coastal sensors", top_k=10, max_visibility="internal_research")
    assert {h["node_id"] for h in hits} == {"methods", "public-page"}
    hits = retrieval.search_kg("coastal sensors", top_k=10, node_ids={"salaries"}, max_visibility="internal_ops")
    assert hits == []
    assert retrieval.search_kg("coastal sensors", top_k=10, lexical=False) == []


def test_the_keyword_filter_does_not_starve_results(conn, monkeypatch):
    noise = [(f"ops{i}", "coastal sensors " + "x" * (200 - i), None) for i in range(6)]
    _owner_rows(conn, noise + [("methods", "coastal sensors short", None)])
    set_partition_resolver(_resolver)
    monkeypatch.setattr(retrieval, "embed_query", lambda q, model=None: None)
    hits = retrieval.search_kg("coastal sensors", top_k=1, max_visibility="internal_research")
    assert [h["node_id"] for h in hits] == ["methods"]


# --- sharing ----------------------------------------------------------------------------------------


def test_revoke_wins_and_grants_expire(conn):
    fields = {"methods": frozenset({"*"}), "runbook": frozenset({"alice"})}
    now = datetime(2026, 12, 7, 12, 0)
    team.add_share(conn, OWNER, "public-page", audience="alice", now=now - timedelta(days=40))  # expired
    team.add_share(conn, OWNER, "glossary", audience="*", now=now)
    team.add_share(conn, OWNER, "methods", audience="bob", action="revoke", expires_days=None, now=now)
    live = team.load_share_rows(conn, OWNER, now=now)
    assert team.effective_shares(fields, live, "alice") == {"methods", "runbook", "glossary"}
    assert team.effective_shares(fields, live, "bob") == {"glossary"}
    drift = {(d["node_id"], d["kind"]) for d in team.share_drift(fields, live)}
    assert drift == {("glossary", "grant_not_in_kg"), ("methods", "revoke_not_in_kg")}
    with pytest.raises(ValueError):
        team.add_share(conn, OWNER, "x", expires_days=None)


def test_share_fields_are_read_from_the_graphs(tmp_path):
    (tmp_path / "domain-knowledge-graph.json").write_text(json.dumps({"documents": [
        {"id": "methods", "share": "team"},
        {"id": "runbook", "share": ["alice", "bob"]},
        {"id": "private"},
        {"id": "nested", "children": [{"id": "inner", "share": True}]},
    ]}), encoding="utf-8")
    assert team.load_share_fields(tmp_path) == {
        "methods": frozenset({"*"}), "runbook": frozenset({"alice", "bob"}), "inner": frozenset({"*"})}


def test_the_ceiling_reports_withheld_shares():
    set_partition_resolver(_resolver)
    try:
        withheld = team.shares_above_ceiling({"methods", "runbook", "unclassified"}, "internal_research")
    finally:
        set_partition_resolver(None)
    assert {w["node_id"] for w in withheld} == {"runbook", "unclassified"}


def test_private_pii_cannot_be_a_partner_ceiling():
    with pytest.raises(ValueError):
        team.TeamSettings(owner_instance=OWNER, partner_ceiling="private_pii")


# --- reading: views -------------------------------------------------------------------------------


@pytest.fixture
def team_world(db, conn, monkeypatch):
    _owner_rows(conn, [(n, f"coastal sensors {n}", [1.0, 1.0, 1.0]) for n in TIERS])
    set_partition_resolver(_resolver)
    monkeypatch.setattr(retrieval, "embed_query", lambda q, model=None: [1.0, 1.0, 1.0])
    vec = lambda texts, model=None: [[1.0, 1.0, 1.0] for _ in texts]  # noqa: E731
    team.sync_instance(conn, "alice", chunks("kg:skill:a1"), settings=SETTINGS, commit_sha=C1, embed=vec)
    team.sync_instance(conn, "bob", chunks("kg:skill:b1"), settings=SETTINGS, commit_sha=C1, embed=vec)
    fields = {"methods": frozenset({"*"}), "runbook": frozenset({"*"}), "salaries": frozenset({"*"})}
    shares = team.SharePolicy(OWNER, fields=lambda: fields, connect=db, ttl_s=0)
    return team.TeamIndex(db), shares


def _ids(hits):
    return {(h["instance_id"], h.get("node_id")) for h in hits}


def test_the_owner_sees_everything_attributed(team_world):
    index, shares = team_world
    hits = team.search_team("coastal sensors", team.TeamView(OWNER, True), settings=SETTINGS, index=index,
                            shares=shares, top_k=20, embed=one_vec)
    assert ("alice", "a1") in _ids(hits) and ("bob", "b1") in _ids(hits)
    assert (OWNER, "salaries") in _ids(hits)


def test_a_partner_sees_its_own_slice_and_shared_nodes_under_the_ceiling(team_world):
    index, shares = team_world
    hits = team.search_team("coastal sensors", team.TeamView("alice", False), settings=SETTINGS, index=index,
                            shares=shares, top_k=20, embed=one_vec)
    # runbook (internal_ops) and salaries (private_pii) are shared but above the ceiling; bob is invisible
    assert _ids(hits) == {("alice", "a1"), (OWNER, "methods")}


def test_a_partner_gets_no_keyword_fallback(team_world, monkeypatch):
    index, shares = team_world
    monkeypatch.setattr(retrieval, "embed_query", lambda q, model=None: None)
    hits = team.search_team("coastal sensors", team.TeamView("alice", False), settings=SETTINGS, index=index,
                            shares=shares, top_k=20, embed=lambda q: None)
    assert hits == []


def test_a_revoke_takes_effect_without_a_rebuild(team_world, conn):
    index, shares = team_world
    team.add_share(conn, OWNER, "methods", audience="alice", action="revoke", expires_days=None)
    hits = team.search_team("coastal sensors", team.TeamView("alice", False), settings=SETTINGS, index=index,
                            shares=shares, top_k=20, embed=one_vec)
    assert _ids(hits) == {("alice", "a1")}


# --- the service tools ------------------------------------------------------------------------------


AUD = "owner-service"


@pytest.fixture
def service(team_world, db):
    index, shares = team_world
    store = MemoryTokenStore()
    tools = team_tools(SETTINGS, connect=db, index=index, shares=shares, token_store=store, audience=AUD,
                       embed_texts=lambda texts, model=None: [[1.0, 1.0, 1.0] for _ in texts], embed_query=one_vec)
    svc = ToolService(tools, ServicePolicy(mode="enforce", audience=AUD), store)
    tokens = {
        "alice": store.issue("alice", "worker", AUD, scopes={"kg:sync", "kg:read"})[0],
        "carol": store.issue("carol", "worker", AUD, scopes={"kg:read"})[0],
        "admin": store.issue(OWNER, "operator", AUD, scopes={"admin"})[0],
    }
    return svc, store, tokens


def call(svc, name, args, token=None):
    result = svc.call_tool({"name": name, "arguments": dict(args)}, token)
    text = result["content"][0]["text"]
    return result["isError"], (text if result["isError"] else json.loads(text))


def test_a_partner_syncs_with_only_a_token_and_its_instance_comes_from_the_token(service, conn):
    svc, _store, tokens = service
    status = call(svc, "kg/sync_status", {}, tokens["alice"])[1]
    error, out = call(svc, "kg/sync", {"chunks": chunks("kg:skill:a2"), "commit_sha": C2, "instance": "bob",
                                       "expected_last_commit": status["state"]["last_commit"]}, tokens["alice"])
    assert not error and out["success"] and out["instance_id"] == "alice"
    assert rows(conn, "alice") == {"alice::kg:skill:a2"} and rows(conn, "bob") == {"bob::kg:skill:b1"}


def test_a_refused_sync_is_a_result_not_a_crash(service):
    svc, _store, tokens = service
    error, out = call(svc, "kg/sync", {"chunks": chunks("kg:skill:a2"), "commit_sha": C2}, tokens["alice"])
    assert not error and out == {"success": False, "code": "stale", "error": out["error"]}


def test_scopes_and_classes_are_enforced(service):
    svc, _store, tokens = service
    assert call(svc, "kg/sync", {"chunks": chunks("kg:x"), "commit_sha": C1}, tokens["carol"])[0]  # no kg:sync
    assert call(svc, "kg/search", {"query": "coastal"}, None)[0]                                 # anonymous
    assert call(svc, "kg/share", {"node_id": "methods"}, tokens["alice"])[0]                      # not admin
    assert call(svc, "kg/team_remove", {"instance": "bob"}, tokens["alice"])[0]


def test_search_views_through_the_service(service):
    svc, _store, tokens = service
    partner = call(svc, "kg/search", {"query": "coastal sensors", "top_k": 20}, tokens["alice"])[1]
    assert not {"whole", "kind"} & set(partner["results"][0]), "there is no kg/read here to get the rest with"
    assert partner["view"] == "partner"
    assert {(r["instance_id"], r["node_id"]) for r in partner["results"]} == {("alice", "a1"), (OWNER, "methods")}
    owner = call(svc, "kg/search", {"query": "coastal sensors", "top_k": 20}, tokens["admin"])[1]
    assert owner["view"] == "owner" and ("bob", "b1") in {(r["instance_id"], r["node_id"]) for r in owner["results"]}


def test_removing_a_partner_revokes_its_tokens_and_rows(service, conn):
    svc, store, tokens = service
    error, out = call(svc, "kg/team_remove", {"instance": "alice"}, tokens["admin"])
    assert not error and out["rows_deleted"] == 1 and out["tokens_revoked"] == 1
    assert rows(conn, "alice") == set()
    with pytest.raises(Unauthorized):
        call(svc, "kg/sync_status", {}, tokens["alice"])


def test_share_and_report_through_the_service(service):
    svc, _store, tokens = service
    error, out = call(svc, "kg/share", {"node_id": "glossary", "audience": "alice"}, tokens["admin"])
    assert not error and out["action"] == "grant" and out["expires_at"]
    report = call(svc, "kg/share_report", {"partner": "alice"}, tokens["admin"])[1]
    assert {"node_id": "glossary", "audience": "alice"}.items() <= report["drift"][0].items()
    assert {w["node_id"] for w in report["above_ceiling"]} >= {"runbook", "salaries"}


# --- the partner's chunk set ---------------------------------------------------------------------


def test_partner_chunks_leave_out_framework_files_and_root_nodes(tmp_path, monkeypatch):
    from agentloom_runtime.kg.sync import rebuild

    root = tmp_path / "partner"
    kg_dir = root / "agents" / "knowledge-graphs"
    (root / ".agentloom").mkdir(parents=True)
    kg_dir.mkdir(parents=True)
    (root / "agents" / "skills").mkdir()
    body = "A skill body long enough to be kept as a chunk by the extractor."
    for name in ("own", "packed"):
        (root / "agents" / "skills" / f"{name}.md").write_text(f"# {name}\n\n{body}", encoding="utf-8")
    (kg_dir / "domain-skills-graph.json").write_text(json.dumps({"skills": [
        {"id": "own", "name": "Own", "path": "agents/skills/own.md"},
        {"id": "packed", "name": "Packed", "path": "agents/skills/packed.md"},
        {"id": "domain:root", "name": "Root", "description": body},
    ]}), encoding="utf-8")
    (root / ".agentloom" / "instance.json").write_text(json.dumps({
        "schema_version": 1, "instance": {"id": "alice"},
        "managed_files": {"agents/skills/packed.md": {"owner": "framework", "generator": "pack:general",
                                                      "sha256": "0"}}}), encoding="utf-8")
    monkeypatch.setenv("AGENTLOOM_REPO_ROOT", str(root))
    monkeypatch.setattr(rebuild, "REPO_ROOT", root)
    monkeypatch.setattr(rebuild, "KG_DIR", kg_dir)
    monkeypatch.setattr(rebuild, "EXTRACTORS", {"domain-skills": ("domain-skills-graph.json",
                                                                  rebuild.extract_domain_skills)})
    got = team.collect_partner_chunks()
    assert [c["chunk_id"] for c in got] == ["kg:skill:own"]
    from agentloom_runtime.kg.paths import get_instance_id

    assert get_instance_id() == "alice"


@pytest.fixture
def own_pages(tmp_path, monkeypatch):
    """An instance as AgentLoom lays it out: nodes with a title, most of them with a page."""
    from agentloom_runtime.kg.sync import rebuild

    root, kg_dir = tmp_path / "ana", tmp_path / "ana" / "agents" / "knowledge-graphs"
    kg_dir.mkdir(parents=True)
    long = "\n\n".join(f"## Chapter {i}\n\n" + f"Step {i} of the repair, told in detail. " * 60 for i in range(1, 12))
    pages = {
        "wifi": ("Guest wifi", "Guests ask for it", "Code: 1234"),
        "fapiao": ("\u5f00\u7968\u6d41\u7a0b", "\u600e\u4e48\u5f00\u7968", "\u4ed8\u6b3e\u540e\u4e09\u5929\u5185\u5f00"),
        "handbook": ("Repair handbook", "All steps", f"# Handbook\n\n{long}\n\n## Last chapter\n\nThe spare key hangs behind the blue cabinet."),
        "one-line": ("Minutes", "One paragraph without an end", "word " * 3000 + "zebra"),
        "hours": ("Hours", "9 to 5", None),
    }
    nodes = [{"id": "knowledge:domain:root", "data": {"title": "Root"}},
             {"id": "knowledge:domain:rule", "data": {"title": "Never promise a discount. " * 30}}]
    for slug, (title, description, text) in pages.items():
        if text is not None:
            (root / f"{slug}.md").write_text(text, encoding="utf-8")
        nodes.append({"id": f"knowledge:domain:{slug}", "type": "concept",
                      "data": {"title": title, "description": description, "path": f"{slug}.md"}})
    (kg_dir / "domain-knowledge-graph.json").write_text(json.dumps({"nodes": nodes}), encoding="utf-8")
    monkeypatch.setenv("AGENTLOOM_REPO_ROOT", str(root))
    monkeypatch.setattr(rebuild, "REPO_ROOT", root)
    monkeypatch.setattr(rebuild, "KG_DIR", kg_dir)
    monkeypatch.setattr(rebuild, "EXTRACTORS", {"domain-knowledge": ("domain-knowledge-graph.json", rebuild.extract_domain_knowledge)})
    return {slug: text for slug, (_, _, text) in pages.items()}


def test_a_page_is_sent_whole_however_short_or_long(own_pages):
    items = {}
    for c in team.collect_partner_chunks():
        items.setdefault(c["node_id"].rpartition(":")[2], []).append(c)
    assert {slug: parts[0]["topic"] for slug, parts in items.items() if slug != "rule"} == {
        "wifi": "Guest wifi", "fapiao": "\u5f00\u7968\u6d41\u7a0b", "handbook": "Repair handbook", "one-line": "Minutes", "hours": "Hours"}
    assert items["wifi"][0]["content"] == "Concept: Guest wifi\n\nCode: 1234"
    assert items["fapiao"][0]["content"].endswith(own_pages["fapiao"])
    assert items["hours"][0]["content"] == "Concept: Hours\n\n9 to 5"
    assert items["rule"][0]["content"].count("Never promise a discount.") > 30, "a title that is a whole paragraph is not cut"
    assert [c["chunk_id"].rpartition(":")[2] for c in items["handbook"][:2]] == ["handbook", "handbook#0001"]
    assert all(len(c["content"]) <= team.DEFAULT_MAX_CONTENT_CHARS for parts in items.values() for c in parts)
    for slug in ("handbook", "one-line"):
        assert len(items[slug]) > 1 and "".join(c["content"].partition("\n\n")[2] for c in items[slug]) == own_pages[slug]


@pytest.mark.parametrize("body", [
    "| part | price |\n|---|---|\n" + "| bolt, 12 mm | 0.40 |\n" * 900,
    "\u5148\u5173\u6389\u7535\u6e90\uff0c\u518d\u6253\u5f00\u76d6\u5b50\u3002" * 900,
    "https://example.com/" + "a" * 13000 + " end",
    "\n\n\n## One\n\n" + "x\n\n\n\n" * 2500 + "## Two\n\nshort",
    "```\n" + "## not a heading\n" * 800 + "```\n\n\n",
    "## A\n" + "| a | b |\n" * 589 + "| abc |\n" + "\n" + "## B\n" + "word " * 900,
], ids=["table", "chinese line", "address", "blank lines", "code", "one line break too long"])
def test_parts_joined_are_the_page_again(body):
    from agentloom_runtime.memory.chunking import MIN_TAIL_CHARS, split_exact

    parts = split_exact(body, 5900)
    assert "".join(parts) == body and len(parts) > 1 and all(p.strip() and len(p) < 5900 + 2 * MIN_TAIL_CHARS for p in parts)
    for before, after in zip(parts, parts[1:]):
        assert "a" * 100 in before or before[-1] in " \n\u3002", "not inside a word when there is another place"


def test_a_credential_is_found_where_a_cut_goes_through_it_and_not_sent(own_pages, tmp_path):
    made_up = "glpat-" + "Ab3" * 9
    page = "x" * 5929 + '"' + made_up + '"' + "y" * 5000  # one line without a space: cut anywhere
    heading = "Concept: Guest wifi"
    split = [{"chunk_id": f"w{suffix}", "source_file": "g.json", "node_id": "w", "content": f"{heading}\n\n{part}"}
             for suffix, part in (("", page[:5945]), ("#0001", page[5945:]))]
    assert not any(team.find_secrets(c["content"]) for c in split)
    with pytest.raises(team.TeamSyncRefused, match="GitLab token") as refused:
        team.parse_chunks(split, "alice", SETTINGS)
    assert refused.value.code == "credential" and made_up not in str(refused.value)

    (tmp_path / "ana" / "wifi.md").write_text(page, encoding="utf-8")
    with pytest.raises(team.TeamSyncRefused, match=r"knowledge:domain:wifi \(GitLab token\)") as refused:
        team.collect_partner_chunks()
    assert made_up not in str(refused.value)


def test_a_long_id_leaves_room_for_the_numbers_of_the_parts(own_pages, tmp_path):
    graph = tmp_path / "ana" / "agents" / "knowledge-graphs" / "domain-knowledge-graph.json"
    data = json.loads(graph.read_text(encoding="utf-8"))
    slug = "s" * 160
    for node, path in ((f"knowledge:domain:{slug}a", "handbook.md"), (f"knowledge:domain:{slug}b", "one-line.md"),
                       (f"knowledge:domain:{slug}c", "wifi.md")):
        data["nodes"].append({"id": node, "type": "concept", "data": {"title": "Long", "path": path}})
    numbered, lines = "knowledge:domain:issue#1234", "knowledge:domain:lines"  # the first ends like the number of a part
    name = "n" * 490 + "\nand more"  # cut right after a line break
    data["nodes"] += [{"id": numbered, "type": "concept", "data": {"title": "Issue", "path": "one-line.md"}},
                      {"id": lines, "type": "concept", "name": name, "data": {"name": name, "path": "one-line.md"}}]
    graph.write_text(json.dumps(data), encoding="utf-8")
    chunks_ = team.collect_partner_chunks()
    longest = max(len(c["chunk_id"]) for c in chunks_ if c["node_id"].endswith(slug + "c"))
    assert 186 < longest <= team.MAX_ID_CHARS, "the case this test is about"
    assert len(team.parse_chunks(chunks_, "alice", SETTINGS)) == len(chunks_) == len({c["chunk_id"] for c in chunks_})
    parts = [c for c in chunks_ if c["node_id"] == f"knowledge:domain:{slug}a"]
    assert len(parts) > 1 and team._page_text(team._pages(reversed(parts))[0]) == own_pages["handbook"]
    for node, text in ((numbered, own_pages["one-line"]), (lines, f"Concept: {name}\n\n{own_pages['one-line']}")):
        (page,) = team._pages(c for c in chunks_ if c["node_id"] == node)
        assert len(page) > 1 and team._page_text(page) == text
    assert len(team._pages(chunks_)) == len({c["node_id"] for c in chunks_})


def test_the_owners_own_store_is_built_as_before(own_pages):
    """Its deployments may decide by the topic who reads a row, so the ids stay there."""
    from agentloom_runtime.kg.sync import rebuild

    rows = {c.node_id.rpartition(":")[2]: c for c in rebuild.collect_chunks()}
    assert rows["wifi"].topic == "knowledge:domain:wifi" and "Guests ask for it" in rows["wifi"].content
    assert rows["handbook"].content.endswith("...(truncated)") and "one-line" in rows


def test_an_item_in_parts_is_found_once_and_read_whole(db, conn, own_pages):
    settings_ = team.TeamSettings(owner_instance=OWNER, embedding_model=team.KEYWORDS)
    team.sync_instance(conn, "alice", team.collect_partner_chunks(), settings=settings_, commit_sha=C1)
    index = team.TeamIndex(db)
    hits = index.search_words("Where does the spare key hang?", allow=lambda m: True)
    assert [h["node_id"] for h in hits] == ["knowledge:domain:handbook"] and "blue cabinet" in hits[0]["content"]
    assert len([h for h in index.search_words("repair step", allow=lambda m: True) if h["node_id"].endswith("handbook")]) == 1
    assert index.search_words("one-line", allow=lambda m: True)[0]["topic"] == "Minutes", "found by its id as well"
    got = team.read_item(conn, "alice", "knowledge:domain:handbook")
    assert got == {"node_type": "concept", "topic": "Repair handbook", "text": own_pages["handbook"], "truncated": False}
    assert team.read_item(conn, "bob", "knowledge:domain:handbook") is None

    vectors = lambda texts, model=None: [[1.0, float("blue cabinet" in t), 0.0] for t in texts]  # noqa: E731
    team.reindex(conn, team.DEFAULT_EMBED_MODEL, embed=vectors)
    near = [h for h in index.search([0.0, 1.0, 0.0], limit=3) if h["node_id"].endswith("handbook")]
    assert len(near) == 1 and "blue cabinet" in near[0]["content"], "by its best part"


def test_what_a_database_takes_for_one_name_is_not_read_as_one(conn):
    """MySQL does not tell "Plan" from "plan"; sharing does, so reading must."""
    rows = [{"chunk_id": f"{graph}:{node}", "source_file": "g.json", "node_id": node, "topic": node, "content": f"{node}\n\n{text}"}
            for graph, node, text in (("domain", "Plan", "for everyone"), ("builder", "plan", "for nobody"))]
    team.sync_instance(conn, "alice", rows, settings=team.TeamSettings(OWNER, embedding_model=team.KEYWORDS), commit_sha=C1)
    assert [team.read_item(conn, "alice", n)["text"] for n in ("Plan", "plan")] == ["for everyone", "for nobody"]
    assert team.read_item(conn, "alice", "PLAN") is None


def test_an_item_that_an_older_client_cut_says_so(conn):
    keywords = team.TeamSettings(OWNER, embedding_model=team.KEYWORDS)
    team.sync_instance(conn, "alice", [{"chunk_id": "k", "source_file": "g.json", "node_id": "k", "content": "K\n\n" + "word " * 2000}],
                       settings=keywords, commit_sha=C1)
    got = team.read_item(conn, "alice", "k", longest=keywords.max_content_chars)
    assert got["truncated"] and len(got["text"]) == keywords.max_content_chars - 3
    clipped = [{"chunk_id": "k", "source_file": "g.json", "node_id": "k", "content": "K\n\nThe beginning\n\n...(truncated)"}]
    team.sync_instance(conn, "alice", clipped, settings=keywords, commit_sha=C1, expected_last_commit=C1)
    assert team.read_item(conn, "alice", "k", longest=9000)["truncated"], "a server that keeps longer rows"

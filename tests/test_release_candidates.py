from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import pymysql
import pytest

from agentloom_runtime.db import DatabaseSettings, connect
from agentloom_runtime.db.adapter import MySQLConnectionAdapter
from agentloom_runtime.db.migrate import apply_migrations
from agentloom_runtime.kg import retrieval
from agentloom_runtime.kg.store_owner import claim
from agentloom_runtime.kg.team import TeamSettings
from agentloom_runtime.kg.sync.rebuild import collect_candidate_chunks
from agentloom_runtime.memory.owner_publisher import publish_owner_head
from agentloom_runtime.memory.plan_index import search_plan_chunks_by_vector
from agentloom_runtime.memory.plan_sync import collect_plan_candidate
from agentloom_runtime.memory.release_reader import current_owner_release, owner_release_request
from agentloom_runtime.memory.release_preview import (
    EmbeddingApprovalError,
    build_release_candidate,
    main as preview_main,
    prepare_release_vectors,
    preview_release,
)
from agentloom_runtime.memory.release_validation import CandidateError, CandidateSources
from agentloom_runtime.memory.release_store import LegacyCoverageError, ReleaseConflict, ReleaseStore, _same_embedding
from agentloom_runtime.retrieval import Caller, RetrievalSettings, StoreCatalog, map_stores
from agentloom_runtime.service.auth import Principal
from agentloom_runtime.service.team_tools import team_tools

GRAPH = "graphs/domain-knowledge.json"
REFERENCE = "docs/entry.md"
PLAN = "docs/plan/todo/item.md"
GRAPHS = {"domain-knowledge": GRAPH}
LONG_BODY = "# Entry\n\n## First\n" + "First paragraph. " * 410 + "\n\n## Last\nEnd marker.\n"


def write(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def sources(tmp_path):
    node = {"id": "entry", "type": "document", "data": {"path": REFERENCE}}
    write(tmp_path, GRAPH, json.dumps({"nodes": [node]}))
    write(tmp_path, REFERENCE, LONG_BODY)
    write(tmp_path, PLAN, LONG_BODY)
    return CandidateSources(tmp_path, frozenset({GRAPH, REFERENCE, PLAN}))


def test_candidates_keep_long_document_tails_and_base_ids(sources):
    knowledge = collect_candidate_chunks(sources, GRAPHS)
    documents, plans = collect_plan_candidate(sources, [PLAN])
    assert knowledge[0].id == "kg:domain:entry"
    assert knowledge[1].id == "kg:domain:entry#0001"
    assert plans[0].id == documents[0].id
    assert plans[1].id == f"{documents[0].id}#0001"
    assert documents[0].chunk_total == len(plans) > 1
    assert all(any("End marker." in row.content for row in rows) for rows in (knowledge, plans))
    assert not any("...(truncated)" in row.content for row in knowledge)


@pytest.mark.parametrize("name", [GRAPH, REFERENCE, PLAN])
def test_candidate_rejects_missing_approved_source(sources, name):
    (sources.root / name).unlink()
    with pytest.raises(CandidateError, match="missing or indirect"):
        if name == PLAN:
            collect_plan_candidate(sources, [PLAN])
        else:
            collect_candidate_chunks(sources, GRAPHS)


def test_graph_reference_requires_approval(sources):
    limited = CandidateSources(sources.root, frozenset({GRAPH, PLAN}))
    with pytest.raises(CandidateError, match="Source is not approved"):
        collect_candidate_chunks(limited, GRAPHS)
    with pytest.raises(CandidateError, match="Source is not approved"):
        sources.require("../docs/entry.md")


def test_plan_source_cannot_alias_an_unapproved_file(sources):
    plan = sources.root / PLAN
    plan.unlink()
    plan.symlink_to(sources.root / REFERENCE)
    with pytest.raises(CandidateError, match="missing or indirect"):
        collect_plan_candidate(sources, [PLAN])


def test_duplicate_rows_are_rejected(sources):
    path = sources.root / GRAPH
    obj = json.loads(path.read_text(encoding="utf-8"))
    obj["nodes"].append(obj["nodes"][0])
    path.write_text(json.dumps(obj), encoding="utf-8")
    with pytest.raises(CandidateError, match="Duplicate knowledge ID"):
        collect_candidate_chunks(sources, GRAPHS)
    with pytest.raises(CandidateError, match="Duplicate plan ID"):
        collect_plan_candidate(sources, [PLAN, PLAN])


@pytest.mark.parametrize("layer", ["knowledge", "plan"])
def test_empty_or_unapproved_deletion_is_rejected(sources, layer):
    if layer == "knowledge":
        collect, provided, empty = collect_candidate_chunks, GRAPHS, {}
    else:
        collect, provided, empty = collect_plan_candidate, [PLAN], []
    with pytest.raises(CandidateError, match=f"Empty {layer} candidate"):
        collect(sources, empty)
    with pytest.raises(CandidateError, match=f"Unapproved {layer} deletions"):
        collect(sources, provided, previous_ids={"former-row"})
    assert collect(sources, provided, previous_ids={"former-row"}, approved_deletions={"former-row"})


@pytest.fixture
def preview_repo(sources):
    root = sources.root

    def git(*args):
        command = [
            "git", "-C", str(root), "-c", "user.name=Release Test",
            "-c", "user.email=release-test@example.invalid",
            "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
        ]
        return subprocess.check_output([*command, *args], text=True).strip()

    git("init", "-b", "main")
    git("add", ".")
    git("commit", "-m", "Initial approved source")
    policy = {
        "instance": "fixture",
        "repository": "example.invalid/fixture",
        "branch": "main",
        "approved_paths": sorted(sources.approved_paths),
        "permission_scope": "fixture-members",
        "embedding_model": "fixture-model",
        "embedding_dimensions": 2,
        "graphs": GRAPHS,
        "plans": [PLAN],
    }
    return root, policy, git


def test_preview_uses_fixed_commit_and_reuses_text_for_edge_only_change(preview_repo):
    root, policy, git = preview_repo
    initial = git("rev-parse", "HEAD")
    previous, _ = preview_release(root, initial, policy)
    write(root, PLAN, "Uncommitted change")
    assert preview_release(root, initial, policy)[0] == previous

    graph = json.loads((root / GRAPH).read_text(encoding="utf-8"))
    graph["edges"] = [{"from": "entry", "to": "entry", "type": "supports"}]
    write(root, GRAPH, json.dumps(graph))
    git("add", GRAPH)
    git("commit", "-m", "Change relationship only")
    target = git("rev-parse", "HEAD")
    manifest, summary = preview_release(root, target, policy, previous)
    assert summary["graph_changed"]
    assert not summary["registry_changed"]
    assert manifest["rows"] == previous["rows"]
    for layer, rows in summary["rows"].items():
        assert rows["update"] == 0
        assert rows["reusable_if_valid"] == len(manifest["rows"][layer])

    changed_permissions = {**policy, "permission_scope": "different-members"}
    _, restricted = preview_release(root, target, changed_permissions, manifest)
    assert restricted["permissions_changed"]
    assert all(row_stats["reusable_if_valid"] == 0 for row_stats in restricted["rows"].values())


def test_preview_cli_writes_only_manifest_and_counts(preview_repo, capsys):
    root, policy, git = preview_repo
    policy_path = write(root, "policy.json", json.dumps(policy))
    output = root / "candidate.json"
    assert preview_main([
        "--repo", str(root), "--commit", git("rev-parse", "HEAD"),
        "--policy", str(policy_path), "--manifest-out", str(output),
    ]) == 0
    manifest = output.read_text(encoding="utf-8")
    assert "End marker." not in manifest
    assert "content" not in json.loads(manifest)["rows"]["knowledge"][0]
    assert json.loads(capsys.readouterr().out)["rows"]["plans"]["insert"] > 0


def test_stage_vectors_reuses_valid_cache_and_rebuilds_only_missing_vector(preview_repo):
    root, policy, git = preview_repo
    candidate = build_release_candidate(root, git("rev-parse", "HEAD"), policy)
    batches = []

    def embed(texts, model):
        assert model == policy["embedding_model"]
        batches.append(list(texts))
        return [[1.0, 2.0] for _ in texts]

    vectors = prepare_release_vectors(candidate, embed=embed)
    assert sum(map(len, vectors.values())) == sum(map(len, candidate.chunks.values()))
    assert len(batches) == 1
    cached = {"previous_manifest": candidate.manifest, "previous_vectors": vectors}
    assert prepare_release_vectors(candidate, embed=embed, **cached) == vectors
    assert len(batches) == 1

    row = next(iter(vectors["knowledge"]))
    vectors["knowledge"][row] = "[0, 0]"
    repaired = prepare_release_vectors(candidate, embed=embed, **cached)
    assert len(batches[-1]) == 1
    assert repaired["knowledge"][row] == "[1.0, 2.0]"

    restricted = build_release_candidate(
        root, git("rev-parse", "HEAD"), {**policy, "permission_scope": "other-members"},
    )
    prepare_release_vectors(restricted, embed=embed, **cached)
    assert len(batches[-1]) == sum(map(len, candidate.chunks.values()))


@pytest.mark.parametrize("vector", [[], [0, 0], [1], [1, float("nan")], [1, "2"]])
def test_stage_vectors_rejects_invalid_model_output(preview_repo, vector):
    root, policy, git = preview_repo
    candidate = build_release_candidate(root, git("rev-parse", "HEAD"), policy)
    with pytest.raises(CandidateError, match="empty, invalid, or has the wrong dimension"):
        prepare_release_vectors(candidate, embed=lambda texts, **_: [vector for _ in texts])
    with pytest.raises(CandidateError, match="embedding count"):
        prepare_release_vectors(candidate, embed=lambda *_args, **_kwargs: [])


OWNER_MYSQL_SOCKET = os.environ.get("AGENTLOOM_TEST_OWNER_MYSQL_SOCKET")


@pytest.fixture(params=[
    "sqlite",
    pytest.param("mysql", marks=pytest.mark.skipif(
        not OWNER_MYSQL_SOCKET, reason="requires a disposable local MySQL socket",
    )),
])
def release_store(request, tmp_path):
    if request.param == "sqlite":
        settings = DatabaseSettings(driver="sqlite", path=str(tmp_path / "releases.db"))

        def open_db():
            return connect(settings=settings)

        with open_db() as conn:
            apply_migrations("owner", conn=conn)
        yield ReleaseStore(open_db), open_db
        return

    database = f"owner_release_test_{uuid4().hex}"

    def open_db():
        return MySQLConnectionAdapter(pymysql.connect(
            unix_socket=OWNER_MYSQL_SOCKET, user="root", database=database, charset="utf8mb4",
        ))

    with pymysql.connect(unix_socket=OWNER_MYSQL_SOCKET, user="root", autocommit=True) as admin:
        with admin.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{database}`")
        try:
            with open_db() as conn:
                apply_migrations("owner", conn=conn)
            yield ReleaseStore(open_db), open_db
        finally:
            with admin.cursor() as cursor:
                cursor.execute(f"DROP DATABASE `{database}`")


def stage(preview_repo, previous=None, *, scope=None):
    root, policy, git = preview_repo
    if scope is not None:
        policy = {**policy, "permission_scope": scope}
    candidate = build_release_candidate(root, git("rev-parse", "HEAD"), policy, previous)
    vectors = prepare_release_vectors(candidate, embed=lambda texts, **_: [[1.0, 2.0] for _ in texts])
    return candidate, vectors


def publish(store, staged, *, expected=None, head=None, ancestor=None):
    candidate, vectors = staged
    return store.publish(
        candidate, vectors,
        expected=store.state("fixture") if expected is None else expected,
        trusted_head=head or (lambda: candidate.manifest["commit"]),
        is_ancestor=ancestor or (lambda *_: True),
    )


def change_plan(preview_repo, marker):
    root, _, git = preview_repo
    write(root, PLAN, LONG_BODY + f"\n{marker}\n")
    git("add", PLAN)
    git("commit", "-m", marker)


def test_pinned_reads_keep_one_release_and_unchanged_commit_advances_only_the_check(preview_repo, release_store):
    store, open_db = release_store
    initial = stage(preview_repo)
    first = publish(store, initial)
    pin = store.pin("fixture")
    assert pin.rows("knowledge") and pin.rows("graph") and pin.rows("registry")

    change_plan(preview_repo, "new version marker")
    staged = stage(preview_repo, initial[0].manifest)
    second = publish(store, staged, expected=first)
    assert second.active_release != first.active_release
    assert second.previous_release == first.active_release
    assert not any("new version marker" in row.payload["content"] for row in pin.rows("plans"))
    assert any("new version marker" in row.payload["content"] for row in store.pin("fixture").rows("plans"))
    assert pin.state.active_release == first.active_release

    assert store.pin("other-instance").rows("plans") == []

    preview_repo[2]("commit", "--allow-empty", "-m", "No release data changes")
    unchanged = stage(preview_repo, staged[0].manifest)
    third = publish(store, unchanged)
    assert third.active_release == second.active_release
    assert third.last_checked_commit != second.last_checked_commit
    assert publish(store, unchanged, expected=second) == third
    with open_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM owner_releases").fetchone()[0] == 2


def test_activated_owner_blocks_legacy_knowledge_and_plan_writers(preview_repo, release_store):
    from agentloom_runtime.kg.store_owner import OwnerReleaseManaged, refuse_legacy_owner_write
    from agentloom_runtime.kg.sync.rebuild import apply_diff as old_apply, DiffReport
    from agentloom_runtime.memory.plan_sync import sync_plans
    store, open_db = release_store
    with open_db() as conn:
        refuse_legacy_owner_write(conn)
    first = publish(store, stage(preview_repo))
    with open_db() as conn:
        with pytest.raises(OwnerReleaseManaged):
            old_apply(conn, DiffReport(), {}, {})
    with open_db() as conn:
        with pytest.raises(OwnerReleaseManaged):
            sync_plans(conn, None, model="fixture-model", commit=True)
    from agentloom_runtime.memory.embedding_sync import rebuild as legacy_rebuild, ensure_table
    from agentloom_runtime.memory.plan_sync import PLAN_SPEC
    with open_db() as conn:
        ensure_table(conn, PLAN_SPEC, mysql=conn.dialect == "mysql")
        conn.execute("INSERT INTO plan_embeddings (id,path,content,content_hash,embedding_model) VALUES (?,?,?,?,?)",
                     ["legacy-protected", PLAN, "preserve this legacy row", "a" * 64, "fixture-model"])
        conn.commit()
    with open_db() as conn:
        with pytest.raises(OwnerReleaseManaged):
            legacy_rebuild(conn, PLAN_SPEC, [], model="fixture-model", commit=True, reset=True)
        assert conn.execute("SELECT COUNT(*) AS n FROM plan_embeddings WHERE id='legacy-protected'").fetchone()["n"] == 1
    assert store.state("fixture").active_release == first.active_release


def test_failed_database_write_and_incomplete_readback_keep_previous_release(preview_repo, release_store):
    store, open_db = release_store
    first = publish(store, stage(preview_repo))
    change_plan(preview_repo, "next version")
    staged = stage(preview_repo)
    with open_db() as conn:
        mysql = conn.dialect == "mysql"
        if mysql:
            conn.execute(
                "CREATE TRIGGER fail_plan BEFORE INSERT ON owner_release_rows FOR EACH ROW "
                "BEGIN IF NEW.layer = 'plans' THEN SIGNAL SQLSTATE '45000' "
                "SET MESSAGE_TEXT = 'injected plan write failure'; END IF; END"
            )
        else:
            conn.execute(
                "CREATE TRIGGER fail_plan BEFORE INSERT ON owner_release_rows "
                "WHEN NEW.layer = 'plans' BEGIN SELECT RAISE(ABORT, 'injected plan write failure'); END"
            )
    error_type = pymysql.MySQLError if mysql else sqlite3.IntegrityError
    with pytest.raises(error_type, match="injected plan write failure"):
        publish(store, staged, expected=first)
    assert store.state("fixture") == first

    with open_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM owner_releases").fetchone()[0] == 1
        conn.execute("DROP TRIGGER fail_plan")
        if mysql:
            conn.execute(
                "CREATE TRIGGER ignore_plan BEFORE INSERT ON owner_release_rows FOR EACH ROW "
                "SET NEW.payload_json = IF(NEW.layer = 'plans', JSON_OBJECT('changed', TRUE), NEW.payload_json)"
            )
        else:
            conn.execute(
                "CREATE TRIGGER ignore_plan BEFORE INSERT ON owner_release_rows "
                "WHEN NEW.layer = 'plans' BEGIN SELECT RAISE(IGNORE); END"
            )
    with pytest.raises(CandidateError, match="readback failed"):
        publish(store, staged, expected=first)
    assert store.state("fixture") == first
    assert store.pin("fixture").rows("plans")
    with open_db() as conn:
        conn.execute("DROP TRIGGER ignore_plan")
    with pytest.raises(CandidateError, match="quarantined"):
        publish(store, staged, expected=first)


def test_revocation_applies_to_pinned_sessions_and_survives_rollback(preview_repo, release_store):
    store, _ = release_store
    initial = stage(preview_repo)
    first = publish(store, initial)
    old_reader = store.pin("fixture")
    assert old_reader.rows("knowledge")
    store.revoke_scope("fixture", initial[0].manifest["permission_fingerprint"])
    assert old_reader.rows("knowledge") == []

    second = publish(store, stage(preview_repo, scope="new authorized scope"), expected=first)
    bad_reader = store.pin("fixture")
    assert bad_reader.rows("plans")
    restored = store.rollback(second)
    assert restored.active_release == first.active_release
    for layer in ("knowledge", "plans", "graph", "registry"):
        assert store.pin("fixture").rows(layer) == []
        assert bad_reader.rows(layer) == []
    with pytest.raises(CandidateError, match="revoked"):
        publish(store, initial)
    with pytest.raises(ReleaseConflict, match="no longer current"):
        store.rollback(second)


def test_earlier_and_diverged_jobs_cannot_replace_the_active_release(preview_repo, release_store):
    store, _ = release_store
    initial = stage(preview_repo)
    first = publish(store, initial)
    change_plan(preview_repo, "newer commit")
    newer = stage(preview_repo)
    with pytest.raises(ReleaseConflict, match="diverged"):
        publish(store, newer, ancestor=lambda *_: False)
    assert store.state("fixture") == first
    latest = publish(store, newer)
    with pytest.raises(ReleaseConflict, match="trusted branch head"):
        publish(store, initial, expected=first, head=lambda: latest.last_checked_commit)
    assert store.state("fixture") == latest


def test_only_one_concurrent_publisher_can_advance_an_expected_state(preview_repo, release_store):
    store, _ = release_store
    base = publish(store, stage(preview_repo))
    change_plan(preview_repo, "concurrent commit")
    candidates = [stage(preview_repo, scope=scope) for scope in ("scope A", "scope B")]
    both_checked = Barrier(2)

    def try_publish(staged):
        def head():
            both_checked.wait(timeout=5)
            return staged[0].manifest["commit"]

        try:
            return publish(store, staged, expected=base, head=head)
        except ReleaseConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [result for result in pool.map(try_publish, candidates) if result is not None]
    assert len(winners) == 1
    assert store.state("fixture") == winners[0]


def test_owner_runner_rechecks_the_ref_and_reuses_prior_vectors(preview_repo, release_store):
    root, policy, git = preview_repo
    store, _ = release_store
    batches = []

    def head():
        return git("rev-parse", "refs/heads/main")

    def embed(texts, model):
        batches.append(list(texts))
        return [[1.0, 2.0] for _ in texts]

    first = publish_owner_head(store, root, policy, trusted_head=head, embed=embed)
    assert len(batches) == 1
    assert publish_owner_head(store, root, policy, trusted_head=head, embed=embed) == first
    assert len(batches) == 1

    change_plan(preview_repo, "build interrupted")
    with pytest.raises(CandidateError, match="embedding count"):
        publish_owner_head(store, root, policy, trusted_head=head, embed=lambda *_args, **_kwargs: [])
    assert store.state("fixture") == first

    def change_head_after_embedding(texts, model):
        result = embed(texts, model)
        change_plan(preview_repo, "head moved")
        return result

    with pytest.raises(ReleaseConflict, match="trusted branch head"):
        publish_owner_head(store, root, policy, trusted_head=head, embed=change_head_after_embedding)
    assert store.state("fixture") == first
    resumed = publish_owner_head(store, root, policy, trusted_head=head, embed=embed)
    assert resumed.last_checked_commit == head()
    assert resumed.active_release != first.active_release
    assert len(batches[-1]) < len(batches[0])


def test_active_readback_failure_rolls_back_without_reusing_the_bad_release(preview_repo, release_store):
    store, open_db = release_store
    first = publish(store, stage(preview_repo))
    change_plan(preview_repo, "new active release")
    staged = stage(preview_repo)
    second = publish(store, staged)
    with open_db() as conn:
        conn.execute(
            "UPDATE owner_release_rows SET embedding_json = NULL WHERE release_id = ? AND layer = 'plans'",
            [second.active_release],
        )
        conn.commit()
    with pytest.raises(CandidateError, match="readback failed"):
        publish(store, staged, expected=second)
    assert store.state("fixture").active_release == first.active_release
    with pytest.raises(CandidateError, match="quarantined"):
        publish(store, staged)


def test_head_is_rechecked_after_staging_without_exposing_staged_rows(preview_repo, release_store):
    store, open_db = release_store
    first = publish(store, stage(preview_repo))
    change_plan(preview_repo, "staged but never active")
    staged = stage(preview_repo)
    checks = 0

    def head():
        nonlocal checks
        checks += 1
        if checks == 1:
            return staged[0].manifest["commit"]
        with open_db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM owner_releases").fetchone()[0] == 2
        assert store.pin("fixture").state == first
        change_plan(preview_repo, "replacement branch head")
        return preview_repo[2]("rev-parse", "HEAD")

    with pytest.raises(ReleaseConflict, match="trusted branch head"):
        publish(store, staged, expected=first, head=head)
    assert checks == 2
    assert store.state("fixture") == first


def test_content_approved_pilot_refuses_changes_under_an_approved_path(preview_repo):
    root, policy, git = preview_repo
    hashes = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in policy["approved_paths"]}
    pinned = {**policy, "approved_source_hashes": hashes}
    baseline = git("rev-parse", "HEAD")
    assert preview_release(root, baseline, pinned)[0]["rows"]["plans"]
    with pytest.raises(CandidateError, match="cover exactly the approved paths"):
        preview_release(root, baseline, {**pinned, "approved_source_hashes": {PLAN: hashes[PLAN]}})
    change_plan(preview_repo, "Requires renewed content approval")
    with pytest.raises(CandidateError, match="Source needs renewed content approval"):
        preview_release(root, git("rev-parse", "HEAD"), pinned)


def _legacy_catalog(open_db, *, knowledge=(), plans=()):
    with open_db() as conn:
        conn.execute("CREATE TABLE knowledge_embeddings (id VARCHAR(191) PRIMARY KEY, node_id VARCHAR(191))")
        conn.execute("CREATE TABLE plan_embeddings (id VARCHAR(191) PRIMARY KEY, path VARCHAR(512))")
        if knowledge:
            conn.executemany("INSERT INTO knowledge_embeddings (id, node_id) VALUES (?, ?)", knowledge)
        if plans:
            conn.executemany("INSERT INTO plan_embeddings (id, path) VALUES (?, ?)", plans)
        conn.commit()


def test_first_owner_release_blocks_narrow_catalog_before_embedding(preview_repo, release_store):
    root, policy, git = preview_repo
    store, open_db = release_store
    _legacy_catalog(
        open_db,
        knowledge=[("entry-old-chunk", "entry"), ("other-chunk-a", "other"), ("other-chunk-b", "other")],
        plans=[("plan-old-chunk", PLAN), ("other-plan", "docs/plan/todo/other.md")],
    )
    head = lambda: git("rev-parse", "HEAD")
    with pytest.raises(LegacyCoverageError) as blocked:
        publish_owner_head(store, root, policy, trusted_head=head, embed=lambda *_args, **_kwargs: pytest.fail(
            "An incomplete first release must not send text for embedding",
        ))
    assert (blocked.value.knowledge, blocked.value.plans) == (1, 1)
    assert store.state("fixture").active_release is None
    with pytest.raises(LegacyCoverageError):
        publish(store, stage(preview_repo))


def test_first_owner_release_accepts_rechunking_and_approved_legacy_retirements(preview_repo, release_store):
    root, policy, git = preview_repo
    store, open_db = release_store
    _legacy_catalog(
        open_db,
        knowledge=[("entry-old-chunk", "entry"), ("retirement-a", "retired"), ("retirement-b", "retired")],
        plans=[("plan-old-chunk", PLAN), ("retirement-plan", "docs/plan/todo/retired.md")],
    )
    head = lambda: git("rev-parse", "HEAD")
    approved = dict(policy, approved_deletions={"knowledge": ["retirement-a"], "plans": ["retirement-plan"]})
    with pytest.raises(LegacyCoverageError) as blocked:
        store.require_first_release_coverage(build_release_candidate(root, head(), approved))
    assert (blocked.value.knowledge, blocked.value.plans) == (1, 0)
    approved["approved_deletions"]["knowledge"].append("retirement-b")
    active = publish_owner_head(
        store, root, approved, trusted_head=head, embed=lambda texts, **_: [[1.0, 2.0] for _ in texts],
    )
    assert active.active_release is not None
    assert store.pin("fixture").rows("plans")


def test_first_owner_release_rechecks_legacy_catalog_before_activation(preview_repo, release_store):
    store, open_db = release_store
    _legacy_catalog(open_db, knowledge=[("entry-old-chunk", "entry")], plans=[("plan-old-chunk", PLAN)])
    candidate, vectors = stage(preview_repo)
    checks = 0

    def head():
        nonlocal checks
        checks += 1
        if checks == 2:
            with open_db() as conn:
                conn.execute("INSERT INTO plan_embeddings (id, path) VALUES (?, ?)",
                             ["late-plan", "docs/plan/todo/late.md"])
                conn.commit()
        return candidate.manifest["commit"]

    with pytest.raises(LegacyCoverageError, match="1 legacy plan documents"):
        store.publish(candidate, vectors, expected=store.state("fixture"), trusted_head=head, is_ancestor=lambda *_: True)
    assert checks == 2 and store.state("fixture").active_release is None


def _seed_legacy_plan_vectors(open_db, candidate):
    with open_db() as conn:
        claim(conn, candidate.manifest["source"]["instance"])
        embedding_type = "JSON" if conn.dialect == "mysql" else "TEXT"
        conn.execute(
            "CREATE TABLE plan_embeddings (id VARCHAR(191) PRIMARY KEY, path VARCHAR(512), content TEXT, "
            f"content_hash CHAR(64), embedding {embedding_type}, embedding_model VARCHAR(191))"
        )
        conn.executemany(
            "INSERT INTO plan_embeddings (id, path, content, content_hash, embedding, embedding_model) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(row.id, row.path, row.content, row.content_hash, "[3.0, 4.0]", candidate.manifest["model"])
             for row in candidate.chunks["plans"]],
        )
        conn.commit()


def test_legacy_plan_reuse_keeps_unapproved_plan_text_out_of_provider_calls(preview_repo, release_store):
    root, policy, git = preview_repo
    store, open_db = release_store
    head = lambda: git("rev-parse", "HEAD")
    approved = {**policy, "embedding_approved_paths": [REFERENCE]}
    candidate = build_release_candidate(root, head(), approved)
    scope = candidate.manifest["permission_fingerprint"]
    _seed_legacy_plan_vectors(open_db, candidate)
    approved["legacy_plan_reuse_permission_fingerprint"] = scope
    provider_calls = []
    reports = []
    approved_texts = {row.content for row in candidate.chunks["knowledge"]}

    def embed(texts, model):
        assert model == candidate.manifest["model"]
        assert set(texts) <= approved_texts
        provider_calls.extend(texts)
        return [[1.0, 2.0] for _ in texts]

    active = publish_owner_head(store, root, approved, trusted_head=head, embed=embed, on_candidate=reports.append)
    assert active.active_release is not None
    assert set(provider_calls) == approved_texts
    assert reports[0]["legacy_plan_vectors_reused"] == len(candidate.chunks["plans"])
    assert reports[0]["layers"]["plans"]["missing"] == 0
    assert all(row.embedding == [3.0, 4.0] for row in store.pin("fixture").rows("plans"))


def test_legacy_plan_reuse_requires_matching_owner_scope_and_vector_metadata(preview_repo, release_store):
    root, policy, git = preview_repo
    store, open_db = release_store
    candidate = build_release_candidate(root, git("rev-parse", "HEAD"), policy)
    scope = candidate.manifest["permission_fingerprint"]
    with pytest.raises(CandidateError, match="confirmed Owner"):
        store.legacy_plan_vectors(candidate, reviewed_scope=scope)
    _seed_legacy_plan_vectors(open_db, candidate)
    with pytest.raises(CandidateError, match="different permission scope"):
        store.legacy_plan_vectors(candidate, reviewed_scope="unreviewed scope")
    first = candidate.chunks["plans"][0]
    assert first.id in store.legacy_plan_vectors(candidate, reviewed_scope=scope)
    with open_db() as conn:
        changes = (
            ("path", "docs/plan/other.md", first.path),
            ("content_hash", "0" * 64, first.content_hash),
            ("content", "Stale body", first.content),
            ("embedding_model", "different-model", candidate.manifest["model"]),
            ("embedding", "[0, 0]", "[3.0, 4.0]"),
        )
        for column, bad, original in changes:
            conn.execute(f"UPDATE plan_embeddings SET {column} = ? WHERE id = ?", [bad, first.id])
            conn.commit()
            assert first.id not in store.legacy_plan_vectors(candidate, reviewed_scope=scope)
            conn.execute(f"UPDATE plan_embeddings SET {column} = ? WHERE id = ?", [original, first.id])
            conn.commit()
    assert first.id in store.legacy_plan_vectors(candidate, reviewed_scope=scope)


def test_unapproved_uncached_rows_stop_the_entire_embedding_batch(preview_repo, release_store):
    root, policy, git = preview_repo
    store, open_db = release_store
    head = lambda: git("rev-parse", "HEAD")
    limited = {**policy, "embedding_approved_paths": [REFERENCE]}
    candidate = build_release_candidate(root, head(), limited)
    scope = candidate.manifest["permission_fingerprint"]
    _seed_legacy_plan_vectors(open_db, candidate)
    first = candidate.chunks["plans"][0]
    with open_db() as conn:
        conn.execute("UPDATE plan_embeddings SET embedding = NULL WHERE id = ?", [first.id])
        conn.commit()
    limited["legacy_plan_reuse_permission_fingerprint"] = scope
    with pytest.raises(EmbeddingApprovalError) as blocked:
        publish_owner_head(
            store, root, limited, trusted_head=head,
            embed=lambda *_args, **_kwargs: pytest.fail("The candidate with an unapproved row reached the provider"),
        )
    assert blocked.value.blocked == {"knowledge": 0, "plans": 1}
    assert store.state("fixture").active_release is None


def test_finite_json_vector_roundoff_is_accepted_while_corruption_is_rejected(preview_repo, release_store):
    root, policy, git = preview_repo
    store, _ = release_store
    component = 0.00038933753967285156
    assert _same_embedding([math.nextafter(component, 0.0), 1.0], [component, 1.0])
    assert not _same_embedding([component * 1.001, 1.0], [component, 1.0])
    assert not _same_embedding([float("nan"), 1.0], [component, 1.0])
    assert not _same_embedding([component], [component, 1.0])
    assert not _same_embedding(None, [component, 1.0])
    candidate = build_release_candidate(root, git("rev-parse", "HEAD"), policy)
    vectors = prepare_release_vectors(candidate, embed=lambda texts, **_: [[component, 1.0] for _ in texts])
    active = store.publish(candidate, vectors, expected=store.state("fixture"),
                           trusted_head=lambda: candidate.manifest["commit"], is_ancestor=lambda *_: True)
    assert active.active_release is not None


def test_federated_knowledge_and_plan_reads_share_the_request_release(preview_repo, release_store, monkeypatch):
    root, _, git = preview_repo
    store, _ = release_store
    first = publish(store, stage(preview_repo))
    write(root, REFERENCE, LONG_BODY + "\nnew release knowledge\n")
    write(root, PLAN, LONG_BODY + "\nnew release plan\n")
    git("add", REFERENCE, PLAN)
    git("commit", "-m", "Update both memory layers")
    staged = stage(preview_repo)
    published = Event()

    def embed(query, model):
        assert model == "fixture-model"
        return [1.0, 2.0]

    monkeypatch.setattr(retrieval, "embed_query", embed)
    catalog = StoreCatalog.from_dict({
        "version": 1,
        "entries": [{"id": name, "allowed_callers": ["domain"]} for name in ("kg", "plans")],
        "intent_routes": {"answer_question": {"standard": {"domain": ["kg", "plans"]}}},
    })

    def knowledge(_context):
        result = retrieval.search_kg("entry", top_k=10)
        publish(store, staged, expected=first)
        published.set()
        return result

    def plans(_context):
        assert published.wait(3)
        return [row for row, _ in search_plan_chunks_by_vector([1.0, 2.0])]

    with owner_release_request(store, "fixture"):
        result = map_stores(
            ["kg", "plans"], "entry", catalog=catalog, caller=Caller("domain"),
            searchers={"kg": knowledge, "plans": plans}, settings=RetrievalSettings(deadline_s=5),
        )
    assert not result["missing_layers"]
    for layer in ("kg", "plans"):
        items = result["results"][layer]["items"]
        assert items and all("new release" not in item["content"] for item in items)
    with owner_release_request(store, "fixture"):
        assert any("new release knowledge" in row["content"] for row in retrieval.search_kg("entry", top_k=10))
        assert any("new release plan" in row["content"] for row, _ in search_plan_chunks_by_vector([1.0, 2.0]))
        assert search_plan_chunks_by_vector([1.0, 2.0], model="different-model") == []
    assert current_owner_release() is None


def test_owner_search_preserves_permissions_and_never_falls_back_to_legacy_when_revoked(
    preview_repo, release_store, monkeypatch,
):
    store, _ = release_store
    staged = stage(preview_repo)
    publish(store, staged)
    monkeypatch.setattr(retrieval, "embed_query", lambda query, model: None)
    monkeypatch.setattr(retrieval, "connect", lambda: pytest.fail("Legacy KG should not be read"))
    with owner_release_request(store, "fixture"):
        hits = retrieval.search_kg("paragraph", max_visibility="internal_ops", node_ids={"entry"})
        assert hits and all(hit["node_id"] == "entry" and hit["search_mode"] == "keyword" for hit in hits)
        assert retrieval.search_kg("paragraph", max_visibility="public") == []
        assert retrieval.search_kg("paragraph", node_ids=set()) == []
        assert retrieval.search_kg("paragraph", lexical=False) == []

        store.revoke_scope("fixture", staged[0].manifest["permission_fingerprint"])
        assert retrieval.search_kg("paragraph") == []
        assert search_plan_chunks_by_vector([1.0, 2.0]) == []


def test_team_service_opt_in_pins_only_the_owner_reader(release_store, preview_repo):
    store, open_db = release_store
    first = publish(store, stage(preview_repo))
    observed = []

    class SharedNodes:
        def shared_with(self, instance):
            return {"entry"}

    def search_owner(query, **filters):
        pin = current_owner_release()
        observed.append((pin.state.active_release if pin else None, filters))
        return []

    tools = team_tools(
        TeamSettings(owner_instance="fixture"), connect=open_db, shares=SharedNodes(), embed_query=lambda _: None,
        owner_search=search_owner, owner_release_store=store,
    )
    search = next(tool.handler for tool in tools if tool.name == "kg/search")
    assert search({"query": "entry"}, Principal("fixture", "operator"))["view"] == "owner"
    assert search({"query": "entry"}, Principal("partner", "operator"))["view"] == "partner"
    assert observed[0][0] == first.active_release
    assert observed[1][0] is None and observed[1][1]["node_ids"] == {"entry"}

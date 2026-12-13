from __future__ import annotations

import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from agentloom_runtime.db import DatabaseSettings, connect
from agentloom_runtime.db.migrate import apply_migrations
from agentloom_runtime.kg.sync.rebuild import collect_candidate_chunks
from agentloom_runtime.memory.owner_publisher import publish_owner_head
from agentloom_runtime.memory.plan_sync import collect_plan_candidate
from agentloom_runtime.memory.release_preview import (
    build_release_candidate,
    main as preview_main,
    prepare_release_vectors,
    preview_release,
)
from agentloom_runtime.memory.release_validation import CandidateError, CandidateSources
from agentloom_runtime.memory.release_store import ReleaseConflict, ReleaseStore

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


@pytest.fixture
def release_store(tmp_path):
    settings = DatabaseSettings(driver="sqlite", path=str(tmp_path / "releases.db"))

    def open_db():
        return connect(settings=settings)

    with open_db() as conn:
        apply_migrations("owner", conn=conn)
    return ReleaseStore(open_db), open_db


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


def test_failed_database_write_and_incomplete_readback_keep_previous_release(preview_repo, release_store):
    store, open_db = release_store
    first = publish(store, stage(preview_repo))
    change_plan(preview_repo, "next version")
    staged = stage(preview_repo)
    with open_db() as conn:
        conn.execute(
            "CREATE TRIGGER fail_plan BEFORE INSERT ON owner_release_rows "
            "WHEN NEW.layer = 'plans' BEGIN SELECT RAISE(ABORT, 'injected plan write failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected plan write failure"):
        publish(store, staged, expected=first)
    assert store.state("fixture") == first

    with open_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM owner_releases").fetchone()[0] == 1
        conn.execute("DROP TRIGGER fail_plan")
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

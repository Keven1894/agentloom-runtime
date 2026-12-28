from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Barrier

import pytest

import agentloom_runtime
from agentloom_runtime.db import migrate
from agentloom_runtime.db.adapter import DatabaseSettings, connect, settings_from_url
from agentloom_runtime.kg.sync.rebuild import collect_candidate_chunks
from agentloom_runtime.memory.plan_sync import collect_plan_candidate
from agentloom_runtime.memory.release_preview import build_release_candidate, preview_release
from agentloom_runtime.memory.release_publisher import TrustedGitHead, publish_release
from agentloom_runtime.memory.release_store import ReleaseConflict, ReleaseStore
from agentloom_runtime.memory.release_validation import CandidateError, CandidateSources

GRAPH = "graphs/knowledge.json"
DOCUMENT = "docs/example.md"
PLAN = "docs/plan/todo/item.md"
TEXT = "# Example\n\n## First section\n" + "A synthetic paragraph. " * 370 + "\n\n## Final\nEnd marker.\n"


@pytest.fixture
def catalog(tmp_path):
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(tmp_path), "-c", "core.autocrlf=false", "-c", "user.name=Fixture", "-c", "user.email=fixture",
             "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", *args], text=True,
        ).strip()

    def write(path, content):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))  # write_text would turn \n into \r\n on Windows

    def commit(*paths):
        git("add", "--", *paths)
        git("commit", "-qm", "Update synthetic catalog")
        return git("rev-parse", "HEAD")

    def approved(*paths):
        return {name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest() for name in paths}

    graph = {"nodes": [{"id": "entry", "type": "document", "data": {"path": DOCUMENT}}]}
    git("init", "-q")
    write(GRAPH, json.dumps(graph))
    write(DOCUMENT, TEXT)
    write(PLAN, TEXT)
    first = commit(GRAPH, DOCUMENT, PLAN)
    policy = {"instance": "fixture", "repository": "example.invalid/catalog", "branch": "main",
              "permission_scope": "synthetic-owners", "embedding_model": "fixture-model",
              "embedding_dimensions": 2, "graphs": {"domain-knowledge": GRAPH}, "plans": [PLAN],
              "approved_source_hashes": approved(GRAPH, DOCUMENT, PLAN)}
    return tmp_path, policy, first, graph, write, commit, approved


def test_fixed_commit_preview_is_deterministic_and_excludes_unrelated_content(catalog):
    root, policy, first, _, write, commit, _ = catalog
    original, first_summary = preview_release(root, first, policy)
    write(DOCUMENT, "Uncommitted draft")
    write("other.md", "Unapproved content")
    second = commit("other.md")
    manifest, summary = preview_release(root, second, policy, original)
    assert preview_release(root, first, policy) == (original, first_summary)
    assert first != second and summary["content_fingerprint"] == first_summary["content_fingerprint"]
    assert manifest["rows"] == original["rows"]
    assert all(row["update"] == row["insert"] == row["delete"] == 0 for row in summary["rows"].values())
    exported = json.dumps([manifest, summary])
    assert "Uncommitted draft" not in exported and "Unapproved content" not in exported and "End marker" not in exported


def test_long_sources_keep_their_last_section_and_stable_base_id(catalog):
    root, policy, _, _, _, _, _ = catalog
    sources = CandidateSources(root, frozenset(policy["approved_source_hashes"]))
    knowledge = collect_candidate_chunks(sources, policy["graphs"])
    documents, plans = collect_plan_candidate(sources, policy["plans"])
    assert knowledge[0].id == "kg:domain:entry"
    assert plans[0].id == documents[0].id
    assert len(knowledge) > 1 and len(plans) > 1
    assert "End marker." in knowledge[-1].content and "End marker." in plans[-1].content


def test_changed_file_requires_a_renewed_source_hash(catalog):
    root, policy, first, _, write, commit, approved = catalog
    previous, _ = preview_release(root, first, policy)
    write(DOCUMENT, "Reviewed update. " * 1000)
    changed = commit(DOCUMENT)
    with pytest.raises(CandidateError, match="renewed content approval"):
        preview_release(root, changed, policy, previous)
    policy["approved_source_hashes"].update(approved(DOCUMENT))
    # This change can change chunk count. Explicitly approve the removed row IDs.
    policy["approved_deletions"] = {"knowledge": [row["id"] for row in previous["rows"]["knowledge"]]}
    policy["embedding_approved_paths"] = [DOCUMENT]
    _, summary = preview_release(root, changed, policy, previous)
    assert summary["rows"]["knowledge"]["update"] > 0
    assert summary["rows"]["knowledge"]["needs_approval"] == 0


def test_graph_only_changes_keep_content_reusable_and_validate_relationships(catalog):
    root, policy, first, graph, write, commit, approved = catalog
    previous, _ = preview_release(root, first, policy)
    graph["edges"] = [{"source": "entry", "target": "entry", "type": "related"}]
    write(GRAPH, json.dumps(graph))
    commit_id = commit(GRAPH)
    policy["approved_source_hashes"].update(approved(GRAPH))
    manifest, summary = preview_release(root, commit_id, policy, previous)
    assert manifest["rows"] == previous["rows"] and summary["graph_changed"]
    assert summary["rows"]["knowledge"]["reusable_if_valid"] == len(manifest["rows"]["knowledge"])
    graph["edges"][0]["target"] = "missing"
    write(GRAPH, json.dumps(graph))
    commit_id = commit(GRAPH)
    policy["approved_source_hashes"].update(approved(GRAPH))
    with pytest.raises(CandidateError, match="Unresolved relationship"):
        preview_release(root, commit_id, policy, previous)


@pytest.mark.parametrize("field,value", [
    ("schema_version", None), ("model", "previous-model"), ("dimensions", 3),
    ("permission_fingerprint", "different-scope"), ("chunk_version", "older-chunker"),
])
def test_missing_or_mismatched_vector_provenance_prevents_reuse(catalog, field, value):
    root, policy, first, *_ = catalog
    previous, initial = preview_release(root, first, policy)
    original = deepcopy(previous)
    previous[field] = value
    _, summary = preview_release(root, first, policy, previous)
    assert original["rows"] == previous["rows"]
    assert all(row["reusable_if_valid"] == 0 for row in summary["rows"].values())
    assert summary["rows"]["plans"]["needs_approval"] == initial["rows"]["plans"]["needs_approval"] > 0


def test_empty_embedding_approval_and_revoked_scope_remain_closed(catalog):
    root, policy, first, *_ = catalog
    manifest, summary = preview_release(root, first, policy)
    policy["embedding_approved_paths"] = []
    assert preview_release(root, first, policy) == (manifest, summary)
    policy["revoked_permission_fingerprints"] = [manifest["permission_fingerprint"]]
    with pytest.raises(CandidateError, match="scope is revoked"):
        preview_release(root, first, policy)


def test_previous_and_first_release_coverage_are_checked(catalog):
    root, policy, first, *_ = catalog
    previous, _ = preview_release(root, first, policy)
    policy["required_rows"] = {"plans": ["missing-first-release-row"]}
    with pytest.raises(CandidateError, match="Required plans coverage"):
        preview_release(root, first, policy)
    del policy["required_rows"]
    previous["rows"]["knowledge"].append({"id": "old", "path": DOCUMENT, "sha256": "a" * 64})
    with pytest.raises(CandidateError, match="Unapproved knowledge deletions"):
        preview_release(root, first, policy, previous)
    policy["approved_deletions"] = {"knowledge": ["old"]}
    assert preview_release(root, first, policy, previous)[1]["rows"]["knowledge"]["delete"] == 1


@pytest.mark.parametrize("condition", ["missing", "unapproved", "symlink", "duplicate", "empty"])
def test_catalog_refuses_invalid_sources_even_with_a_matching_policy(catalog, condition):
    root, policy, first, graph, write, commit, approved = catalog
    if condition == "unapproved":
        del policy["approved_source_hashes"][DOCUMENT]
        with pytest.raises(CandidateError, match="Source is not approved"):
            preview_release(root, first, policy)
        return
    if condition == "missing":
        (root / PLAN).unlink()
        next_commit = commit(PLAN)
        with pytest.raises(CandidateError, match="missing from the commit"):
            preview_release(root, next_commit, policy)
        return
    if condition == "symlink":
        (root / PLAN).unlink()
        try:
            (root / PLAN).symlink_to("../../example.md")
        except (OSError, NotImplementedError) as error:  # Windows needs Developer Mode or elevation
            pytest.skip(f"this system cannot create a symbolic link: {error}")
        policy["approved_source_hashes"][PLAN] = hashlib.sha256(b"../../example.md").hexdigest()
        next_commit = commit(PLAN)
        with pytest.raises(CandidateError, match="not a regular file"):
            preview_release(root, next_commit, policy)
        return
    graph["nodes"] = graph["nodes"] * 2 if condition == "duplicate" else []
    write(GRAPH, json.dumps(graph))
    next_commit = commit(GRAPH)
    policy["approved_source_hashes"].update(approved(GRAPH))
    with pytest.raises(CandidateError, match="Duplicate node ID|Empty knowledge candidate"):
        preview_release(root, next_commit, policy)


def test_cli_previews_without_worktree_configuration_or_database(catalog):
    root, policy, first, _, write, _, _ = catalog
    write(".agentloom/instance.json", "this is an invalid working-tree instance file")
    policy_file = root / "policy.json"
    policy_file.write_text(json.dumps(policy), encoding="utf-8")
    package_root = str(Path(agentloom_runtime.__file__).resolve().parents[1])
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("DATABASE_URL", "OPENAI_", "AGENTLOOM_"))}
    env.update(PYTHONPATH=package_root, AGENTLOOM_ENV_FILE=os.devnull, GIT_DIR=str(root / "missing.git"))
    response = subprocess.run(
        [sys.executable, "-m", "agentloom_runtime.memory.release_preview", "--repo", str(root),
         "--commit", first, "--policy", str(policy_file)],
        cwd=root, env=env, check=True, capture_output=True, text=True, timeout=10,
    )
    assert json.loads(response.stdout)["manifest"]["commit"] == first
    assert "End marker" not in response.stdout


# Release activation reads the full legacy catalog, so this database must be
# separate from the shared MySQL fixtures that populate it for index tests.
RELEASE_MYSQL_URL = os.environ.get("AGENTLOOM_TEST_RELEASE_MYSQL_URL")


@pytest.fixture(params=["sqlite", "mysql"] if RELEASE_MYSQL_URL else ["sqlite"])
def release_db(request, tmp_path):
    settings = (settings_from_url(RELEASE_MYSQL_URL) if request.param == "mysql"
                else DatabaseSettings(driver="sqlite", path=str(tmp_path / "release.db")))

    def open_db():
        return connect(settings=settings)

    with open_db() as conn:
        migrate.apply_migrations("owner", conn=conn)
        for table in ("owner_release_rows", "owner_releases", "owner_release_state", "owner_release_revocations"):
            conn.execute(f"DELETE FROM {table} WHERE instance_id = ?", ["fixture"])
        conn.commit()
    return open_db


def _publish(store, candidate, expected=None, **options):
    commit = candidate.manifest["commit"]
    return store.publish(candidate, expected=expected or store.state("fixture"),
                         trusted_head=options.pop("trusted_head", lambda source: commit),
                         is_ancestor=options.pop("is_ancestor", lambda a, b: True), **options)


def test_publish_preserves_pinned_catalog_and_never_restores_revoked_predecessor(catalog, release_db):
    repo, policy, first, graph, write, commit, approved = catalog
    store = ReleaseStore(release_db)
    original = build_release_candidate(repo, first, policy)
    initial = store.state("fixture")
    first_state = _publish(store, original, initial)
    pinned = store.pin("fixture")
    assert _publish(store, original, initial) == first_state
    assert pinned.rows("knowledge") and pinned.rows("plans") and pinned.rows("registry")
    assert all(row.embedding is None for row in pinned.rows("knowledge"))

    write("unrelated.md", "A change outside the release policy.")
    unchanged_commit = commit("unrelated.md")
    unchanged = build_release_candidate(repo, unchanged_commit, policy, pinned.manifest())
    advanced = _publish(store, unchanged, first_state)
    assert advanced.active_release == first_state.active_release
    assert advanced.last_checked_commit == unchanged_commit

    graph["edges"] = [{"source": "entry", "target": "entry", "type": "related"}]
    write(GRAPH, json.dumps(graph))
    next_commit = commit(GRAPH)
    policy["permission_scope"] = "updated-synthetic-scope"
    policy["approved_source_hashes"].update(approved(GRAPH))
    updated = build_release_candidate(repo, next_commit, policy, pinned.manifest())
    vectors = {layer: {chunk.id: [0.30000000000000004, 0.1] for chunk in chunks}
               for layer, chunks in updated.chunks.items()}
    active = _publish(store, updated, advanced, vectors=vectors)
    assert active.previous_release == first_state.active_release
    assert pinned.state.active_release != active.active_release
    assert "edges" not in pinned.rows("graph")[0].payload
    assert store.pin("fixture").rows("graph")[0].payload["edges"] == graph["edges"]
    assert store.pin("fixture").rows("knowledge")[0].embedding == pytest.approx([0.3, 0.1])

    store.revoke_scope("fixture", original.manifest["permission_fingerprint"])
    assert pinned.manifest() is None and pinned.rows("plans") == []
    assert store.rollback(active).active_release is None
    with pytest.raises(ReleaseConflict, match="revoked"):
        _publish(store, original)


def test_failed_stage_and_moved_head_leave_previous_release_active(catalog, release_db, monkeypatch):
    repo, policy, first, graph, write, commit, approved = catalog
    store = ReleaseStore(release_db)
    old = _publish(store, build_release_candidate(repo, first, policy))
    graph["edges"] = [{"source": "entry", "target": "entry", "type": "related"}]
    write(GRAPH, json.dumps(graph))
    next_commit = commit(GRAPH)
    policy["approved_source_hashes"].update(approved(GRAPH))
    candidate = build_release_candidate(repo, next_commit, policy, store.pin("fixture").manifest())

    def corrupt(conn, instance, release, manifest, rows):
        stage(conn, instance, release, manifest, rows)
        conn.execute("UPDATE owner_release_rows SET payload_json = ? WHERE instance_id = ? AND release_id = ?",
                     ["{}", instance, release])

    stage = store._stage
    with monkeypatch.context() as patch:
        patch.setattr(store, "_stage", corrupt)
        with pytest.raises(CandidateError, match="rows failed readback"):
            _publish(store, candidate, old)
    assert store.state("fixture") == old
    heads = iter([next_commit, first])
    with pytest.raises(ReleaseConflict, match="head changed"):
        _publish(store, candidate, old, trusted_head=lambda source: next(heads))
    assert store.pin("fixture").manifest()["commit"] == first
    new = _publish(store, candidate, old)
    assert new.active_release != old.active_release
    assert store.rollback(new).active_release == old.active_release


def test_revocation_between_staging_and_activation_prevents_pointer_switch(catalog, release_db, monkeypatch):
    repo, policy, first, *_ = catalog
    candidate = build_release_candidate(repo, first, policy)
    store = ReleaseStore(release_db)
    write = store._write
    revoked = False

    @contextmanager
    def revoke_after_stage():
        nonlocal revoked
        with write() as conn:
            yield conn
        if not revoked:
            revoked = True
            ReleaseStore(release_db).revoke_scope("fixture", candidate.manifest["permission_fingerprint"])

    monkeypatch.setattr(store, "_write", revoke_after_stage)
    with pytest.raises(ReleaseConflict, match="revoked"):
        _publish(store, candidate)
    assert revoked and store.pin("fixture").manifest() is None


def test_only_one_publisher_advances_the_same_expected_generation(catalog, release_db):
    repo, policy, first, _, _, _, _ = catalog
    store = ReleaseStore(release_db)
    expected = store.state("fixture")
    ready = Barrier(2)

    def publish(scope):
        candidate = build_release_candidate(repo, first, dict(policy, permission_scope=scope))
        ready.wait(timeout=10)
        return _publish(store, candidate, expected)

    with ThreadPoolExecutor(max_workers=2) as threads:
        jobs = [threads.submit(publish, scope) for scope in ("synthetic-a", "synthetic-b")]
        results = []
        for job in jobs:
            try:
                results.append(job.result(timeout=20))
            except ReleaseConflict:
                pass
    assert results == [store.state("fixture")]
    assert results[0].generation == 1


def test_release_reconciles_trusted_git_and_enforces_embedding_modes(catalog, release_db, tmp_path):
    repo, policy, first, _, write, commit, approved = catalog
    remote = tmp_path / "trusted.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)

    def move(ref):
        subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
                        "push", "-q", remote.as_uri(), f"+{ref}:refs/heads/main"], check=True)

    move(first)
    trusted = TrustedGitHead(policy["repository"], policy["branch"], remote.as_uri())
    store = ReleaseStore(release_db)
    sends, reports = [], []

    def provider(texts, *, model):
        sends.extend(texts)
        assert model == policy["embedding_model"]
        return [[1.0, 2.0] for _ in texts]

    initial = publish_release(store, repo, policy, trusted_head=trusted, embed=provider)
    assert publish_release(store, repo, policy, trusted_head=trusted) == initial
    assert sends == []
    with pytest.raises(CandidateError, match="without verified reuse"):
        publish_release(store, repo, policy, trusted_head=trusted, mode="reuse-only", embed=provider)
    policy["embedding_approved_paths"] = [DOCUMENT]
    with pytest.raises(CandidateError, match="without verified reuse"):
        publish_release(store, repo, policy, trusted_head=trusted, mode="scoped", embed=provider, report=reports.append)
    assert sends == [] and reports[-1]["blocked"] > 0
    assert store.state("fixture") == initial

    policy["embedding_approved_paths"] = [DOCUMENT, PLAN]
    with pytest.raises(CandidateError, match="incomplete"):
        publish_release(store, repo, policy, trusted_head=trusted, mode="scoped", embed=lambda texts, model: [])
    assert store.state("fixture") == initial
    state = publish_release(store, repo, policy, trusted_head=trusted, mode="scoped", embed=provider)
    calls = len(sends)
    assert calls > 0 and state.previous_release == initial.active_release
    assert publish_release(store, repo, policy, trusted_head=trusted, mode="reuse-only", embed=provider) == state
    assert len(sends) == calls
    assert "End marker" not in json.dumps(reports)

    # A notification was missed. Polling advances to the remote head without
    # re-embedding catalog rows when only an unrelated file changed.
    write("later.md", "Not part of the approved release.")
    later = commit("later.md")
    move(later)
    advanced = publish_release(store, repo, policy, trusted_head=trusted, mode="reuse-only")
    assert advanced.last_checked_commit == later and advanced.active_release == state.active_release
    assert len(sends) == calls
    move(first)
    with pytest.raises(ReleaseConflict, match="diverged"):
        publish_release(store, repo, policy, trusted_head=trusted, mode="scoped", embed=provider)
    assert store.state("fixture") == advanced and len(sends) == calls


def test_release_rechecks_scope_between_provider_batches(catalog, release_db, monkeypatch):
    from agentloom_runtime.memory import release_publisher

    repo, policy, first, *_ = catalog
    store = ReleaseStore(release_db)
    policy["embedding_approved_paths"] = [DOCUMENT, PLAN]
    scope = build_release_candidate(repo, first, policy).manifest["permission_fingerprint"]
    monkeypatch.setattr(release_publisher, "BATCH_SIZE", 1)
    sends = []

    def revoke(texts, *, model):
        sends.extend(texts)
        store.revoke_scope("fixture", scope)
        return [[1.0, 2.0] for _ in texts]

    with pytest.raises(ReleaseConflict, match="revoked"):
        publish_release(store, repo, policy, trusted_head=lambda source: first, mode="scoped", embed=revoke)
    assert len(sends) == 1
    assert store.pin("fixture").manifest() is None


def test_first_release_checks_legacy_coverage_before_provider_calls(catalog, release_db):
    repo, policy, first, *_ = catalog
    store = ReleaseStore(release_db)
    policy["embedding_approved_paths"] = [DOCUMENT, PLAN]
    with release_db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS knowledge_embeddings (id VARCHAR(64) PRIMARY KEY, node_id TEXT)")
        conn.execute("INSERT INTO knowledge_embeddings (id, node_id) VALUES (?, ?)", ["old-fixture", "old-entry"])
        conn.commit()
    try:
        with pytest.raises(CandidateError, match="omit legacy knowledge"):
            publish_release(store, repo, policy, trusted_head=lambda source: first, mode="scoped",
                            embed=lambda *args, **kwargs: pytest.fail("source text was sent before coverage validation"))
        assert store.state("fixture").active_release is None
    finally:
        with release_db() as conn:
            conn.execute("DELETE FROM knowledge_embeddings WHERE id = ?", ["old-fixture"])
            conn.commit()


def test_published_catalog_request_pins_knowledge_skills_plans_and_embeds_once(catalog, release_db):
    from agentloom_runtime.kg.team import TeamSettings
    from agentloom_runtime.service import MemoryTokenStore, ServicePolicy, ToolService
    from agentloom_runtime.service.team_tools import team_tools

    repo, policy, _, _, write, commit, approved = catalog
    skills = "graphs/skills.json"
    write(skills, json.dumps({"skills": [{"id": "method", "name": "Example method",
                                        "description": "A synthetic method with enough detail to search."}]}))
    first = commit(skills)
    policy["graphs"]["builder-skills"] = skills
    policy["approved_source_hashes"].update(approved(skills))
    store = ReleaseStore(release_db)
    first_candidate = build_release_candidate(repo, first, policy)
    def publish(candidate, **options):
        return _publish(store, candidate, **options)
    state = publish(first_candidate)
    token_store = MemoryTokenStore()
    principal = token_store.issue("fixture", "operator", "release-test", scopes={"kg:read"})[0]
    partner = token_store.issue("partner", "operator", "release-test", scopes={"kg:read"})[0]
    queries = []
    activate_during_query = None

    def embed(query, *, model):
        queries.append((query, model))
        if activate_during_query is not None:
            activate_during_query()
        return [1.0, 2.0]

    tools = team_tools(TeamSettings("fixture"), connect=release_db, owner_release_store=store,
                       release_query_embed=embed)
    service = ToolService(tools, ServicePolicy(mode="enforce", audience="release-test"), token_store)

    def run(token):
        return service.call_tool({"name": "memory/search_published", "arguments": {"query": "synthetic"}}, token)

    assert run(partner)["isError"]
    lexical = json.loads(run(principal)["content"][0]["text"])
    assert [bool(lexical[layer]) for layer in ("knowledge", "skills", "plans")] == [True, True, True]
    assert lexical["release"] == state.active_release and queries == []
    vectors = {layer: {row.id: [1.0, 2.0] for row in rows} for layer, rows in first_candidate.chunks.items()}
    vector_state = publish(first_candidate, vectors=vectors)

    write(PLAN, TEXT.replace("A synthetic paragraph.", "A different narrative."))
    latest = commit(PLAN)
    policy["approved_source_hashes"].update(approved(PLAN))
    updated = build_release_candidate(repo, latest, policy, store.pin("fixture").manifest())
    activate_during_query = lambda: publish(updated)
    prior = json.loads(run(principal)["content"][0]["text"])
    assert len(queries) == 1 and prior["release"] == vector_state.active_release
    assert all(prior[layer] for layer in ("knowledge", "skills", "plans"))
    assert all("different narrative" not in row["excerpt"] for row in prior["plans"])
    assert store.state("fixture").active_release != vector_state.active_release


def test_legacy_writes_stay_fenced_after_rollback(catalog, release_db, tmp_path):
    from agentloom_runtime.db import dialect
    from agentloom_runtime.kg.store_owner import StoreOwnedByAnotherInstance
    from agentloom_runtime.kg.sync import rebuild as kg_rebuild
    from agentloom_runtime.memory.plan_sync import PlanLayout, sync_plans

    repo, policy, first, *_ = catalog
    store = ReleaseStore(release_db)
    state = _publish(store, build_release_candidate(repo, first, policy))
    store.rollback(state)
    with release_db() as conn:
        with pytest.raises(StoreOwnedByAnotherInstance, match="published catalog"):
            kg_rebuild.apply_diff(conn, kg_rebuild.DiffReport(), {}, {})
        with pytest.raises(StoreOwnedByAnotherInstance, match="published catalog"):
            sync_plans(conn, PlanLayout(repo_root=repo), model="fixture-embed", commit=True, reset=True,
                       mysql=dialect.of(conn) == dialect.MYSQL)
        with pytest.raises(StoreOwnedByAnotherInstance, match="published catalog"):
            sync_plans(conn, PlanLayout(repo_root=repo), model="fixture-embed", registry=True)
    assert store.state("fixture").active_release is None


def _unversioned(manifest):
    """A manifest as written before schema_version and the embedding policy fingerprint were recorded."""
    legacy = deepcopy(manifest)
    legacy.pop("schema_version")
    legacy.pop("embedding_policy_fingerprint")
    return legacy


def test_manifests_written_before_schema_version_keep_vectors_reusable(catalog):
    root, policy, first, *_ = catalog
    previous, _ = preview_release(root, first, policy)
    _, summary = preview_release(root, first, policy, _unversioned(previous))
    assert all(row["reusable_if_valid"] == len(previous["rows"][layer]) for layer, row in summary["rows"].items())

    unknown = _unversioned(previous)
    unknown["extra"] = True
    _, summary = preview_release(root, first, policy, unknown)
    assert all(row["reusable_if_valid"] == 0 for row in summary["rows"].values())
    unknown = _unversioned(previous)
    unknown["rows"]["plans"][0]["note"] = "unexpected"
    _, summary = preview_release(root, first, policy, unknown)
    assert all(row["reusable_if_valid"] == 0 for row in summary["rows"].values())


def test_publisher_reuses_vectors_of_a_release_written_before_schema_version(catalog, release_db):
    repo, policy, first, _, write, commit, approved = catalog
    policy["embedding_approved_paths"] = [DOCUMENT, PLAN]
    store = ReleaseStore(release_db)
    sends, reports = [], []

    def provider(texts, *, model):
        sends.extend(texts)
        return [[1.0, 2.0] for _ in texts]

    initial = publish_release(store, repo, policy, trusted_head=lambda source: first, mode="scoped", embed=provider)
    total = len(sends)
    with release_db() as conn:
        row = conn.execute("SELECT manifest_json FROM owner_releases WHERE instance_id = ? AND release_id = ?",
                           ["fixture", initial.active_release]).fetchone()
        stored = json.loads(row["manifest_json"])
        stored.pop("embedding_mode", None)
        conn.execute("UPDATE owner_releases SET manifest_json = ? WHERE instance_id = ? AND release_id = ?",
                     [json.dumps(_unversioned(stored)), "fixture", initial.active_release])
        conn.commit()

    write(PLAN, TEXT + "\n## Added later\nOne new section.\n")
    second = commit(PLAN)
    policy["approved_source_hashes"].update(approved(PLAN))
    state = publish_release(store, repo, policy, trusted_head=lambda source: second, mode="scoped", embed=provider,
                            report=reports.append)
    assert state.previous_release == initial.active_release
    assert reports[-1]["reused"] > 0 and reports[-1]["missing"] == len(sends) - total < total
    assert any("One new section" in text for text in sends[total:])


def test_conflicts_say_whether_a_retry_can_succeed(catalog, release_db):
    root, policy, first, *_ = catalog
    store = ReleaseStore(release_db)
    candidate = build_release_candidate(root, first, policy)
    vectors = {layer: {chunk.id: [1.0, 2.0] for chunk in candidate.chunks[layer]} for layer in ("knowledge", "plans")}
    with pytest.raises(ReleaseConflict) as moved:
        _publish(store, candidate, vectors=vectors, trusted_head=lambda source: "0" * 40)
    assert moved.value.retryable is True
    _publish(store, candidate, vectors=vectors)
    later = store.state("fixture")
    diverged_candidate = build_release_candidate(root, first, policy)
    diverged_candidate.manifest["commit"] = "1" * 40
    with pytest.raises(ReleaseConflict, match="diverged") as diverged:
        _publish(store, diverged_candidate, expected=later, vectors=vectors,
                 trusted_head=lambda source: "1" * 40, is_ancestor=lambda a, b: False)
    assert diverged.value.retryable is False
    store.revoke_scope("fixture", candidate.manifest["permission_fingerprint"])
    with pytest.raises(ReleaseConflict, match="revoked") as revoked:
        store.require_publishable(candidate, store.state("fixture"))
    assert revoked.value.retryable is False


def test_a_released_document_is_read_whole_by_its_owner_and_its_readers(catalog, release_db):
    from types import SimpleNamespace

    from agentloom_runtime.db.migrate import apply_migrations
    from agentloom_runtime.kg.spaces import TABLES, Spaces
    from agentloom_runtime.kg.team import TeamSettings
    from agentloom_runtime.memory.partition import set_partition_resolver
    from agentloom_runtime.service.team_tools import team_tools

    repo, policy, first, *_ = catalog
    store = ReleaseStore(release_db)
    candidate = build_release_candidate(repo, first, policy)
    state = _publish(store, candidate, vectors={layer: {chunk.id: [1.0, 2.0] for chunk in candidate.chunks[layer]}
                                                for layer in ("knowledge", "plans")})
    with release_db() as conn:
        apply_migrations("team", conn=conn)
        for table in TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.commit()
    rules = Spaces(release_db, team=lambda: ("fixture", "partner"))
    tools = {t.name: t for t in team_tools(TeamSettings("fixture"), connect=release_db, owner_release_store=store, spaces=rules,
                                           embed_query=lambda text: [1.0, 2.0])}

    def read(who, **args):
        return tools["kg/read"].handler(args, SimpleNamespace(agent=who))

    knowledge = next(iter(store.pin("fixture").rows("knowledge"))).payload["node_id"]
    whole = (repo / PLAN).read_text()
    mine = read("fixture", item=PLAN, kind="plan_doc")
    assert mine["success"] and "".join(whole.split()).endswith("".join(mine["text"].split())[-200:]) and "End marker" in mine["text"]
    assert read("fixture", item=knowledge)["success"]
    assert read("partner", item=PLAN, kind="plan_doc")["code"] == read("partner", item=knowledge)["code"] == "not_found"

    rules.assign("fixture", [PLAN], "person:partner", kind="plan_doc", confirm=True)
    rules.assign("fixture", [knowledge], "person:partner", confirm=True)
    assert read("partner", item=PLAN, kind="plan_doc")["text"] == mine["text"]
    hits = tools["kg/search"].handler({"query": "synthetic", "min_score": 0.01}, SimpleNamespace(agent="partner"))["results"]
    assert hits and {(h["node_id"], h["kind"], h["whole"]) for h in hits} == {(PLAN, "plan_doc", False)}, "a document in parts"
    assert read("partner", item=knowledge)["code"] == "not_found", "not classified: above what partners may read"
    set_partition_resolver(lambda *a, **k: (None, "public"))
    try:
        assert read("partner", item=knowledge)["success"]
    finally:
        set_partition_resolver(None)
    store.rollback(state)
    assert read("fixture", item=knowledge)["code"] == read("partner", item=PLAN, kind="plan_doc")["code"] == "not_found"

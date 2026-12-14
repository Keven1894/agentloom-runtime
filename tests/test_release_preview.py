from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

import agentloom_runtime
from agentloom_runtime.kg.sync.rebuild import collect_candidate_chunks
from agentloom_runtime.memory.plan_sync import collect_plan_candidate
from agentloom_runtime.memory.release_preview import preview_release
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

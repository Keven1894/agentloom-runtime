from __future__ import annotations

import json
import subprocess

import pytest

from agentloom_runtime.kg.sync.rebuild import collect_candidate_chunks
from agentloom_runtime.memory.plan_sync import collect_plan_candidate
from agentloom_runtime.memory.release_preview import (
    build_release_candidate,
    main as preview_main,
    prepare_release_vectors,
    preview_release,
)
from agentloom_runtime.memory.release_validation import CandidateError, CandidateSources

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

"""The instance manifest (.agentloom/instance.json): root discovery and KG file names."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentloom_runtime.kg import paths
from agentloom_runtime.kg.sync import graph_sync, rebuild
from agentloom_runtime.quality.schema_validate import default_schema_targets


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("AGENTLOOM_REPO_ROOT", "AGENTLOOM_KG_DIR"):
        monkeypatch.delenv(name, raising=False)


def _write_manifest(root: Path, body: dict) -> Path:
    path = root / ".agentloom" / "instance.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_without_a_manifest_the_legacy_names_are_kept(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert paths.load_manifest() is None
    assert paths.kg_files() == paths.LEGACY_KG_FILES
    assert paths.get_repo_root() == tmp_path.resolve()
    assert "domain-knowledge" not in paths.kg_files(), "legacy mode must not add graphs"


def test_root_is_found_by_walking_up_from_the_current_directory(tmp_path, monkeypatch):
    _write_manifest(tmp_path, {"schema_version": 1})
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert paths.get_repo_root() == tmp_path.resolve()
    assert paths.get_kg_dir() == tmp_path.resolve() / "agents" / "knowledge-graphs"


def test_repo_root_variable_wins(tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_manifest(tmp_path, {"schema_version": 1})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTLOOM_REPO_ROOT", str(elsewhere))
    assert paths.get_repo_root() == elsewhere.resolve()
    assert paths.load_manifest() is None, "the variable's root has no manifest"


def test_manifest_gives_canonical_names_with_overrides_and_absent_graphs(tmp_path, monkeypatch):
    _write_manifest(tmp_path, {
        "schema_version": 1,
        "kg": {"dir": "graphs", "files": {
            "domain-behaviors": "domain-behaviors.json",
            "domain-docs": "domain-docs-graph.json",
            "domain-knowledge": None,
        }},
    })
    monkeypatch.chdir(tmp_path)
    files = paths.kg_files()
    assert files["builder-skills"] == "builder-skills-graph.json"
    assert files["domain-behaviors"] == "domain-behaviors.json"
    assert files["domain-docs"] == "domain-docs-graph.json"
    assert files["domain-knowledge"] is None
    assert paths.get_kg_dir() == (tmp_path / "graphs").resolve()
    assert paths.kg_file("domain-knowledge") is None
    names = [t.name for t in default_schema_targets()]
    assert "domain-knowledge" not in names and "domain-docs" in names


@pytest.mark.parametrize("body, message", [
    ({"schema_version": 2}, "schema_version"),
    ({}, "schema_version"),
    ({"schema_version": 1, "kg": []}, "'kg' must be an object"),
    ({"schema_version": 1, "kg": {"files": {"domain-skills": 3}}}, "kg.files"),
    ({"schema_version": 1, "kg": {"dir": 5}}, "kg.dir"),
])
def test_an_unusable_manifest_is_refused_with_a_reason(tmp_path, monkeypatch, body, message):
    _write_manifest(tmp_path, body)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(paths.ManifestError, match=message):
        paths.kg_files()


def test_broken_json_is_refused(tmp_path, monkeypatch):
    path = tmp_path / ".agentloom" / "instance.json"
    path.parent.mkdir()
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(paths.ManifestError, match="not readable JSON"):
        paths.load_manifest()


def _agentloom_layout(root: Path) -> Path:
    """A minimal instance in AgentLoom's canonical layout with one domain-knowledge node."""
    kg = root / "agents" / "knowledge-graphs"
    kg.mkdir(parents=True)
    node = {"id": "knowledge:domain:flood-model", "type": "concept",
            "data": {"label": "Flood model", "description": "How the compound-flood model is calibrated " * 3}}
    (kg / "domain-knowledge-graph.json").write_text(
        json.dumps({"graphType": "knowledge", "nodes": [node]}), encoding="utf-8")
    _write_manifest(root, {"schema_version": 1})
    return kg


def test_an_agentloom_layout_instance_syncs_its_domain_knowledge(tmp_path, monkeypatch):
    kg = _agentloom_layout(tmp_path)
    monkeypatch.chdir(tmp_path)

    extractors = rebuild.resolve_extractors()
    assert extractors["domain-knowledge"][0] == "domain-knowledge-graph.json"
    assert extractors["domain-behaviors"][0] == "domain-behaviors-graph.json"
    assert "domain-docs" not in extractors, "not declared, not in the canonical layout"

    chunks = rebuild.extract_domain_knowledge(kg / "domain-knowledge-graph.json")
    assert [c.id for c in chunks] == ["kg:domain:knowledge:domain:flood-model"]

    monkeypatch.setattr(graph_sync, "KG_DIR", kg)
    nodes, _ = graph_sync.collect_graph_from_json()
    assert [(n.node_id, n.graph) for n in nodes] == [("knowledge:domain:flood-model", "domain")]


def test_builder_knowledge_ids_are_unchanged(tmp_path):
    path = tmp_path / "builder-knowledge-graph.json"
    node = {"id": "concept-x", "data": {"label": "X", "description": "A builder concept " * 5}}
    path.write_text(json.dumps({"nodes": [node]}), encoding="utf-8")
    assert [c.id for c in rebuild.extract_builder_knowledge(path)] == ["kg:builder:concept-x"]

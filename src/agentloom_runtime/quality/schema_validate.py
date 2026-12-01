"""JSON Schema validation for AgentLoom knowledge graph files."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import jsonschema

from agentloom_runtime.kg.paths import get_kg_dir, kg_files

SCHEMAS_DIR = Path(__file__).resolve().parent / "schemas"


@dataclass
class SchemaTarget:
    name: str
    kg_file: Path
    schema_file: Path


#: Logical graph -> JSON Schema. Graphs the instance does not have are skipped.
GRAPH_SCHEMAS: dict[str, str] = {
    "builder-skills": "skills-graph.schema.json",
    "builder-knowledge": "knowledge-graph.schema.json",
    "builder-behaviors": "behaviors-graph.schema.json",
    "domain-skills": "skills-graph.schema.json",
    "domain-behaviors": "behaviors-graph.schema.json",
    "domain-docs": "knowledge-graph.schema.json",
    "domain-knowledge": "knowledge-graph.schema.json",
    "master": "master-graph.schema.json",
}


def default_schema_targets(kg_dir: Path | None = None) -> list[SchemaTarget]:
    """One target per graph this instance has (file names from the instance manifest)."""
    kg_dir = kg_dir or get_kg_dir()
    files = kg_files()
    return [
        SchemaTarget(name, kg_dir / files[name], SCHEMAS_DIR / schema)
        for name, schema in GRAPH_SCHEMAS.items()
        if files.get(name)
    ]


def validate_kg_schema(target: SchemaTarget) -> tuple[bool, list[str]]:
    if not target.kg_file.is_file():
        return False, [f"KG file missing: {target.kg_file}"]
    if not target.schema_file.is_file():
        return False, [f"Schema file missing: {target.schema_file}"]
    try:
        kg = json.loads(target.kg_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return False, [f"JSON parse error: {exc}"]
    try:
        schema = json.loads(target.schema_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return False, [f"Schema parse error: {exc}"]

    validator = jsonschema.Draft7Validator(schema)
    errors = sorted(validator.iter_errors(kg), key=lambda item: item.path)
    if not errors:
        return True, []
    messages: list[str] = []
    for err in errors:
        path = "/".join(str(part) for part in err.path) or "(root)"
        messages.append(f"  at {path}: {err.message}")
    return False, messages


def validate_all_schemas(
    *,
    only: list[str] | None = None,
    kg_dir: Path | None = None,
) -> tuple[int, int, dict[str, list[str]]]:
    """Return (passed_count, failed_count, failures_by_target)."""
    targets = default_schema_targets(kg_dir)
    if only:
        allowed = set(only)
        targets = [target for target in targets if target.name in allowed]

    failures: dict[str, list[str]] = {}
    passed = 0
    for target in targets:
        ok, messages = validate_kg_schema(target)
        if ok:
            passed += 1
        else:
            failures[target.name] = messages
    return passed, len(failures), failures

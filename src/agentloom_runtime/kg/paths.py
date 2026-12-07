"""Where an instance's knowledge graphs live, and what their files are called.

An instance may describe itself in ``.agentloom/instance.json`` (the instance
manifest, written by ``agentloom adopt`` / ``agentloom init``). The manifest is
the one place both AgentLoom and this runtime read their coordinates from.

Resolution order
----------------
Instance root:
    1. ``$AGENTLOOM_REPO_ROOT``
    2. walk up from the current directory to the first ``.agentloom/instance.json``
    3. the current directory (behaviour before the manifest existed)

Knowledge-graph directory:
    1. ``$AGENTLOOM_KG_DIR``
    2. the manifest's ``kg.dir`` (relative to the instance root)
    3. ``<root>/agents/knowledge-graphs``

Knowledge-graph file names (``kg_files()``):
    * **with a manifest**: AgentLoom's canonical names, overridden entry by entry by
      ``kg.files``; a ``null`` value means "this instance has no such graph".
    * **without a manifest**: the names this runtime has always read
      (``domain-behaviors.json``, ``domain-docs-graph.json``), so nothing changes
      for an instance that has not adopted the manifest yet.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

MANIFEST_RELPATH = Path(".agentloom") / "instance.json"
SUPPORTED_SCHEMA_VERSIONS = {1}

#: AgentLoom's canonical layout; ``agentloom init`` writes these names.
CANONICAL_KG_FILES: dict[str, str] = {
    "builder-skills": "builder-skills-graph.json",
    "builder-knowledge": "builder-knowledge-graph.json",
    "builder-behaviors": "builder-behaviors-graph.json",
    "domain-skills": "domain-skills-graph.json",
    "domain-knowledge": "domain-knowledge-graph.json",
    "domain-behaviors": "domain-behaviors-graph.json",
    "master": "master-graph.json",
}

#: What this runtime read before the manifest (an instance without one keeps it).
LEGACY_KG_FILES: dict[str, str] = {
    "builder-skills": "builder-skills-graph.json",
    "builder-knowledge": "builder-knowledge-graph.json",
    "builder-behaviors": "builder-behaviors-graph.json",
    "domain-skills": "domain-skills-graph.json",
    "domain-behaviors": "domain-behaviors.json",
    "domain-docs": "domain-docs-graph.json",
    "master": "master-graph.json",
}


class ManifestError(ValueError):
    """The instance manifest exists but cannot be used."""


def find_manifest(start: Optional[Path] = None) -> Optional[Path]:
    """Return the first ``.agentloom/instance.json`` at or above ``start`` (default: cwd)."""
    here = (start or Path.cwd()).resolve()
    for candidate in (here, *here.parents):
        path = candidate / MANIFEST_RELPATH
        if path.is_file():
            return path
    return None


def _manifest_path() -> Optional[Path]:
    override = os.environ.get("AGENTLOOM_REPO_ROOT", "").strip()
    if override:
        path = Path(override).resolve() / MANIFEST_RELPATH
        return path if path.is_file() else None
    return find_manifest()


def load_manifest(path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Read and check the fields this runtime uses. ``None`` when there is no manifest."""
    path = path or _manifest_path()
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManifestError(f"{path}: not readable JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"{path}: must be a JSON object")
    version = data.get("schema_version")
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        raise ManifestError(
            f"{path}: schema_version {version!r} is not supported "
            f"(this runtime reads {sorted(SUPPORTED_SCHEMA_VERSIONS)})"
        )
    kg = data.get("kg", {})
    if not isinstance(kg, dict):
        raise ManifestError(f"{path}: 'kg' must be an object")
    files = kg.get("files", {})
    if not isinstance(files, dict) or not all(
        isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in files.items()
    ):
        raise ManifestError(f"{path}: 'kg.files' must map graph names to a file name or null")
    if "dir" in kg and not isinstance(kg["dir"], str):
        raise ManifestError(f"{path}: 'kg.dir' must be a string")
    return data


def get_repo_root() -> Path:
    override = os.environ.get("AGENTLOOM_REPO_ROOT", "").strip()
    if override:
        return Path(override).resolve()
    manifest = find_manifest()
    if manifest is not None:
        return manifest.parent.parent
    return Path.cwd().resolve()


def get_kg_dir() -> Path:
    override = os.environ.get("AGENTLOOM_KG_DIR", "").strip()
    if override:
        return Path(override).resolve()
    manifest = load_manifest()
    if manifest is not None and manifest.get("kg", {}).get("dir"):
        return (get_repo_root() / manifest["kg"]["dir"]).resolve()
    return get_repo_root() / "agents" / "knowledge-graphs"


def kg_files() -> dict[str, Optional[str]]:
    """Logical graph name → file name in the KG directory (``None``: the instance has none)."""
    manifest = load_manifest()
    if manifest is None:
        return dict(LEGACY_KG_FILES)
    files: dict[str, Optional[str]] = dict(CANONICAL_KG_FILES)
    files.update(manifest.get("kg", {}).get("files", {}))
    return files


def kg_file(name: str) -> Optional[Path]:
    """Path of one logical graph, or ``None`` when this instance does not have it."""
    fname = kg_files().get(name)
    return get_kg_dir() / fname if fname else None


def get_instance_id() -> Optional[str]:
    """This instance's id: ``$AGENTLOOM_INSTANCE_ID``, else the manifest's ``instance.id``, else ``None``."""
    override = os.environ.get("AGENTLOOM_INSTANCE_ID", "").strip()
    if override:
        return override
    manifest = load_manifest()
    if manifest is None:
        return None
    instance = manifest.get("instance")
    value = instance.get("id") if isinstance(instance, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def framework_managed_paths() -> set[str]:
    """Repository-relative paths the manifest records as framework-managed (templates and packs)."""
    manifest = load_manifest()
    if manifest is None:
        return set()
    files = manifest.get("managed_files") or {}
    if not isinstance(files, dict):
        return set()
    return {
        path.replace("\\", "/")
        for path, record in files.items()
        if isinstance(record, dict) and record.get("owner") == "framework"
    }


def get_sync_report_path() -> Path:
    override = os.environ.get("AGENTLOOM_KG_SYNC_REPORT", "").strip()
    if override:
        return Path(override).resolve()
    return get_repo_root() / ".agentloom" / "kg_sync" / "last_run.json"

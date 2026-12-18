"""Build a content-free release manifest from a local, immutable Git commit."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from agentloom_runtime.kg.sync.rebuild import Chunk, collect_candidate_chunks
from agentloom_runtime.memory.plan_sync import PlanChunk, collect_plan_candidate
from agentloom_runtime.memory.release_validation import CandidateError, CandidateSources, release_digest

MANIFEST_VERSION = 1
CHUNK_VERSION = "section-markdown-v1"
LAYERS = ("knowledge", "plans")
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
VECTOR_IDENTITY = ("model", "dimensions", "chunk_version", "permission_fingerprint")
_UNVERSIONED_FIELDS = ("source", "commit", "model", "dimensions", "chunk_version", "permission_fingerprint",
                       "approved_source_fingerprint", "graph_fingerprint", "registry_fingerprint", "rows")
NODE_ARRAYS = {
    "builder-knowledge": ("nodes",),
    "domain-knowledge": ("nodes",),
    "builder-skills": ("skills", "nodes"),
    "domain-skills": ("skills",),
    "builder-behaviors": ("behaviors", "nodes"),
    "domain-behaviors": ("behaviors",),
    "domain-docs": ("documents",),
}


@dataclass(frozen=True)
class ReleaseCandidate:
    manifest: dict[str, Any]
    summary: dict[str, Any]
    chunks: dict[str, list[Chunk | PlanChunk]]
    documents: list[PlanChunk]
    graphs: dict[str, Any]
    approved_deletions: dict[str, list[str]]
    embedding_approved_paths: frozenset[str]


def _git(repo: Path, command: str, *args: str) -> bytes:
    # Disable lazy fetch when a partial clone lacks an approved object. Also
    # deny Git transports so older installations cannot fetch implicitly.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0")
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), command, *args],
            env=env, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise CandidateError(f"Unable to read the local Git tree with {command}") from None
    if result.returncode:
        raise CandidateError(f"Unable to read the local Git tree with {command}")
    return result.stdout


def _relative_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (path.is_absolute() or not path.parts or ".." in path.parts or path.as_posix() != name
            or "\\" in name or any(ord(char) < 32 for char in name)):
        raise CandidateError("Source paths must be canonical relative paths")
    return path


def _stage_commit(repo: Path, commit: str, sources: CandidateSources, hashes: dict[str, str]) -> None:
    if not isinstance(commit, str) or not COMMIT_ID.fullmatch(commit):
        raise CandidateError("A full commit ID is required")
    if _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip() != commit.encode("ascii"):
        raise CandidateError("Source ID does not identify a commit")
    for name, digest in sorted(hashes.items()):
        path = _relative_path(name)
        record = _git(repo, "ls-tree", "--full-tree", "-z", commit, "--", f":(top,literal){name}")
        metadata, separator, found = record.removesuffix(b"\0").partition(b"\t")
        if not separator or found != name.encode("utf-8"):
            raise CandidateError(f"Approved source is missing from the commit: {name}")
        mode, kind, object_id = metadata.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise CandidateError(f"Approved source is not a regular file: {name}")
        content = _git(repo, "cat-file", "blob", object_id.decode("ascii"))
        if hashlib.sha256(content).hexdigest() != digest:
            raise CandidateError(f"Source needs renewed content approval: {name}")
        target = sources.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _as_paths(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise CandidateError(f"{name} must contain strings")
    if len(value) != len(set(value)):
        raise CandidateError(f"{name} contains duplicate entries")
    return value


def _layer_ids(value: Any, name: str) -> dict[str, list[str]]:
    if not isinstance(value, dict) or set(value) - set(LAYERS):
        raise CandidateError(f"{name} must be keyed by knowledge or plans")
    return {layer: _as_paths(value.get(layer, []), name) for layer in LAYERS}


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        raise CandidateError(f"Invalid JSON object: {path.name}") from None
    if not isinstance(value, dict):
        raise CandidateError(f"Expected JSON object: {path.name}")
    return value


def _read_items(document: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = document.get(key, [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise CandidateError(f"Invalid graph array: {key}")
    return rows


def _validated_graphs(sources: CandidateSources, graphs: dict[str, str],
                      relationships: list[str]) -> dict[str, Any]:
    document_paths = set(graphs.values()) | set(relationships)
    documents = {name: _read_object(sources.require(name)) for name in sorted(document_paths)}
    ids: set[str] = set()
    for logical, name in sorted(graphs.items()):
        for key in NODE_ARRAYS[logical]:
            rows = _read_items(documents[name], key)
            if not rows:
                continue
            for row in rows:
                node_id = row.get("id")
                if not isinstance(node_id, str) or not node_id.strip():
                    raise CandidateError(f"Missing node ID in {name}")
                if node_id in ids:
                    raise CandidateError(f"Duplicate node ID: {node_id}")
                ids.add(node_id)
            break
    for name, document in documents.items():
        for edge in _read_items(document, "edges"):
            start = edge.get("from") or edge.get("src_id") or edge.get("source")
            end = edge.get("to") or edge.get("dst_id") or edge.get("target")
            if any(not isinstance(item, str) or item not in ids for item in (start, end)):
                raise CandidateError(f"Unresolved relationship endpoint in {name}")
    return documents


def _previous_rows(previous: dict[str, Any], layer: str) -> dict[str, dict[str, str]]:
    layers = previous.get("rows")
    if not isinstance(layers, dict) or not isinstance(layers.get(layer), list):
        raise CandidateError(f"Previous manifest has no {layer} inventory")
    rows = {}
    for row in layers[layer]:
        if (not isinstance(row, dict) or any(not isinstance(row.get(key), str) or not row[key]
                                              for key in ("id", "path", "sha256"))
                or not SHA256.fullmatch(row["sha256"])):
            raise CandidateError(f"Invalid previous {layer} row")
        if row["id"] in rows:
            raise CandidateError(f"Duplicate previous {layer} ID: {row['id']}")
        rows[row["id"]] = row
    return rows


def _compare(rows: list[dict[str, str]], previous: dict[str, dict[str, str]], *,
             reuse_allowed: bool, embedding_paths: set[str]) -> dict[str, int]:
    current = {row["id"]: row for row in rows}
    common = current.keys() & previous.keys()
    unchanged = sum(current[key] == previous[key] for key in common)
    # Only rows with the same source identity and vector provenance can be
    # reuse candidates. Preview never loads or verifies stored vector values.
    reusable = {key for key in common if reuse_allowed and current[key] == previous[key]}
    missing = current.keys() - reusable
    return {"insert": len(current.keys() - previous.keys()), "update": len(common) - unchanged,
            "delete": len(previous.keys() - current.keys()), "unchanged": unchanged,
            "reusable_if_valid": len(reusable), "missing_from_prior_manifest": len(missing),
            "needs_approval": sum(current[key]["path"] not in embedding_paths for key in missing),
            "needs_approval_if_reuse_fails": sum(current[key]["path"] not in embedding_paths for key in reusable)}


def build_release_candidate(repo: Path, commit: str, policy: dict[str, Any],
                            previous: dict[str, Any] | None = None) -> ReleaseCandidate:
    """Rebuild approved rows from the same fixed source as the preview."""
    if not isinstance(policy, dict):
        raise CandidateError("Release policy must be an object")
    source = {key: policy.get(key) for key in ("instance", "repository", "branch")}
    permission = policy.get("permission_scope")
    model, dimensions = policy.get("embedding_model"), policy.get("embedding_dimensions")
    if any(not isinstance(value, str) or not value.strip() for value in (*source.values(), permission, model)):
        raise CandidateError("Release identity, permission scope and embedding model are required")
    if type(dimensions) is not int or dimensions <= 0:
        raise CandidateError("A positive embedding dimension is required")
    scope = release_digest({"source": source, "permission_scope": permission})
    if scope in _as_paths(policy.get("revoked_permission_fingerprints", []), "revoked_permission_fingerprints"):
        raise CandidateError("Release permission scope is revoked")

    hashes = policy.get("approved_source_hashes")
    if not isinstance(hashes, dict) or not hashes or any(
        not isinstance(name, str) or not isinstance(digest, str) or not SHA256.fullmatch(digest)
        for name, digest in hashes.items()
    ):
        raise CandidateError("A SHA-256 for each approved source path is required")
    approved = set(_as_paths(policy.get("approved_paths", list(hashes)), "approved_paths"))
    if approved != set(hashes):
        raise CandidateError("Approved source hashes must cover exactly the approved paths")
    embedding_paths = set(_as_paths(policy.get("embedding_approved_paths", []), "embedding_approved_paths"))
    if not embedding_paths <= approved:
        raise CandidateError("Embedding permission must refer to approved source paths")
    graphs = policy.get("graphs")
    if not isinstance(graphs, dict) or set(graphs) - NODE_ARRAYS.keys():
        raise CandidateError("Unrecognized knowledge graph type in policy")
    graph_paths = _as_paths(list(graphs.values()), "graph paths")
    plans = _as_paths(policy.get("plans", []), "plans")
    relationships = _as_paths(policy.get("relationship_paths", []), "relationship_paths")
    if not set(graph_paths + plans + relationships) <= approved:
        raise CandidateError("Configured graph and plan paths must be approved")
    required = _layer_ids(policy.get("required_rows", {}), "required_rows")
    deletions = _layer_ids(policy.get("approved_deletions", {}), "approved_deletions")
    plan_dir = policy.get("plan_dir", "docs/plan")
    if not isinstance(plan_dir, str):
        raise CandidateError("Expected a relative plan directory")
    _relative_path(plan_dir)

    if previous is not None and (not isinstance(previous, dict) or previous.get("source") != source):
        raise CandidateError("Previous manifest belongs to a different release source")
    before = {layer: _previous_rows(previous, layer) if previous is not None else {} for layer in LAYERS}

    with tempfile.TemporaryDirectory(prefix="agentloom-release-preview-") as temp:
        sources = CandidateSources(Path(temp), frozenset(approved))
        _stage_commit(repo, commit, sources, hashes)
        graph_documents = _validated_graphs(sources, graphs, relationships)
        try:
            knowledge = collect_candidate_chunks(sources, graphs, previous_ids=before["knowledge"],
                                                 approved_deletions=deletions["knowledge"])
            documents, plan_chunks = collect_plan_candidate(
                sources, plans, plan_dir=plan_dir, previous_ids=before["plans"], approved_deletions=deletions["plans"])
        except (AttributeError, TypeError, UnicodeError):
            raise CandidateError("A selected knowledge or plan source has invalid content") from None

    rows = {
        "knowledge": sorted(
            ({"id": row.id, "path": row.md_path or row.source_file, "sha256": row.content_hash} for row in knowledge),
            key=lambda row: row["id"],
        ),
        "plans": sorted(
            ({"id": row.id, "path": row.path, "sha256": row.content_hash} for row in plan_chunks),
            key=lambda row: row["id"],
        ),
    }
    for layer in LAYERS:
        if set(required[layer]) - {row["id"] for row in rows[layer]}:
            raise CandidateError(f"Required {layer} coverage is incomplete")
    manifest = {
        "schema_version": MANIFEST_VERSION, "source": source, "commit": commit,
        "model": model, "dimensions": dimensions, "chunk_version": CHUNK_VERSION,
        "permission_fingerprint": scope, "approved_source_fingerprint": release_digest(hashes),
        "graph_fingerprint": release_digest(graph_documents),
        "registry_fingerprint": release_digest([[doc.id, doc.path, doc.content_hash, doc.chunk_total]
                                                for doc in documents]),
        "embedding_policy_fingerprint": release_digest(sorted(embedding_paths)),
        "rows": rows,
    }
    reuse = (previous is not None and manifest_schema_version(previous) == MANIFEST_VERSION
             and all(previous.get(field) == manifest[field] for field in VECTOR_IDENTITY))
    summary = {
        "commit": commit,
        "content_fingerprint": release_digest({key: value for key, value in manifest.items() if key != "commit"}),
        "graph_changed": previous is None or previous.get("graph_fingerprint") != manifest["graph_fingerprint"],
        "permissions_changed": previous is None or previous.get("permission_fingerprint") != scope,
        "rows": {layer: _compare(rows[layer], before[layer], reuse_allowed=reuse, embedding_paths=embedding_paths)
                 for layer in LAYERS},
    }
    return ReleaseCandidate(manifest, summary, {"knowledge": list(knowledge), "plans": list(plan_chunks)},
                            list(documents), graph_documents, deletions, frozenset(embedding_paths))


def manifest_schema_version(manifest: dict[str, Any]) -> int | None:
    """Return the layout version of a stored manifest.

    Manifests written before ``schema_version`` (and ``embedding_policy_fingerprint``) were recorded
    have exactly the version-1 fields and row layout, so they count as version 1 and their vectors
    stay reusable; each reused row is still checked against its content hash. Anything else that
    lacks the field is not a known layout.
    """
    version = manifest.get("schema_version")
    if version is not None:
        return version if isinstance(version, int) and not isinstance(version, bool) else None
    rows = manifest.get("rows")
    if (set(manifest) != set(_UNVERSIONED_FIELDS) or not isinstance(rows, dict) or set(rows) != set(LAYERS)
            or any(not isinstance(rows[layer], list) for layer in LAYERS)):
        return None
    if any(not isinstance(row, dict) or set(row) != {"id", "path", "sha256"} for layer in LAYERS for row in rows[layer]):
        return None
    return 1


def preview_release(repo: Path, commit: str, policy: dict[str, Any],
                    previous: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Preview approved source metadata without storing or exporting the source rows."""
    candidate = build_release_candidate(repo, commit, policy, previous)
    return candidate.manifest, candidate.summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args(argv)
    try:
        policy = _read_object(args.policy)
        previous = _read_object(args.previous) if args.previous else None
        manifest, summary = preview_release(args.repo, args.commit, policy, previous)
    except (CandidateError, OSError) as exc:
        parser.exit(2, f"Release preview failed: {exc}\n")
    print(json.dumps({"manifest": manifest, "summary": summary}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Preview an Owner release from an immutable Git tree without database or model calls.

The caller supplies the trusted policy separately from the source repository. This
preview binds files to a commit. Deployment must verify the remote protected ref.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from agentloom_runtime.kg.sync.rebuild import Chunk, collect_candidate_chunks
from agentloom_runtime.memory.embedding_sync import embed_chunks, valid_vector
from agentloom_runtime.memory.plan_sync import PlanChunk, collect_plan_candidate
from agentloom_runtime.memory.release_validation import CandidateError, CandidateSources, release_digest

LAYERS = ("knowledge", "plans")
CHUNK_VERSION = "section-markdown-v1"
VECTOR_IDENTITY = ("model", "dimensions", "chunk_version", "permission_fingerprint")


@dataclass
class ReleaseCandidate:
    manifest: dict[str, Any]
    summary: dict[str, Any]
    chunks: dict[str, list[Chunk | PlanChunk]]
    plans: list[PlanChunk]
    graphs: dict[str, Any]
    approved_deletions: dict[str, frozenset[str]]
    embedding_approved_paths: frozenset[str] | None


class EmbeddingApprovalError(CandidateError):
    """One or more uncached rows lack permission to use the provider."""

    def __init__(self, blocked: dict[str, int]):
        super().__init__("Owner release needs external embedding approval for uncached sources")
        self.blocked = blocked


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        capture_output=True, check=False,
    )
    if result.returncode:
        raise CandidateError(f"Unable to read the source commit with git {args[0]}")
    return result.stdout


def _stage_commit(
    repo: Path, commit: str, sources: CandidateSources, source_hashes: Mapping[str, str] | None,
) -> None:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
        raise CandidateError("A full commit ID is required")
    if _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip().decode("ascii") != commit:
        raise CandidateError("Source ID does not identify a commit")
    for name in sorted(sources.approved_paths):
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or path.as_posix() != name or "\\" in name:
            raise CandidateError(f"Invalid release source path: {name}")
        record = _git(repo, "ls-tree", "-z", commit, "--", f":(top,literal){name}")
        parts = record.rstrip(b"\x00").split(b"\t", 1)
        if len(parts) != 2 or parts[1] != name.encode("utf-8"):
            raise CandidateError(f"Approved source is missing from the commit: {name}")
        mode, kind, object_id = parts[0].split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise CandidateError(f"Approved source is not a regular file: {name}")
        content = _git(repo, "cat-file", "blob", object_id.decode("ascii"))
        if source_hashes is not None and hashlib.sha256(content).hexdigest() != source_hashes[name]:
            raise CandidateError(f"Source needs renewed content approval: {name}")
        target = sources.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _compare_rows(
    rows: list[dict[str, str]], previous_rows: list[dict[str, str]], *, reuse: bool
) -> dict[str, int]:
    previous = {row["id"]: row for row in previous_rows}
    current = {row["id"]: row for row in rows}
    common = current.keys() & previous.keys()
    unchanged = sum(current[row_id] == previous[row_id] for row_id in common)
    shared_text = sum(current[row_id]["sha256"] == previous[row_id]["sha256"] for row_id in common)
    return {
        "insert": len(current.keys() - previous.keys()),
        "update": len(common) - unchanged,
        "delete": len(previous.keys() - current.keys()),
        "unchanged": unchanged,
        "reusable_if_valid": shared_text if reuse else 0,
    }


def build_release_candidate(
    repo: Path, commit: str, policy: dict[str, Any], previous: dict[str, Any] | None = None
) -> ReleaseCandidate:
    """Build and validate release rows before opening a database or calling a model."""
    source_identity = {name: policy[name] for name in ("instance", "repository", "branch")}
    scope = release_digest({"source": source_identity, "permission_scope": policy["permission_scope"]})
    approved_paths = frozenset(policy["approved_paths"])
    approved_for_embedding = policy.get("embedding_approved_paths")
    if approved_for_embedding is not None and (
        not isinstance(approved_for_embedding, (list, tuple))
        or any(not isinstance(name, str) or name not in approved_paths for name in approved_for_embedding)
    ):
        raise CandidateError("Embedding approval must name only approved source paths")
    embedding_paths = None if approved_for_embedding is None else frozenset(approved_for_embedding)
    source_hashes = policy.get("approved_source_hashes")
    if source_hashes is not None and (
        not isinstance(source_hashes, Mapping)
        or source_hashes.keys() != approved_paths
        or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
               for value in source_hashes.values())
    ):
        raise CandidateError("Approved source hashes must cover exactly the approved paths")
    approved_sources = release_digest(source_hashes if source_hashes is not None else sorted(approved_paths))
    model = policy["embedding_model"]
    dimensions = policy["embedding_dimensions"]
    if type(dimensions) is not int or dimensions <= 0:
        raise CandidateError("Expected a positive embedding dimension in policy")
    previous_rows = {layer: [] for layer in LAYERS} if previous is None else previous["rows"]
    if previous is not None and previous["source"] != source_identity:
        raise CandidateError("Previous manifest belongs to a different release source")

    graphs = policy["graphs"]
    removals = policy.get("approved_deletions", {})
    approved_deletions = {layer: frozenset(removals.get(layer, ())) for layer in LAYERS}
    with tempfile.TemporaryDirectory(prefix="agentloom-release-preview-") as temp:
        sources = CandidateSources(Path(temp), approved_paths)
        _stage_commit(repo, commit, sources, source_hashes)
        knowledge = collect_candidate_chunks(
            sources, graphs,
            previous_ids={row["id"] for row in previous_rows["knowledge"]},
            approved_deletions=approved_deletions["knowledge"],
        )
        documents, plans = collect_plan_candidate(
            sources, policy["plans"], plan_dir=policy.get("plan_dir", "docs/plan"),
            previous_ids={row["id"] for row in previous_rows["plans"]},
            approved_deletions=approved_deletions["plans"],
        )
        graph_paths = sorted(set(graphs.values()) | set(policy.get("relationship_paths", ())))
        graph_documents = {
            name: json.loads(sources.require(name).read_text(encoding="utf-8")) for name in graph_paths
        }
        graph = release_digest(graph_documents)

    rows = {
        "knowledge": [
            {"id": row.id, "path": row.md_path or row.source_file, "sha256": row.content_hash}
            for row in knowledge
        ],
        "plans": [{"id": row.id, "path": row.path, "sha256": row.content_hash} for row in plans],
    }
    registry = release_digest([
        [document.id, document.path, document.content_hash, document.chunk_total] for document in documents
    ])
    manifest = {
        "source": source_identity,
        "commit": commit,
        "model": model,
        "dimensions": dimensions,
        "chunk_version": CHUNK_VERSION,
        "permission_fingerprint": scope,
        "approved_source_fingerprint": approved_sources,
        "graph_fingerprint": graph,
        "registry_fingerprint": registry,
        "rows": rows,
    }
    reuse = previous is not None and all(previous[field] == manifest[field] for field in VECTOR_IDENTITY)
    summary = {
        "commit": commit,
        "rows": {
            layer: _compare_rows(rows[layer], previous_rows[layer], reuse=reuse) for layer in LAYERS
        },
        "graph_changed": previous is None or previous["graph_fingerprint"] != graph,
        "permissions_changed": previous is None or previous["permission_fingerprint"] != scope,
        "approved_sources_changed": previous is None or previous["approved_source_fingerprint"] != approved_sources,
        "registry_changed": previous is None or previous["registry_fingerprint"] != registry,
    }
    return ReleaseCandidate(
        manifest, summary, {"knowledge": list(knowledge), "plans": list(plans)}, documents, graph_documents,
        approved_deletions, embedding_paths,
    )


def preview_release(
    repo: Path, commit: str, policy: dict[str, Any], previous: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a content-free manifest and a dry-run diff against the last manifest."""
    candidate = build_release_candidate(repo, commit, policy, previous)
    return candidate.manifest, candidate.summary


def prepare_release_vectors(
    candidate: ReleaseCandidate,
    *,
    embed: Callable[..., list[list[float]]],
    previous_manifest: dict[str, Any] | None = None,
    previous_vectors: Mapping[str, Mapping[str, str | None]] | None = None,
    on_missing: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, dict[str, str]]:
    """Reuse valid vectors within the same permission scope and stage all missing vectors."""
    manifest = candidate.manifest
    dimensions = manifest["dimensions"]
    cache: dict[str, str] = {}
    if previous_manifest is not None and previous_vectors is not None and all(
        previous_manifest.get(field) == manifest[field] for field in VECTOR_IDENTITY
    ):
        for layer in LAYERS:
            for row in previous_manifest["rows"][layer]:
                stored = previous_vectors.get(layer, {}).get(row["id"])
                if stored is None:
                    continue
                try:
                    vector = json.loads(stored)
                except (TypeError, ValueError):
                    continue
                if valid_vector(vector, dimensions):
                    cache[row["sha256"]] = stored

    if on_missing is not None:
        on_missing({
            layer: sum(chunk.content_hash not in cache for chunk in chunks)
            for layer, chunks in candidate.chunks.items()
        })
    missing: dict[str, Chunk | PlanChunk] = {}
    pending_approval: dict[str, list[str]] = {layer: [] for layer in LAYERS}
    approved = candidate.embedding_approved_paths
    for layer, chunks in candidate.chunks.items():
        for chunk in chunks:
            digest = chunk.content_hash
            if digest in cache:
                continue
            path = (chunk.md_path or chunk.source_file) if isinstance(chunk, Chunk) else chunk.path
            if approved is not None and path not in approved:
                pending_approval[layer].append(digest)
                continue
            missing.setdefault(digest, chunk)
    blocked = {
        layer: sum(digest not in missing for digest in digests)
        for layer, digests in pending_approval.items()
    }
    if any(blocked.values()):
        raise EmbeddingApprovalError(blocked)
    generated = embed_chunks(
        list(missing.values()), no_embed=False, model=manifest["model"], embed=embed,
        strict_dimensions=dimensions, log=lambda _: None,
    )
    for digest, chunk in missing.items():
        vector = generated[chunk.id]
        if vector is None:
            raise CandidateError("Release embedding is missing")
        cache[digest] = vector
    return {
        layer: {chunk.id: cache[chunk.content_hash] for chunk in chunks}
        for layer, chunks in candidate.chunks.items()
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--commit", required=True, help="full source commit ID")
    parser.add_argument("--policy", type=Path, required=True, help="trusted source policy JSON")
    parser.add_argument("--previous", type=Path, help="previous candidate manifest JSON")
    parser.add_argument("--manifest-out", type=Path, help="new manifest path")
    args = parser.parse_args(argv)
    try:
        policy = json.loads(args.policy.read_text(encoding="utf-8"))
        previous = json.loads(args.previous.read_text(encoding="utf-8")) if args.previous else None
        manifest, summary = preview_release(args.repo, args.commit, policy, previous)
        if args.manifest_out:
            with args.manifest_out.open("x", encoding="utf-8") as output:
                json.dump(manifest, output, ensure_ascii=False, indent=2)
                output.write("\n")
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"Release preview failed: {error}\n")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

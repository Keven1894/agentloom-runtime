"""Run the same Owner publishing path for a polling job or a manual retry."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentloom_runtime.memory.release_preview import LAYERS, build_release_candidate, prepare_release_vectors
from agentloom_runtime.memory.release_store import ReleaseState, ReleaseStore
from agentloom_runtime.memory.release_validation import CandidateError, release_digest


def publish_owner_head(
    store: ReleaseStore,
    repo: Path,
    policy: dict[str, Any],
    *,
    trusted_head: Callable[[], str],
    embed: Callable[..., list[list[float]]],
    on_candidate: Callable[[dict[str, Any]], None] | None = None,
) -> ReleaseState:
    """Build from the supplied trusted ref and recheck it just before publishing.

    The caller is responsible for fetching and verifying the configured protected
    branch, enforcing its source policy, and selecting an approved embedding provider.
    """
    def is_ancestor(earlier: str, later: str) -> bool:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), "merge-base", "--is-ancestor", earlier, later],
            capture_output=True, check=False,
        )
        if result.returncode not in (0, 1):
            raise CandidateError("Unable to verify the Owner source history")
        return result.returncode == 0

    pinned = store.pin(policy["instance"])
    previous = pinned.manifest()
    candidate = build_release_candidate(repo, trusted_head(), policy, previous)
    permission_scope = candidate.manifest["permission_fingerprint"]
    store.require_scope(policy["instance"], permission_scope)
    store.require_first_release_coverage(candidate)
    previous_vectors = {
        layer: {row.row_id: json.dumps(row.embedding) for row in pinned.rows(layer)}
        for layer in LAYERS
    } if previous is not None else None
    vector_manifest = previous
    legacy = {}
    legacy_scope = policy.get("legacy_plan_reuse_permission_fingerprint")
    if pinned.state.active_release is None and legacy_scope is not None:
        if candidate.embedding_approved_paths is None:
            raise CandidateError("Legacy plan reuse requires an explicit list of embedding-approved paths")
        legacy = store.legacy_plan_vectors(candidate, reviewed_scope=legacy_scope)
        vector_manifest = candidate.manifest
        previous_vectors = {"plans": legacy}

    def permitted_embed(texts: list[str], *, model: str) -> list[list[float]]:
        store.require_scope(policy["instance"], permission_scope)
        return embed(texts, model=model)

    def report(missing: dict[str, int]) -> None:
        if on_candidate is not None:
            on_candidate({
                "target_manifest": release_digest(candidate.manifest),
                "target_commit": candidate.manifest["commit"],
                "legacy_plan_vectors_reused": len(legacy),
                "layers": {
                    layer: {**counts, "missing": missing[layer]}
                    for layer, counts in candidate.summary["rows"].items()
                },
            })

    vectors = prepare_release_vectors(
        candidate, embed=permitted_embed, previous_manifest=vector_manifest, previous_vectors=previous_vectors,
        on_missing=report if on_candidate is not None else None,
    )
    return store.publish(
        candidate, vectors, expected=pinned.state, trusted_head=trusted_head, is_ancestor=is_ancestor,
    )

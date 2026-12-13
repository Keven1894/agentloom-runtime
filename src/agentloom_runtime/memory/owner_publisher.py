"""Run the same Owner publishing path for a polling job or a manual retry."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentloom_runtime.memory.release_preview import LAYERS, build_release_candidate, prepare_release_vectors
from agentloom_runtime.memory.release_store import ReleaseState, ReleaseStore
from agentloom_runtime.memory.release_validation import CandidateError


def publish_owner_head(
    store: ReleaseStore,
    repo: Path,
    policy: dict[str, Any],
    *,
    trusted_head: Callable[[], str],
    embed: Callable[..., list[list[float]]],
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
    previous_vectors = {
        layer: {row.row_id: json.dumps(row.embedding) for row in pinned.rows(layer)}
        for layer in LAYERS
    } if previous is not None else None
    vectors = prepare_release_vectors(
        candidate, embed=embed, previous_manifest=previous, previous_vectors=previous_vectors,
    )
    return store.publish(
        candidate, vectors, expected=pinned.state, trusted_head=trusted_head, is_ancestor=is_ancestor,
    )

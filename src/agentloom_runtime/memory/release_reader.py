"""Bind published catalog reads and optional query embedding to one request."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from agentloom_runtime.memory.release_validation import CandidateError, checked_release_vector

if TYPE_CHECKING:
    from agentloom_runtime.memory.release_store import ReleaseRead, ReleaseStore


@dataclass
class _ReleaseRequest:
    release: ReleaseRead
    embed: Callable[..., list[float] | None] | None
    vectors: dict[str, list[float] | None] = field(default_factory=dict)


_request: ContextVar[_ReleaseRequest | None] = ContextVar("owner_release_request", default=None)


def current_owner_release() -> ReleaseRead | None:
    request = _request.get()
    return request.release if request is not None else None


@contextmanager
def owner_release_request(
    store: ReleaseStore, instance: str, *, embed_query: Callable[..., list[float] | None] | None = None,
) -> Iterator[ReleaseRead]:
    """Pin the active release, including the absence of an authorized release."""
    current = current_owner_release()
    if current is not None:
        if current.store is not store or current.state.instance_id != instance:
            raise CandidateError("The request is pinned to a different release source")
        yield current
        return
    pinned = store.pin(instance)
    token = _request.set(_ReleaseRequest(pinned, embed_query))
    try:
        yield pinned
    finally:
        _request.reset(token)


def release_rows(release: ReleaseRead, layer: str) -> Iterator[dict[str, Any]]:
    for row in release.rows(layer):
        yield {**row.payload, "id": row.row_id, "embedding": row.embedding}


def released_query_vector(query: str) -> list[float] | None:
    """Ask the explicitly configured provider at most once per query and request."""
    request = _request.get()
    if request is None or request.embed is None:
        return None
    manifest = request.release.manifest()
    if manifest is None or manifest.get("embedding_mode") == "disabled":
        return None
    if query not in request.vectors:
        vector = request.embed(query, model=manifest["model"])
        if vector is not None:
            vector = checked_release_vector(vector, manifest["dimensions"])
        request.vectors[query] = vector
    return request.vectors[query]

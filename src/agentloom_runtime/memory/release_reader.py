"""Bind a versioned Owner read to the current, authorized request."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentloom_runtime.memory.release_store import ReleaseRead, ReleaseStore


_owner_read: ContextVar[ReleaseRead | None] = ContextVar("owner_release_read", default=None)


def current_owner_release() -> ReleaseRead | None:
    """Return the pinned read, including a pin with no active release."""
    return _owner_read.get()


@contextmanager
def owner_release_request(store: ReleaseStore, instance_id: str) -> Iterator[ReleaseRead]:
    """Pin once for all Owner searches in an authenticated request."""
    current = current_owner_release()
    if current is not None:
        if current.store is not store or current.state.instance_id != instance_id:
            raise ValueError("A request cannot change its pinned Owner release source")
        yield current
        return
    pinned = store.pin(instance_id)
    token = _owner_read.set(pinned)
    try:
        yield pinned
    finally:
        _owner_read.reset(token)


def release_rows(release: ReleaseRead, layer: str) -> Iterator[dict[str, Any]]:
    for row in release.rows(layer):
        yield {**row.payload, "id": row.row_id, "embedding": row.embedding}

"""Who is asking: the caller, built by the host from authentication, never from a tool argument.

``Caller.caller_class`` selects routes in the catalog (``builder``, ``domain``,
...). ``viewer`` is the authenticated person on whose behalf the search runs;
scoped stores (messages, tasks) run only when it is set. ``partition`` limits
partitioned stores (the knowledge graph); without one, the caller class's
default partition from the catalog applies, never "every row".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class Partition:
    """Visibility tier ceiling and category allowlist for a partitioned store."""

    max_visibility: Optional[str] = None
    allowed_categories: Optional[tuple[str, ...]] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Partition":
        cats = data.get("allowed_categories")
        return cls(
            max_visibility=data.get("max_visibility"),
            allowed_categories=tuple(str(c) for c in cats) if cats is not None else None,
        )


@dataclass(frozen=True)
class Caller:
    caller_class: str
    viewer: Optional[str] = None
    partition: Optional[Partition] = None
    #: Free text for traces only; never used for a decision.
    label: Optional[str] = None

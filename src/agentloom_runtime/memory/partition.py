"""Partition of knowledge-graph rows: a visibility tier and a category.

Two orthogonal axes, enforced before top-k ranking, never left to a prompt:

1. ``visibility_tier``: ``public`` < ``internal_research`` < ``internal_ops`` < ``private_pii``.
   An untagged row counts as ``internal_ops`` (fail closed).
2. ``category_id``: an explicit category allowlist.

How a row gets its tier and category is instance knowledge (a documents graph,
path patterns for personal data). The instance registers a resolver; without one,
a row keeps the tier and category it carries, or the fail-closed default.
Ported from the reference deployment's partition isolation (2026-11-27).
"""

from __future__ import annotations

from typing import Callable, Iterable, Optional

VISIBILITY_ORDER: dict[str, int] = {
    "public": 0,
    "internal_research": 1,
    "internal_ops": 2,
    "private_pii": 3,
}
DEFAULT_VISIBILITY_TIER = "internal_ops"

#: (node_id, source_file, topic, category_id, visibility_tier) -> (category_id, visibility_tier)
PartitionResolver = Callable[..., tuple[Optional[str], str]]
_resolver: Optional[PartitionResolver] = None


def set_partition_resolver(resolver: Optional[PartitionResolver]) -> None:
    """Register the instance's resolver; ``None`` restores the default."""
    global _resolver
    _resolver = resolver


def resolve_partition(
    node_id: Optional[str],
    source_file: Optional[str] = None,
    topic: Optional[str] = None,
    *,
    category_id: Optional[str] = None,
    visibility_tier: Optional[str] = None,
) -> tuple[Optional[str], str]:
    if _resolver is not None:
        return _resolver(node_id, source_file, topic, category_id=category_id, visibility_tier=visibility_tier)
    tier = visibility_tier if visibility_tier in VISIBILITY_ORDER else DEFAULT_VISIBILITY_TIER
    return category_id, tier


def is_node_allowed(
    node_visibility: Optional[str],
    node_category: Optional[str],
    *,
    max_visibility: Optional[str] = None,
    allowed_categories: Optional[Iterable[str]] = None,
) -> bool:
    """True iff the row satisfies both the visibility ceiling and the category allowlist."""
    if max_visibility is not None:
        max_rank = VISIBILITY_ORDER.get(max_visibility, -1)
        node_rank = VISIBILITY_ORDER.get(
            node_visibility or DEFAULT_VISIBILITY_TIER,
            VISIBILITY_ORDER[DEFAULT_VISIBILITY_TIER],
        )
        if node_rank > max_rank:
            return False
    if allowed_categories is not None:
        allow_set = {str(c).strip() for c in allowed_categories if str(c).strip()}
        if not node_category or node_category not in allow_set:
            return False
    return True

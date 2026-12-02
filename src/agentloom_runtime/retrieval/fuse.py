"""Rank fusion and ordering rules for federated retrieval.

Ported from the reference deployment's hybrid search and federated merge,
keeping the arithmetic and tie-breaking exactly,
because the extraction is accepted only if rankings are identical (G3 design note,
exit test E2). What was instance-specific is now a parameter: the store order, the
stores the temporal tie-break applies to, the key that identifies an item.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Callable, Iterable, Optional, Sequence

RRF_K = 60
Item = dict[str, Any]


def fuse(
    ranked_lists: Sequence[Sequence[Item]],
    collapse_key: Callable[[Item], str],
    *,
    limit: int,
    rrf_k: int = RRF_K,
) -> list[Item]:
    """Reciprocal rank fusion over lists that are already best-first.

    Within one list an item counts once, at its first rank. Ties keep the order
    in which keys were first seen (lists in the order given), because the sort is
    stable. Returns at most ``limit`` rows with ``score`` = fused score and
    ``search_mode`` = ``hybrid``.
    """
    scores: dict[str, float] = {}
    best: dict[str, tuple[int, Item]] = {}
    for ranking in ranked_lists:
        seen: set[str] = set()
        rank = 0
        for item in ranking:
            key = collapse_key(item)
            if not key or key in seen:
                continue
            seen.add(key)
            rank += 1
            scores[key] = scores.get(key, 0.0) + 1.0 / (rrf_k + rank)
            current = best.get(key)
            if current is None or rank < current[0]:
                best[key] = (rank, item)
    ordered = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)
    results: list[Item] = []
    for key, score in ordered[:limit]:
        row = dict(best[key][1])
        row["score"] = score
        row["search_mode"] = "hybrid"
        results.append(row)
    return results


def round_robin(tagged: dict[str, list[Item]], order: Sequence[str]) -> list[Item]:
    """Rank 1 of every store (in ``order``), then rank 2, and so on."""
    out: list[Item] = []
    rank = 0
    while True:
        added = False
        for store in order:
            items = tagged.get(store) or []
            if rank < len(items):
                out.append(items[rank])
                added = True
        if not added:
            return out
        rank += 1


def apply_boosts(ordered: list[Item], boosts: dict[int, int]) -> list[Item]:
    """CombMNZ step: multiply each fused score by its boost (number of linked stores), re-sort."""
    if not boosts:
        return ordered
    rescored = []
    for index, item in enumerate(ordered):
        row = dict(item)
        row["score"] = float(item.get("score") or 0.0) * boosts.get(index, 1)
        row["mnz_layers"] = boosts.get(index, 1)
        rescored.append(row)
    rescored.sort(key=lambda row: row["score"], reverse=True)
    return rescored


def current_first(items: Iterable[Item]) -> list[Item]:
    """Items that nothing supersedes come first; relative order is otherwise kept."""
    items = list(items)
    current = [item for item in items if not item.get("superseded_by")]
    return current + [item for item in items if item.get("superseded_by")]


def temporal_tiebreak(
    pool: list[Item],
    temporal: Optional[dict[str, Any]],
    *,
    stores: Iterable[str],
    reference_now: Any = None,
) -> list[Item]:
    """Gentle recency / ``YYYY-MM`` tie-break for time-sensitive stores.

    Never overrides a strong relevance margin: it only resolves near-ties among
    already-relevant hits, when the question signals temporal intent
    (``temporal = {"prefer_recent": bool, "target_ym": "YYYY-MM"}``).
    ``reference_now`` pins the clock for offline evaluation.
    """
    if not pool or not temporal:
        return pool
    prefer_recent = bool(temporal.get("prefer_recent"))
    target_ym = temporal.get("target_ym")
    if not prefer_recent and not target_ym:
        return pool
    stores = set(stores)

    if isinstance(reference_now, datetime):
        now = reference_now
    elif isinstance(reference_now, str) and len(reference_now) >= 10:
        now = datetime.fromisoformat(reference_now[:10])
    else:
        now = datetime.now()
    uses_rerank = any("rerank_score" in item for item in pool)
    recency_frac = 0.015 if uses_rerank else 0.02
    month_frac = 0.04 if uses_rerank else 0.05
    min_relevant = 0.05 if uses_rerank else 0.0

    scored: list[tuple[float, int, Item]] = []
    for idx, item in enumerate(pool):
        base = float(item.get("rerank_score" if uses_rerank else "score") or 0.0)
        bonus = 0.0
        if base >= min_relevant and item.get("layer") in stores:
            as_of = str(item.get("as_of") or "")
            if target_ym and as_of.startswith(str(target_ym)):
                bonus = base * month_frac
            elif prefer_recent and len(as_of) >= 10:
                try:
                    dt = datetime.fromisoformat(as_of[:10])
                    age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
                    bonus = base * recency_frac * math.exp(-age_days / 45.0)
                except ValueError:
                    pass
        scored.append((base + bonus, -idx, item))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [t[2] for t in scored]

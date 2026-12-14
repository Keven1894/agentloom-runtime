"""Semantic search over the knowledge_embeddings table.

A caller restricted to a partition (``allowed_categories``, ``max_visibility``) or to a list of
nodes (``node_ids``) gets only matching rows **on every path**: the vector path filters before
the top-k cut, and the keyword fallback applies the same filter to an over-fetched candidate set.
``lexical=False`` turns the keyword fallback off altogether.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from agentloom_runtime.db import connect
from agentloom_runtime.memory.embedding_provider import embed_query, get_embedding_model
from agentloom_runtime.memory.kg_index import search_kg_ids_by_vector
from agentloom_runtime.memory.partition import is_node_allowed, resolve_partition
from agentloom_runtime.memory.release_reader import current_owner_release, release_rows, released_query_vector

logger = logging.getLogger("agentloom-runtime.kg.retrieval")

#: Keyword candidates fetched per requested result when a filter applies, so filtering
#: does not starve the result list.
LEXICAL_OVERFETCH = 5
#: Pages of candidates read before a filtered keyword search gives up filling the list.
LEXICAL_MAX_PAGES = 20


def _row_allowed(row: dict[str, Any], *, allowed_categories: list[str] | None, max_visibility: str | None,
                 node_set: set[str] | None) -> bool:
    if node_set is not None and row.get("node_id") not in node_set:
        return False
    if allowed_categories is None and max_visibility is None:
        return True
    try:
        category, tier = resolve_partition(row.get("node_id"), row.get("source_file"), row.get("topic"))
    except Exception:  # noqa: BLE001 - a row whose partition cannot be resolved is not served
        return False
    return is_node_allowed(tier, category, max_visibility=max_visibility, allowed_categories=allowed_categories)


def _keyword_search(
    query: str,
    top_k: int,
    node_types: list[str] | None = None,
    *,
    allowed_categories: list[str] | None = None,
    max_visibility: str | None = None,
    node_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Simple SQL LIKE search when embeddings are unavailable, filtered like the vector path."""
    node_set = set(node_ids) if node_ids is not None else None
    if node_set is not None and not node_set:
        return []
    filtered = node_set is not None or allowed_categories is not None or max_visibility is not None
    words = [w.strip() for w in query.lower().split() if len(w.strip()) > 3]
    if not words:
        return []
    release = current_owner_release()
    if release is not None:
        matches = (
            row for row in release_rows(release, "knowledge")
            if (not node_types or row.get("node_type") in node_types)
            and any(word in ((row.get("content") or "") + " " + (row.get("topic") or "")).lower() for word in words)
            and _row_allowed(row, allowed_categories=allowed_categories, max_visibility=max_visibility,
                             node_set=node_set)
        )
        ordered = sorted(matches, key=lambda row: (-len(row.get("content") or ""), row["id"]))
        keys = ("id", "source_file", "node_id", "node_type", "topic", "content")
        return [{**{key: row.get(key) for key in keys}, "score": 0.5, "search_mode": "keyword"}
                for row in ordered[:top_k]]
    conn = connect()
    try:
        conditions = " OR ".join(
            "(LOWER(content) LIKE ? OR LOWER(topic) LIKE ?)" for _ in words
        )
        params: list[Any] = []
        for word in words:
            params.extend([f"%{word}%", f"%{word}%"])

        type_filter = ""
        if node_types:
            placeholders = ",".join("?" * len(node_types))
            type_filter = f" AND node_type IN ({placeholders})"
            params.extend(node_types)

        sql = f"""
            SELECT id, source_file, node_id, node_type, topic, content
            FROM knowledge_embeddings
            WHERE ({conditions}){type_filter}
            ORDER BY length(content) DESC, id
            LIMIT ? OFFSET ?
        """
        page = top_k * LEXICAL_OVERFETCH if filtered else top_k
        out: list[dict[str, Any]] = []
        for offset in range(0, page * LEXICAL_MAX_PAGES, page):
            rows = conn.execute(sql, [*params, page, offset]).fetchall()
            for row in rows:
                item = {
                    "id": row["id"],
                    "source_file": row["source_file"],
                    "node_id": row["node_id"],
                    "node_type": row["node_type"],
                    "topic": row["topic"],
                    "content": row["content"],
                    "score": 0.5,
                    "search_mode": "keyword",
                }
                if filtered and not _row_allowed(item, allowed_categories=allowed_categories,
                                                 max_visibility=max_visibility, node_set=node_set):
                    continue
                out.append(item)
                if len(out) >= top_k:
                    return out
            if len(rows) < page or not filtered:
                break
        return out
    finally:
        conn.close()


def _vector_search(
    query_vec: list[float],
    top_k: int,
    node_types: list[str] | None = None,
    *,
    allowed_categories: list[str] | None = None,
    max_visibility: str | None = None,
    node_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    ranked = search_kg_ids_by_vector(
        query_vec,
        limit=top_k,
        min_score=0.0,
        node_types=node_types,
        allowed_categories=allowed_categories,
        max_visibility=max_visibility,
        node_ids=node_ids,
    )
    return [
        {
            "id": meta["id"],
            "source_file": meta.get("source_file"),
            "node_id": meta.get("node_id"),
            "node_type": meta.get("node_type"),
            "topic": meta.get("topic"),
            "content": meta.get("content"),
            "score": score,
            "search_mode": "vector-index",
        }
        for _row_id, score, meta in ranked
    ]


def search_kg(
    query: str,
    top_k: int = 5,
    node_types: list[str] | None = None,
    min_score: float = 0.3,
    *,
    allowed_categories: list[str] | None = None,
    max_visibility: str | None = None,
    node_ids: Iterable[str] | None = None,
    lexical: bool = True,
) -> list[dict[str, Any]]:
    """
    Search the knowledge graph for content relevant to the query.

    Returns list of dicts sorted by descending score. Uses vector search when
    embeddings are available, otherwise keyword fallback (unless ``lexical=False``).
    Every filter applies to both paths.
    """
    if not query or not query.strip():
        return []
    if node_ids is not None:
        node_ids = set(node_ids)

    release = current_owner_release()
    query_vec = (released_query_vector(query.strip()) if release is not None
                 else embed_query(query.strip(), model=get_embedding_model()))
    if query_vec:
        results = _vector_search(query_vec, top_k, node_types, allowed_categories=allowed_categories,
                                 max_visibility=max_visibility, node_ids=node_ids)
        results = [row for row in results if row["score"] >= min_score]
        if results:
            logger.info(
                "[KG] Vector search '%s' → %s results (top score: %.3f)",
                query[:60],
                len(results),
                results[0]["score"],
            )
            return results
        logger.info(
            "[KG] Vector search returned no results above min_score=%s, %s",
            min_score, "falling back to keyword" if lexical else "keyword fallback off",
        )

    if not lexical:
        return []
    results = _keyword_search(query, top_k, node_types, allowed_categories=allowed_categories,
                              max_visibility=max_visibility, node_ids=node_ids)
    logger.info("[KG] Keyword search '%s' → %s results", query[:60], len(results))
    return results


def format_for_prompt(results: list[dict[str, Any]], max_chars: int = 2000) -> str:
    """Format KG search results as a compact prompt section."""
    if not results:
        return "(no relevant knowledge found)"

    parts: list[str] = []
    total = 0
    for row in results:
        node_type = (row.get("node_type") or "unknown").upper()
        header = f"[{node_type}] {row['topic']} (score: {row['score']:.2f})"
        body = row["content"][:600]
        block = f"{header}\n{body}"
        if total + len(block) > max_chars:
            break
        parts.append(block)
        total += len(block)

    return "\n\n---\n\n".join(parts)

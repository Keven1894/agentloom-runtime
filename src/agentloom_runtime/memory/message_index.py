"""In-process message_embeddings matrix cache for fast semantic search."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

import numpy as np

from agentloom_runtime.memory.sync import embeddings_sync_mtime
from agentloom_runtime.memory.embedding_provider import get_embedding_model
from agentloom_runtime.memory.connection import connect

logger = logging.getLogger("agentloom-runtime.memory.message_index")

_lock = threading.Lock()
_matrix: np.ndarray | None = None
_meta: list[dict[str, Any]] | None = None
_model: str | None = None
_sync_mtime: float | None = None
_row_count: int = 0


def invalidate_message_embedding_index() -> None:
    global _matrix, _meta, _model, _sync_mtime, _row_count
    with _lock:
        _matrix = None
        _meta = None
        _model = None
        _sync_mtime = None
        _row_count = 0
    logger.info("[Message] embedding index invalidated")


_MAX_AGE_SECONDS = 3600
_loaded_at: float = 0.0


def update_message_chunks(message_id: str) -> None:
    """Replace one message's rows in the loaded index; no-op when it is not loaded.

    A full reload of ~8,000 rows took ~13 s and ran after every save, which put it
    on the critical path of the next answer. The loaded matrix is patched instead.
    """
    global _matrix, _meta
    with _lock:
        if _matrix is None or _meta is None or _model is None:
            return
        try:
            new_matrix, new_meta = _load_matrix(_model, message_id=message_id)
        except Exception as exc:                      # fall back to a lazy full reload
            logger.warning("[Message] incremental index update failed (%s); invalidating", exc)
            _reset_locked()
            return
        keep = [i for i, row in enumerate(_meta) if row["message_id"] != message_id]
        base = _matrix[keep] if _matrix.size else np.zeros((0, 0), dtype=np.float32)
        base_meta = [_meta[i] for i in keep]
        if new_meta:
            _matrix = new_matrix if base.size == 0 else np.vstack([base, new_matrix])
            _meta = base_meta + new_meta
        else:
            _matrix, _meta = base, base_meta
        _set_row_count()
        _refresh_sync_token_locked()
    logger.info("[Message] embedding index patched for %s (%s rows)", message_id, _row_count)


def _refresh_sync_token_locked() -> None:
    """Sync token after an in-place patch so the DB watermark does not force a full reload."""
    global _sync_mtime
    if not isinstance(_sync_mtime, tuple):
        return
    try:
        _sync_mtime = embeddings_sync_mtime("message", force_refresh=True)
    except TypeError:
        _sync_mtime = embeddings_sync_mtime("message")
    except Exception:
        pass


def _set_row_count() -> None:
    global _row_count
    _row_count = len(_meta or [])


def _reset_locked() -> None:
    global _matrix, _meta, _model, _sync_mtime, _row_count
    _matrix = None
    _meta = None
    _model = None
    _sync_mtime = None
    _row_count = 0


def _load_matrix(model: str, message_id: str | None = None) -> tuple[np.ndarray, list[dict[str, Any]]]:
    conn = connect()
    try:
        where = "me.embedding IS NOT NULL AND me.embedding_model = ?"
        params: tuple = (model,)
        if message_id:
            where += " AND me.message_id = ?"
            params = (model, message_id)
        rows = conn.execute(
            f"""
            SELECT me.id AS chunk_id, me.message_id, me.reply_id, me.chunk_type,
                   me.content, me.embedding,
                   m.title, m.reporter, m.recipient, m.category, m.severity,
                   m.status, m.project_id, m.task_id, m.created_at
            FROM message_embeddings me
            JOIN messages m ON m.id = me.message_id
            WHERE {where}
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    meta: list[dict[str, Any]] = []
    vectors: list[list[float]] = []
    for row in rows:
        try:
            embedding = row["embedding"]
            if isinstance(embedding, str):
                embedding = json.loads(embedding)
            if not embedding:
                continue
            meta.append(
                {
                    "chunk_id": row["chunk_id"],
                    "message_id": row["message_id"],
                    "reply_id": row["reply_id"],
                    "chunk_type": row["chunk_type"],
                    "content": row["content"],
                    "title": row["title"],
                    "reporter": row["reporter"],
                    "recipient": row["recipient"],
                    "category": row["category"],
                    "severity": row["severity"],
                    "status": row["status"],
                    "project_id": row["project_id"],
                    "task_id": row["task_id"],
                    "created_at": str(row["created_at"]) if row["created_at"] is not None else None,
                }
            )
            vectors.append(embedding)
        except Exception:
            continue

    if not vectors:
        return np.zeros((0, 0), dtype=np.float32), []

    matrix = np.array(vectors, dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    matrix /= norms + 1e-9
    return matrix, meta


def _matches_filters(row: dict[str, Any], filters: dict[str, Any]) -> bool:
    agent_name = filters.get("agent_name")
    if agent_name:
        agent = str(agent_name).lower()
        if agent not in {
            str(row.get("reporter") or "").lower(),
            str(row.get("recipient") or "").lower(),
        }:
            return False
    for key in ("project_id", "task_id", "category", "status"):
        value = filters.get(key)
        if value and str(row.get(key) or "") != str(value):
            return False
    return True


def _ensure_matrix(model: str | None = None) -> tuple[np.ndarray, list[dict[str, Any]]]:
    global _matrix, _meta, _model, _sync_mtime, _row_count, _loaded_at
    model = model or get_embedding_model()
    mtime = embeddings_sync_mtime("message")
    with _lock:
        if (
            _matrix is not None and _model == model and _sync_mtime == mtime
            and time.time() - _loaded_at < _MAX_AGE_SECONDS
        ):
            return _matrix, _meta or []

        matrix, meta = _load_matrix(model)
        _matrix = matrix
        _meta = meta
        _model = model
        _sync_mtime = mtime
        _loaded_at = time.time()
        _row_count = len(meta)
        logger.info("[Message] embedding index loaded: %s rows, model=%s", _row_count, model)
        return _matrix, _meta


def _managed_message_ids(meta: list[dict[str, Any]]) -> set[str]:
    """Messages that the business adapter manages; their vector copies may be stale.

    Checked on every read, including a warm vector cache, so a managed message is served only by
    the business reader (``core_mutations.search``), which checks permissions and freshness.
    """
    ids = list({row["message_id"] for row in meta})
    managed: set[str] = set()
    conn = connect()
    try:
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            marks = ",".join("?" for _ in batch)
            rows = conn.execute("SELECT source_id FROM business_versions WHERE source_kind = 'message' "
                                f"AND source_id IN ({marks})", batch).fetchall()
            managed.update(row["source_id"] for row in rows)
    finally:
        conn.close()
    return managed


def search_message_chunks_by_vector(
    query_vec: list[float],
    *,
    limit: int = 25,
    min_score: float = 0.0,
    filters: dict[str, Any] | None = None,
    model: str | None = None,
) -> list[tuple[dict[str, Any], float]]:
    """Return (meta, cosine score) sorted by score descending."""
    matrix, meta = _ensure_matrix(model)
    if matrix.size == 0 or not meta:
        return []

    filters = filters or {}
    managed = _managed_message_ids(meta) if os.environ.get("AGENTLOOM_BUSINESS_READS") == "1" else set()
    q = np.array(query_vec, dtype=np.float32)
    q /= np.linalg.norm(q) + 1e-9
    scores = matrix @ q

    top_idx = np.argsort(scores)[::-1]
    results: list[tuple[dict[str, Any], float]] = []
    seen_chunks: set[tuple[Any, Any, Any]] = set()
    for idx in top_idx:
        score = float(scores[idx])
        if score < min_score:
            break
        row = meta[int(idx)]
        if row["message_id"] in managed:
            continue
        if not _matches_filters(row, filters):
            continue
        dedupe_key = (row["message_id"], row["chunk_type"], row["reply_id"])
        if dedupe_key in seen_chunks:
            continue
        seen_chunks.add(dedupe_key)
        results.append((row, score))
        if len(results) >= limit:
            break
    return results

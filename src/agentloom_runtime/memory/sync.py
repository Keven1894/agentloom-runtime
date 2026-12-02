"""Invalidate in-process embedding indexes when their data changes, here or on another host.

An index keeps its matrix in memory and reloads it when the token from
``embeddings_sync_mtime(kind)`` changes. The token combines:

- the modification time of a marker file the local rebuild job writes
  (``register_embedding_sync_marker``), and
- a database watermark, ``(COUNT(*), MAX(updated_at))`` over the kind's table,
  cached for ``AGENTLOOM_INDEX_WATERMARK_TTL_S`` seconds (default 60), so a
  rebuild written into a shared database from another machine is noticed
  without a restart.

The watermark degrades cleanly: no table, no database, or an error gives the
file time alone. Ported from the reference deployment (where a rebuild from a
second workstation left the server's matrix stale until a manual restart).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("agentloom-runtime.memory.sync")

_SYNC_MARKERS: dict[str, Path] = {}
_DB_TABLES: dict[str, str] = {
    "kg": "knowledge_embeddings",
    "docshare": "docshare_embeddings",
    "message": "message_embeddings",
    "plan": "plan_embeddings",
}
DEFAULT_WATERMARK_TTL_S = 60.0

_wm_lock = threading.Lock()
_wm_cache: dict[str, tuple[float, Optional[tuple[int, str]]]] = {}


def register_embedding_sync_marker(kind: str, marker_path: Path | str) -> None:
    """Register a filesystem marker used to detect embedding rebuilds."""
    _SYNC_MARKERS[kind] = Path(marker_path)


def register_embedding_table(kind: str, table: Optional[str]) -> None:
    """Table whose watermark invalidates ``kind``; ``None`` turns the watermark off for it."""
    if table is None:
        _DB_TABLES.pop(kind, None)
    else:
        _DB_TABLES[kind] = table
    clear_watermark_cache()


def clear_embedding_sync_markers() -> None:
    """Remove all registered sync markers (mainly for tests)."""
    _SYNC_MARKERS.clear()


def clear_watermark_cache() -> None:
    with _wm_lock:
        _wm_cache.clear()


def _watermark_ttl_s() -> float:
    raw = os.environ.get("AGENTLOOM_INDEX_WATERMARK_TTL_S", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_WATERMARK_TTL_S


def _local_file_mtime(kind: str) -> Optional[float]:
    path = _SYNC_MARKERS.get(kind)
    if path is None or not path.is_file():
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _query_db_watermark(kind: str) -> Optional[tuple[int, str]]:
    table = _DB_TABLES.get(kind)
    if not table:
        return None
    try:
        from agentloom_runtime.memory.connection import connect, would_create_store

        if would_create_store():
            return None
        conn = connect()
        try:
            row = conn.execute(
                f"SELECT COUNT(*) AS n, MAX(updated_at) AS latest FROM {table} WHERE embedding IS NOT NULL"
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        count = int(row["n"] if hasattr(row, "keys") else row[0])
        latest = row["latest"] if hasattr(row, "keys") else row[1]
        return (count, str(latest or ""))
    except Exception as exc:  # noqa: BLE001 - no watermark is a valid answer
        logger.debug("[INDEX-SYNC] DB watermark skipped for %s: %s", kind, exc)
        return None


def db_watermark(kind: str, *, force_refresh: bool = False) -> Optional[tuple[int, str]]:
    """Cached ``(row_count, max_updated_at)`` of the kind's table, or ``None``."""
    ttl = _watermark_ttl_s()
    now = time.monotonic()
    with _wm_lock:
        cached = _wm_cache.get(kind)
        if not force_refresh and cached is not None and (now - cached[0]) < ttl:
            return cached[1]
    wm = _query_db_watermark(kind)
    with _wm_lock:
        _wm_cache[kind] = (time.monotonic(), wm)
    return wm


def embeddings_sync_mtime(kind: str, *, force_refresh: bool = False) -> Any:
    """Cache-invalidation token: the marker's mtime, combined with the DB watermark when there is one."""
    file_mtime = _local_file_mtime(kind)
    wm = db_watermark(kind, force_refresh=force_refresh)
    if wm is not None:
        return (file_mtime, wm)
    return file_mtime


def embeddings_sync_timestamp(kind: str) -> Optional[str]:
    path = _SYNC_MARKERS.get(kind)
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("timestamp")
    except Exception:
        return None

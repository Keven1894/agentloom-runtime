"""The shared engine of the Tier 2 and Tier 3 embedding writers.

``plan_sync`` (Tier 3, plan provenance) and ``message_sync`` (Tier 2, messages) differ in
*where chunks come from*. Everything after that is the same, and lives here:

* ``TableSpec``: a table's columns and its DDL for MySQL and for SQLite;
* ``load_existing``: the ``(content_hash, updated_at)`` of every stored row for a model;
* ``compute_diff``: insert / update / unchanged / delete, by content hash;
* ``embed_chunks``: batches through :func:`embed_texts`, or ``None`` vectors with ``no_embed``;
* ``apply_diff``: deletes and upserts in one transaction, rolled back on any error;
* ``rebuild``: the whole run, dry by default.

A chunk is any object with ``id``, ``content`` and ``content_hash``; the table spec says which
other attributes become columns. The connection and the driver are arguments, so a host with its
own database adapter uses the engine unchanged.

``scope`` (``{column: value}``) confines a run to the rows it names: the diff reads only those
rows, and deletes, ``reset`` and the counts carry the same predicate. Several writers can then
share one table, each owning its slice (the team table: one slice per instance). Scope columns
must also be written for each chunk, so they belong in ``TableSpec.columns`` too.

Behaviour is moved, not rewritten, from the reference deployment's two rebuild scripts.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from agentloom_runtime.memory.release_validation import CandidateError

BATCH_SIZE = 50
PAUSE_BETWEEN_BATCHES_S = 0.3


@dataclass(frozen=True)
class Column:
    """A column written for each chunk.

    ``value`` turns a chunk into the stored value (default: the attribute named ``name``);
    ``clamp`` fits a text value into a VARCHAR width, ending in an ellipsis, and passes ``None``.
    """

    name: str
    value: Optional[Callable[[Any], Any]] = None
    clamp: Optional[int] = None

    def of(self, chunk: Any) -> Any:
        raw = self.value(chunk) if self.value else getattr(chunk, self.name)
        return clamp_text(raw, self.clamp) if self.clamp else raw


@dataclass(frozen=True)
class TableSpec:
    table: str
    columns: tuple[Column, ...]          # everything written except the id, model, embedding and timestamps
    mysql_ddl: str
    sqlite_ddl: str
    mysql_indexes: tuple[str, ...] = ()
    sqlite_indexes: tuple[str, ...] = ()
    duplicate_index_marker: str = "Duplicate key name"

    def insert_columns(self) -> list[str]:
        return ["id", *[c.name for c in self.columns], "embedding", "embedding_model", "content_hash"]


def clamp_text(value: Optional[str], width: int) -> Optional[str]:
    """Fit a metadata field into its VARCHAR column; ``None`` passes through."""
    if value is None or len(value) <= width:
        return value
    return value[: width - 1].rstrip() + "…"


def _mysql(mysql: Optional[bool]) -> bool:
    if mysql is not None:
        return mysql
    from agentloom_runtime.db import is_mysql

    return is_mysql()


def ensure_table(conn: Any, spec: TableSpec, *, mysql: Optional[bool] = None) -> None:
    mysql = _mysql(mysql)
    conn.execute(spec.mysql_ddl if mysql else spec.sqlite_ddl)
    for sql in (spec.mysql_indexes if mysql else spec.sqlite_indexes):
        try:
            conn.execute(sql)
        except Exception as exc:  # noqa: BLE001 - an index that exists is fine
            if mysql and spec.duplicate_index_marker not in str(exc):
                raise
    conn.commit()


def _scope_sql(scope: Optional[Mapping[str, Any]]) -> tuple[str, list[Any]]:
    """`` AND col = ?`` for each scope column, and the values, in a stable order."""
    if not scope:
        return "", []
    cols = sorted(scope)
    for col in cols:
        if not col.isidentifier():
            raise ValueError(f"scope column {col!r} is not a plain column name")
    return "".join(f" AND {col} = ?" for col in cols), [scope[col] for col in cols]


def load_existing(conn: Any, spec: TableSpec, model: str,
                  scope: Optional[Mapping[str, Any]] = None) -> dict[str, tuple[str, Optional[str]]]:
    """``{id: (content_hash, updated_at)}`` for the rows stored under ``model`` (and ``scope``); empty if no table yet."""
    where, params = _scope_sql(scope)
    try:
        rows = conn.execute(
            f"SELECT id, content_hash, updated_at FROM {spec.table} WHERE embedding_model = ?{where}",
            (model, *params),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        error = str(exc).lower()
        if "no such table" in error or "doesn't exist" in error:
            return {}
        raise
    return {row["id"]: (row["content_hash"], row["updated_at"]) for row in rows}


@dataclass
class Diff:
    to_insert: list[Any] = field(default_factory=list)
    to_update: list[Any] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    to_delete: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, int]:
        return {"insert": len(self.to_insert), "update": len(self.to_update),
                "unchanged": len(self.unchanged), "delete": len(self.to_delete)}


def compute_diff(chunks: Sequence[Any], existing: dict[str, tuple[str, Optional[str]]]) -> Diff:
    diff = Diff()
    seen: set[str] = set()
    for chunk in chunks:
        seen.add(chunk.id)
        if chunk.id not in existing:
            diff.to_insert.append(chunk)
        elif existing[chunk.id][0] != chunk.content_hash:
            diff.to_update.append(chunk)
        else:
            diff.unchanged.append(chunk.id)
    diff.to_delete = [old for old in existing if old not in seen]
    return diff


def embed_chunks(chunks: Sequence[Any], *, no_embed: bool, model: str,
                 embed: Optional[Callable[..., list[list[float]]]] = None,
                 log: Callable[[str], None] = print,
                 strict_dimensions: Optional[int] = None) -> dict[str, Optional[str]]:
    """``{chunk id: JSON vector}``; ``None`` for every chunk with ``no_embed``."""
    if strict_dimensions is not None and (no_embed or strict_dimensions <= 0):
        raise CandidateError("Release candidates require vectors with a positive dimension")
    if no_embed:
        return {c.id: None for c in chunks}
    if embed is None:
        from agentloom_runtime.memory.embedding_provider import embed_texts as embed
    out: dict[str, Optional[str]] = {}
    for start in range(0, len(chunks), BATCH_SIZE):
        batch = chunks[start:start + BATCH_SIZE]
        vectors = embed([c.content for c in batch], model=model)
        if strict_dimensions is not None:
            if len(vectors) != len(batch):
                raise CandidateError("Release embedding count does not match the batch")
            if not all(valid_vector(vector, strict_dimensions) for vector in vectors):
                raise CandidateError("Release embedding is empty, invalid, or has the wrong dimension")
        for chunk, vector in zip(batch, vectors):
            out[chunk.id] = json.dumps(vector)
        log(f"  embedded {start + len(batch)}/{len(chunks)}")
        if start + BATCH_SIZE < len(chunks):
            time.sleep(PAUSE_BETWEEN_BATCHES_S)
    return out


def valid_vector(vector: Any, dimension: int) -> bool:
    if not isinstance(vector, (list, tuple)) or len(vector) != dimension:
        return False
    try:
        return all(type(value) in (int, float) and math.isfinite(value) for value in vector) and any(vector)
    except OverflowError:
        return False


def apply_diff(conn: Any, spec: TableSpec, diff: Diff, embeddings: dict[str, Optional[str]], model: str,
               *, mysql: Optional[bool] = None, scope: Optional[Mapping[str, Any]] = None,
               commit: bool = True) -> None:
    """Delete stale rows and upsert changed ones in one transaction.

    ``commit=False`` leaves the transaction open for the caller to add its own writes and commit
    them together; on an error the transaction is still rolled back here.
    """
    mysql = _mysql(mysql)
    now = datetime.now().isoformat()
    cols = spec.insert_columns()
    names = ", ".join([*cols, "created_at", "updated_at"])
    marks = ", ".join("?" * (len(cols) + 2))
    updates = ", ".join(f"{c} = VALUES({c})" for c in cols[1:]) + ", updated_at = VALUES(updated_at)"
    where, params = _scope_sql(scope)
    try:
        if spec.table in {"knowledge_embeddings", "plan_embeddings"}:
            from agentloom_runtime.kg.store_owner import refuse_legacy_owner_write
            refuse_legacy_owner_write(conn, lock=True)
        if diff.to_delete:
            marks_del = ",".join("?" * len(diff.to_delete))
            conn.execute(f"DELETE FROM {spec.table} WHERE id IN ({marks_del}) AND embedding_model = ?{where}",
                         [*diff.to_delete, model, *params])
        for chunk in [*diff.to_insert, *diff.to_update]:
            values = (
                chunk.id,
                *[c.of(chunk) for c in spec.columns],
                embeddings.get(chunk.id),
                model,
                chunk.content_hash,
                now,
                now,
            )
            if mysql:
                conn.execute(f"INSERT INTO {spec.table} ({names}) VALUES ({marks}) ON DUPLICATE KEY UPDATE {updates}", values)
            else:
                conn.execute(f"INSERT OR REPLACE INTO {spec.table} ({names}) VALUES ({marks})", values)
        if commit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise


@dataclass
class RebuildResult:
    committed: bool
    diff: Diff
    total_chunks: int
    rows: Optional[int] = None
    with_embedding: Optional[int] = None


def rebuild(conn: Any, spec: TableSpec, chunks: Sequence[Any], *, model: str, commit: bool = False,
            reset: bool = False, no_embed: bool = False, mysql: Optional[bool] = None,
            embed: Optional[Callable[..., list[list[float]]]] = None,
            log: Callable[[str], None] = print,
            scope: Optional[Mapping[str, Any]] = None) -> RebuildResult:
    """Bring ``spec.table`` (or the ``scope`` slice of it) in line with ``chunks``. A dry run (the default) writes nothing."""
    where, params = _scope_sql(scope)
    if commit:
        if spec.table in {"knowledge_embeddings", "plan_embeddings"}:
            from agentloom_runtime.kg.store_owner import refuse_legacy_owner_write
            refuse_legacy_owner_write(conn)
        ensure_table(conn, spec, mysql=mysql)
    if reset and commit:
        if spec.table in {"knowledge_embeddings", "plan_embeddings"}:
            refuse_legacy_owner_write(conn, lock=True)
        conn.execute(f"DELETE FROM {spec.table} WHERE embedding_model = ?{where}", (model, *params))
        conn.commit()
        existing: dict[str, tuple[str, Optional[str]]] = {}
    else:
        existing = load_existing(conn, spec, model, scope)
    diff = compute_diff(chunks, existing)
    s = diff.summary()
    log(f"Existing rows: {len(existing)}")
    log(f"Diff: insert={s['insert']} update={s['update']} unchanged={s['unchanged']} delete={s['delete']}")
    if not commit:
        log("DRY-RUN: no writes performed.")
        return RebuildResult(False, diff, len(chunks))
    to_embed = [*diff.to_insert, *diff.to_update]
    embeddings = embed_chunks(to_embed, no_embed=no_embed, model=model, embed=embed, log=log) if to_embed else {}
    apply_diff(conn, spec, diff, embeddings, model, mysql=mysql, scope=scope)
    rows = conn.execute(f"SELECT COUNT(*) AS c FROM {spec.table} WHERE embedding_model = ?{where}",
                        (model, *params)).fetchone()["c"]
    withv = conn.execute(f"SELECT COUNT(*) AS c FROM {spec.table} WHERE embedding_model = ?{where} "
                         "AND embedding IS NOT NULL", (model, *params)).fetchone()["c"]
    log(f"DONE: rows={rows} with_embedding={withv}")
    return RebuildResult(True, diff, len(chunks), rows, withv)


def write_report(path: Path, result: RebuildResult, *, model: str, target: str,
                 row_of: Callable[[Any], dict[str, Any]]) -> None:
    payload = {
        "timestamp": datetime.now().isoformat(),
        "committed": result.committed,
        "db_target": target,
        "embedding_model": model,
        "summary": result.diff.summary(),
        "total_chunks": result.total_chunks,
        "to_insert": [row_of(c) for c in result.diff.to_insert],
        "to_update": [row_of(c) for c in result.diff.to_update],
        "to_delete": result.diff.to_delete,
        "unchanged_count": len(result.diff.unchanged),
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

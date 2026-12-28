"""Tier 2: message embeddings (``message_embeddings``), from a messages table and its replies.

    python -m agentloom_runtime.memory.message_sync [--root DIR] [--commit] [--reset] [--no-embed]

Each message becomes one chunk (id ``msg:<message id>:message``); each reply long enough to be
worth retrieving becomes another (``msg:<message id>:reply:<reply id>``). An automatic reply needs
more text than a human one, because the short ones are acknowledgements.

``collect_message_chunks`` reads the schema the reference deployment uses: ``messages`` (id, reporter,
recipient, title, description, category, severity, status, context, task_id, project_id, package_id,
created_at, updated_at) and ``message_replies`` (id, message_id, author, note, created_at,
auto_generated). A deployment whose messages live elsewhere passes its own ``source`` to
``sync_messages``: any callable ``(conn, message_id) -> list[MessageChunk]``. The diff, the embedding
and the write are the same either way (:mod:`agentloom_runtime.memory.embedding_sync`).

The reader side is :mod:`agentloom_runtime.memory.message_index`. Behaviour is moved, not
rewritten, from the reference deployment's message-embedding scripts, whose chunk ids and content
hashes it reproduces exactly (checked against that deployment's messages).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from agentloom_runtime.console import use_utf8
from agentloom_runtime.memory.embedding_sync import (
    Column,
    RebuildResult,
    TableSpec,
    rebuild,
    write_report,
)

MIN_REPLY_CHARS = 80
MIN_AUTO_REPLY_CHARS = 240
MAX_CONTENT_CHARS = 6000

# The only context keys that are copied into a message's embedded text.
CONTEXT_KEYS = ("project_id", "task_id", "package_id", "deliverable", "decision", "status", "summary",
                "error", "path", "url")

MESSAGE_SPEC = TableSpec(
    table="message_embeddings",
    columns=(
        Column("message_id"),
        Column("reply_id"),
        Column("chunk_type"),
        Column("content"),
    ),
    mysql_ddl="""
        CREATE TABLE IF NOT EXISTS message_embeddings (
            id VARCHAR(191) PRIMARY KEY,
            message_id VARCHAR(191) NOT NULL,
            reply_id VARCHAR(191),
            chunk_type VARCHAR(64) NOT NULL,
            content LONGTEXT NOT NULL,
            embedding JSON,
            embedding_model VARCHAR(191) NOT NULL,
            content_hash CHAR(64) NOT NULL,
            created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
    sqlite_ddl="""
        CREATE TABLE IF NOT EXISTS message_embeddings (
            id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            reply_id TEXT,
            chunk_type TEXT NOT NULL,
            content TEXT NOT NULL,
            embedding TEXT,
            embedding_model TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """,
    mysql_indexes=tuple(f"CREATE INDEX idx_msg_emb_{n} ON message_embeddings({c})"
                        for n, c in (("message", "message_id"), ("reply", "reply_id"), ("type", "chunk_type"),
                                     ("model", "embedding_model"), ("hash", "content_hash"))),
    sqlite_indexes=tuple(f"CREATE INDEX IF NOT EXISTS idx_msg_emb_{n} ON message_embeddings({c})"
                         for n, c in (("message", "message_id"), ("reply", "reply_id"), ("type", "chunk_type"),
                                      ("model", "embedding_model"), ("hash", "content_hash"))),
)


@dataclass(frozen=True)
class MessageChunk:
    id: str
    message_id: str
    reply_id: Optional[str]
    chunk_type: str
    content: str

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()

    def report_row(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("content", None)
        data["content_hash"] = self.content_hash
        data["content_len"] = len(self.content)
        return data


MessageSource = Callable[[Any, Optional[str]], list[MessageChunk]]


def _clip(text: str, limit: int = MAX_CONTENT_CHARS) -> str:
    text = text.strip()
    if len(text) > limit:
        return text[:limit] + "\n\n...(truncated)"
    return text


def format_context(context_raw: Any) -> str:
    """The allow-listed scalar fields of a message's JSON context, one ``key: value`` per line."""
    if not context_raw:
        return ""
    if isinstance(context_raw, str):
        try:
            context = json.loads(context_raw)
        except json.JSONDecodeError:
            return ""
    elif isinstance(context_raw, dict):
        context = context_raw
    else:
        return ""
    lines = []
    for key in CONTEXT_KEYS:
        value = context.get(key)
        if isinstance(value, (str, int, float, bool)) and str(value).strip():
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


def message_content(row: Any) -> str:
    parts = [
        f"Message ID: {row['id']}",
        f"Title: {row['title']}",
        f"Reporter: {row['reporter']}",
        f"Recipient: {row['recipient'] or ''}",
        f"Category: {row['category']}",
        f"Severity: {row['severity']}",
        f"Project: {row['project_id'] or ''}",
        f"Task: {row['task_id'] or ''}",
        "",
        row["description"] or "",
    ]
    context = format_context(row["context"])
    if context:
        parts.extend(["", "Selected context:", context])
    return _clip("\n".join(str(part) for part in parts if part is not None))


def reply_content(row: Any) -> str:
    parts = [
        f"Message ID: {row['message_id']}",
        f"Reply ID: {row['reply_id']}",
        f"Parent title: {row['title']}",
        f"Reply author: {row['author']}",
        "",
        row["note"] or "",
    ]
    return _clip("\n".join(str(part) for part in parts if part is not None))


def collect_message_chunks(conn: Any, message_id: Optional[str] = None, *, min_reply_chars: int = MIN_REPLY_CHARS,
                           min_auto_reply_chars: int = MIN_AUTO_REPLY_CHARS) -> list[MessageChunk]:
    """Chunks for every message (or one) and for each reply long enough to keep."""
    params: list[Any] = []
    where = ""
    if message_id:
        where = "WHERE id = ?"
        params.append(message_id)
    message_rows = conn.execute(
        f"""
        SELECT id, reporter, recipient, title, description, category, severity,
               status, context, task_id, project_id, package_id, created_at, updated_at
        FROM messages
        {where}
        ORDER BY created_at ASC
        """,
        params,
    ).fetchall()
    chunks = [
        MessageChunk(id=f"msg:{row['id']}:message", message_id=row["id"], reply_id=None, chunk_type="message",
                     content=message_content(row))
        for row in message_rows
        if (row["title"] or row["description"])
    ]
    reply_params: list[Any] = []
    reply_where = ""
    if message_id:
        reply_where = "WHERE r.message_id = ?"
        reply_params.append(message_id)
    reply_rows = conn.execute(
        f"""
        SELECT r.id AS reply_id, r.message_id, r.author, r.note, r.created_at,
               r.auto_generated, m.title
        FROM message_replies r
        JOIN messages m ON m.id = r.message_id
        {reply_where}
        ORDER BY r.created_at ASC
        """,
        reply_params,
    ).fetchall()
    for row in reply_rows:
        note = (row["note"] or "").strip()
        threshold = min_auto_reply_chars if row["auto_generated"] else min_reply_chars
        if len(note) < threshold:
            continue
        chunks.append(
            MessageChunk(id=f"msg:{row['message_id']}:reply:{row['reply_id']}", message_id=row["message_id"],
                         reply_id=str(row["reply_id"]), chunk_type="reply", content=reply_content(row))
        )
    return chunks


def sync_messages(conn: Any, *, model: str, commit: bool = False, reset: bool = False, no_embed: bool = False,
                  message_id: Optional[str] = None, limit: Optional[int] = None, source: Optional[MessageSource] = None,
                  mysql: Optional[bool] = None, embed: Any = None, log: Any = print) -> RebuildResult:
    """Bring ``message_embeddings`` in line with the messages. Dry by default."""
    chunks = (source or collect_message_chunks)(conn, message_id)
    if limit:
        chunks = chunks[:limit]
    log(f"Chunks: {len(chunks)}")
    return rebuild(conn, MESSAGE_SPEC, chunks, model=model, commit=commit, reset=reset, no_embed=no_embed,
                   mysql=mysql, embed=embed, log=log)


def main(argv: Optional[list[str]] = None) -> int:
    use_utf8()
    ap = argparse.ArgumentParser(description="Rebuild message embeddings.")
    ap.add_argument("--root", default=".", help="instance root (default: the current directory)")
    ap.add_argument("--commit", action="store_true", help="actually write")
    ap.add_argument("--reset", action="store_true", help="delete current rows for this model first")
    ap.add_argument("--no-embed", action="store_true", help="write rows with NULL embeddings")
    ap.add_argument("--message-id", help="only this message")
    ap.add_argument("--limit", type=int, help="limit chunks, for smoke tests")
    ap.add_argument("--report", help="write a JSON report here")
    args = ap.parse_args(argv)

    from agentloom_runtime.config import load_env
    from agentloom_runtime.db import connect, get_database_settings
    from agentloom_runtime.memory.embedding_provider import get_embedding_model

    root = Path(args.root).resolve()
    load_env(root)
    model = get_embedding_model()
    settings = get_database_settings()
    target = (f"mysql://{settings.host}:{settings.port}/{settings.database}" if settings.driver == "mysql"
              else f"sqlite://{settings.path}")
    print("=== Message Embedding Sync ===")
    print(f"DB:    {target}\nModel: {model}\nMode:  {'COMMIT' if args.commit else 'DRY-RUN'}")
    conn = connect()
    try:
        result = sync_messages(conn, model=model, commit=args.commit, reset=args.reset, no_embed=args.no_embed,
                               message_id=args.message_id, limit=args.limit)
    finally:
        conn.close()
    if args.report:
        write_report(Path(args.report), result, model=model, target=target, row_of=lambda c: c.report_row())
        print(f"  report: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

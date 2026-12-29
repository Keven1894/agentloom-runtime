"""Tier 3: plan provenance embeddings (``plan_embeddings``), from a folder of Markdown plans.

    python -m agentloom_runtime.memory.plan_sync [--root DIR] [--commit] [--reset] [--no-embed]

A *plan* is a Markdown file under a plans folder (default ``docs/plan``). Its first path segment
names its lifecycle (``todo``, ``completed``, ``learning``, ``checkpoints``, ``archive``; anything
else is ``root``). Header lines such as ``**Status:** ...``, ``Owner:``, ``Date:``, ``Tags:``,
``Project ID:``, ``Task ID:``, ``Message ID:`` and ``Promoted To:`` become columns, and a
``Superseded by`` / ``Closed by`` line names the plan that replaces this one. Long plans are
chunked by section with the same chunker as every other memory pipeline
(:mod:`agentloom_runtime.memory.chunking`); a plan that fits in one chunk keeps its unsuffixed id.

The reader side is :mod:`agentloom_runtime.memory.plan_index`. Both agree on the table below.
Behaviour is moved, not rewritten, from the reference deployment's plan-memory scripts, whose
chunk ids and content hashes it reproduces exactly (checked against that deployment's plans).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from agentloom_runtime.console import use_utf8
from agentloom_runtime.memory.chunking import chunk_id, chunk_markdown
from agentloom_runtime.memory.embedding_sync import (
    Column,
    RebuildResult,
    TableSpec,
    rebuild,
    write_report,
)

from agentloom_runtime.memory.release_validation import CandidateError, CandidateSources, validate_candidate_ids

DEFAULT_LIFECYCLES = {
    "todo": "todo",
    "completed": "completed",
    "learning": "learning",
    "checkpoints": "checkpoint",
    "archive": "archive",
}

PLAN_SPEC = TableSpec(
    table="plan_embeddings",
    columns=(
        Column("path"),
        Column("title", clamp=512),
        Column("lifecycle"),
        # Some plans write a prose sentence after "**Status**:"; the column is VARCHAR(128).
        # The full value is kept in metadata_json.
        Column("status", clamp=128),
        Column("owner", clamp=191),
        Column("project_id", clamp=191),
        Column("task_id", clamp=191),
        Column("message_id", clamp=191),
        Column("tags", value=lambda c: json.dumps(c.tags)),
        Column("content"),
        Column("metadata_json",
               value=lambda c: json.dumps(c.registry_row("embedded" if c.embedded else "missing_embedding"),
                                          ensure_ascii=False)),
    ),
    mysql_ddl="""
        CREATE TABLE IF NOT EXISTS plan_embeddings (
            id VARCHAR(191) PRIMARY KEY,
            path VARCHAR(512) NOT NULL,
            title VARCHAR(512),
            lifecycle VARCHAR(64),
            status VARCHAR(128),
            owner VARCHAR(191),
            project_id VARCHAR(191),
            task_id VARCHAR(191),
            message_id VARCHAR(191),
            tags JSON,
            content LONGTEXT NOT NULL,
            embedding JSON,
            embedding_model VARCHAR(191) NOT NULL,
            content_hash CHAR(64) NOT NULL,
            metadata_json JSON,
            created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
    sqlite_ddl="""
        CREATE TABLE IF NOT EXISTS plan_embeddings (
            id TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            title TEXT,
            lifecycle TEXT,
            status TEXT,
            owner TEXT,
            project_id TEXT,
            task_id TEXT,
            message_id TEXT,
            tags TEXT,
            content TEXT NOT NULL,
            embedding TEXT,
            embedding_model TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            metadata_json TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """,
    mysql_indexes=tuple(
        f"CREATE INDEX idx_plan_emb_{name} ON plan_embeddings({col})"
        for name, col in (("path", "path"), ("lifecycle", "lifecycle"), ("status", "status"), ("owner", "owner"),
                          ("project", "project_id"), ("task", "task_id"), ("model", "embedding_model"),
                          ("hash", "content_hash"))
    ),
    sqlite_indexes=tuple(
        f"CREATE INDEX IF NOT EXISTS idx_plan_emb_{name} ON plan_embeddings({col})"
        for name, col in (("path", "path"), ("lifecycle", "lifecycle"), ("status", "status"), ("owner", "owner"),
                          ("project", "project_id"), ("task", "task_id"), ("model", "embedding_model"),
                          ("hash", "content_hash"))
    ),
)


@dataclass(frozen=True)
class PlanLayout:
    """Where plans live and how their folders are read."""

    repo_root: Path
    plan_dir: str = "docs/plan"
    generated_names: tuple[str, ...] = ("plan_registry.json", "plan_registry.md")
    lifecycles: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LIFECYCLES))

    @property
    def plan_root(self) -> Path:
        return self.repo_root / self.plan_dir


@dataclass
class PlanChunk:
    id: str
    path: str
    title: str
    date: Optional[str]
    status: Optional[str]
    owner: Optional[str]
    lifecycle: str
    tags: list[str]
    project_id: Optional[str]
    task_id: Optional[str]
    message_id: Optional[str]
    durable_knowledge: bool
    promoted_to: Optional[str]
    content: str
    updated_at: str
    # Which slice of the document this row is. A document that fits in one chunk is (0, 1).
    chunk_index: int = 0
    chunk_total: int = 1
    # The plan that replaces this one, read from a "Superseded by" or "Closed by" line.
    # Ranking reads it; it is never inferred from wording.
    superseded_by: Optional[str] = None
    embedded: bool = False  # set while writing, so metadata_json says whether a vector was stored

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()

    def registry_row(self, embedding_status: str = "unknown") -> dict[str, Any]:
        row = asdict(self)
        row.pop("content", None)
        row.pop("embedded", None)
        row["content_hash"] = self.content_hash
        row["embedding_status"] = embedding_status
        return row


# --- reading a plan -----------------------------------------------------------------

def _field(text: str, name: str) -> Optional[str]:
    for pattern in (rf"^\*\*{re.escape(name)}:\*\*\s*(.+?)\s*$",
                    rf"^{re.escape(name)}:\s*(.+?)\s*$",
                    rf"^{re.escape(name.lower())}:\s*(.+?)\s*$"):
        match = re.search(pattern, text, re.MULTILINE)
        if match:
            value = match.group(1).strip().strip("`")
            return value or None
    return None


def _title(path: Path, text: str) -> str:
    match = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
    if match:
        return match.group(1).strip()
    return path.stem.replace("-", " ").replace("_", " ").title()


def _lifecycle(layout: PlanLayout, rel_path: str) -> str:
    return layout.lifecycles.get(rel_path.split("/", 1)[0], "root")


def _date(path: Path, text: str) -> Optional[str]:
    explicit = _field(text, "Date")
    if explicit:
        return explicit
    match = re.search(r"(20\d{2}-\d{2}-\d{2})", path.name)
    return match.group(1) if match else None


def _tags(rel_path: str, title: str, text: str) -> list[str]:
    tags: set[str] = set()
    explicit = _field(text, "Tags")
    if explicit:
        for item in re.split(r"[,;\s]+", explicit):
            if item:
                tags.add(item.strip("#").lower())
    for part in Path(rel_path).parts[:-1]:
        tags.add(part.lower())
    for word in re.findall(r"[A-Za-z][A-Za-z0-9-]{3,}", f"{Path(rel_path).stem} {title}"):
        tags.add(word.lower())
    return sorted(tags)[:20]


def _successor(layout: PlanLayout, text: str) -> Optional[str]:
    """A header line naming the replacing plan. Mentions in prose do not count."""
    prefix = re.escape(layout.plan_dir.strip("/"))
    pattern = re.compile(
        r"^\*{0,2}(?:Superseded by|Closed by|Replaced by)\*{0,2}:?\*{0,2}\s*"
        rf"\[?`?(?:\.\./)*(?:{prefix}/)?((?:todo|completed|complete|archive)/[^\s`)\]]+\.md)",
        re.IGNORECASE | re.MULTILINE,
    )
    match = pattern.search(text)
    return f"{layout.plan_dir.strip('/')}/{match.group(1)}" if match else None


def _first_match(pattern: str, text: str) -> Optional[str]:
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(1) if match else None


def plan_files(layout: PlanLayout) -> list[Path]:
    return [p for p in sorted(layout.plan_root.rglob("*.md"))
            if p.name not in layout.generated_names and p.name.lower() != "readme.md"]


def _plan_document(layout: PlanLayout, md_path: Path, *, strict: bool = False) -> tuple[dict[str, Any], str, list[str]]:
    """Metadata, the whole-document body, and the document's chunk bodies.

    The header is passed to ``chunk_markdown`` as the title, so a chunk retrieved on its own still
    names the plan and its path: a plan fragment is otherwise hard to place in time.
    """
    rel_path = md_path.relative_to(layout.repo_root).as_posix()
    plan_rel = md_path.relative_to(layout.plan_root).as_posix()
    text = md_path.read_text(encoding="utf-8", errors="strict" if strict else "replace")
    if strict and not text.strip():
        raise CandidateError(f"Blank plan source: {rel_path}")
    title = _title(md_path, text)
    lifecycle = _lifecycle(layout, plan_rel)
    header = f"Plan: {title}\nPath: {rel_path}\nLifecycle: {lifecycle}"
    fields: dict[str, Any] = {
        "id": f"plan:{hashlib.sha1(rel_path.encode('utf-8')).hexdigest()[:24]}",
        "path": rel_path,
        "title": title,
        "date": _date(md_path, text),
        "status": _field(text, "Status"),
        "owner": _field(text, "Owner"),
        "lifecycle": lifecycle,
        "tags": _tags(plan_rel, title, text),
        "project_id": _field(text, "Project ID") or _first_match(r"\b(project[-_:][A-Za-z0-9_.-]+)\b", text),
        "task_id": _field(text, "Task ID") or _first_match(r"\b(task[-_:][A-Za-z0-9_.-]+)\b", text),
        "message_id": _field(text, "Message ID") or _first_match(r"\b(MSG-\d+)\b", text),
        "durable_knowledge": bool(re.search(r"durable_knowledge\s*:\s*true", text, re.IGNORECASE)),
        "promoted_to": _field(text, "Promoted To"),
        "updated_at": datetime.fromtimestamp(md_path.stat().st_mtime).isoformat(),
        "superseded_by": _successor(layout, text),
    }
    # The whole document as one body, which is what a plan that fits in a single chunk has always
    # been embedded as. Reproduced verbatim rather than taken from ``chunk_markdown``, which strips:
    # almost every Markdown file ends in a newline, so routing short plans through the chunker would
    # change every one of their content hashes to say nothing at all.
    whole = f"{header}\n\n{text}"
    parts = chunk_markdown(header, text) or [whole]
    if len(parts) == 1:
        parts = [whole]
    return fields, whole, parts


def collect_plan_documents(layout: PlanLayout) -> list[PlanChunk]:
    """One entry per plan document: the registry's view. A long plan is listed once."""
    documents = []
    for md_path in plan_files(layout):
        fields, whole, parts = _plan_document(layout, md_path)
        # Hash the whole document, not its first chunk: an edit in a later section is still a change.
        documents.append(PlanChunk(**fields, content=whole, chunk_total=len(parts)))
    return documents


def collect_plan_chunks(layout: PlanLayout) -> list[PlanChunk]:
    """One entry per embedded row: what ``plan_embeddings`` holds."""
    chunks: list[PlanChunk] = []
    for md_path in plan_files(layout):
        fields, _whole, parts = _plan_document(layout, md_path)
        chunks.extend(_plan_chunks(fields, parts))
    return chunks


def _plan_chunks(fields: dict[str, Any], parts: list[str]) -> list[PlanChunk]:
    # A plan that fits in one chunk keeps its original unsuffixed id and content.
    return [
        PlanChunk(**{**fields, "id": chunk_id(fields["id"], index)}, content=body,
                  chunk_index=index, chunk_total=len(parts))
        for index, body in enumerate(parts)
    ]


def collect_plan_candidate(
    sources: CandidateSources,
    plan_paths: Collection[str],
    *,
    plan_dir: str = "docs/plan",
    previous_ids: Collection[str] = (),
    approved_deletions: Collection[str] = (),
) -> tuple[list[PlanChunk], list[PlanChunk]]:
    """Build plan registry documents and embedding rows from the same approved files."""
    layout = PlanLayout(repo_root=sources.root.resolve(), plan_dir=plan_dir)
    plan_root = layout.plan_root
    if not plan_root.is_relative_to(layout.repo_root) or ".." in Path(plan_dir).parts:
        raise CandidateError(f"Plan directory is outside the source tree: {plan_dir}")
    documents: list[PlanChunk] = []
    chunks: list[PlanChunk] = []
    for name in sorted(plan_paths):
        path = sources.require(name)
        if (not path.is_relative_to(plan_root) or path.suffix != ".md"
                or path.name in layout.generated_names or path.name.lower() == "readme.md"):
            raise CandidateError(f"Invalid candidate plan: {name}")
        fields, whole, parts = _plan_document(layout, path, strict=True)
        documents.append(PlanChunk(**fields, content=whole, chunk_total=len(parts)))
        chunks.extend(_plan_chunks(fields, parts))
    validate_candidate_ids(
        (chunk.id for chunk in chunks),
        previous_ids=previous_ids,
        approved_deletions=approved_deletions,
        layer="plan",
    )
    return documents, chunks


def rollup_status(documents: list[PlanChunk], chunk_status: dict[str, str]) -> dict[str, str]:
    """Roll per-chunk status up to the document: a plan is only as indexed as its least-indexed chunk."""
    rolled = {}
    for document in documents:
        statuses = [chunk_status.get(chunk_id(document.id, i), "unknown") for i in range(max(1, document.chunk_total))]
        rolled[document.id] = next((s for s in statuses if s != "embedded"), "embedded")
    return rolled


def write_registry(layout: PlanLayout, documents: list[PlanChunk], embedding_status: Optional[dict[str, str]] = None) -> None:
    """The generated ``plan_registry.json`` and ``.md`` beside the plans."""
    embedding_status = embedding_status or {}
    rows = [d.registry_row(embedding_status.get(d.id, "unknown")) for d in documents]
    payload: dict[str, Any] = {"generated_at": datetime.now().isoformat(), "source_root": layout.plan_dir,
                               "total": len(rows), "by_lifecycle": {}, "plans": rows}
    for row in rows:
        payload["by_lifecycle"][row["lifecycle"]] = payload["by_lifecycle"].get(row["lifecycle"], 0) + 1
    (layout.plan_root / "plan_registry.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                                                          encoding="utf-8")
    lines = ["# Plan Registry", "", f"Generated: {payload['generated_at']}", "",
             f"This generated registry indexes `{layout.plan_dir}/` as provenance memory. "
             "It is separate from the curated KG.", "", "## Counts", ""]
    for lifecycle, count in sorted(payload["by_lifecycle"].items()):
        lines.append(f"- `{lifecycle}`: {count}")
    lines.extend(["", "## Recent Plans", ""])
    for row in sorted(rows, key=lambda r: r.get("date") or "", reverse=True)[:50]:
        lines.append(f"- `{row['path']}` - {row['title']} ({row['lifecycle']}, {row.get('status') or 'unknown'})")
    (layout.plan_root / "plan_registry.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- running -----------------------------------------------------------------------

def sync_plans(conn: Any, layout: PlanLayout, *, model: str, commit: bool = False, reset: bool = False,
               no_embed: bool = False, limit: Optional[int] = None, mysql: Optional[bool] = None,
               embed: Any = None, registry: bool = False, log: Any = print) -> RebuildResult:
    """Bring ``plan_embeddings`` in line with the plans folder. Dry by default."""
    if registry:
        from agentloom_runtime.kg.store_owner import guard_legacy_catalog
        guard_legacy_catalog(conn)
    chunks = collect_plan_chunks(layout)
    documents = collect_plan_documents(layout) if registry else []
    if limit:
        chunks = chunks[:limit]
    log(f"Plans: {len(documents) or len({c.path for c in chunks})}  Chunks: {len(chunks)}")
    for chunk in chunks:
        chunk.embedded = not no_embed
    result = rebuild(conn, PLAN_SPEC, chunks, model=model, commit=commit, reset=reset, no_embed=no_embed,
                     mysql=mysql, embed=embed, log=log)
    if registry:
        guard_legacy_catalog(conn)
        missing = {c.id for c in result.diff.to_insert}
        write_registry(layout, documents, rollup_status(
            documents, {c.id: "pending" if (not commit and c.id in missing) else "embedded" for c in chunks}))
    return result


def main(argv: Optional[list[str]] = None) -> int:
    use_utf8()
    ap = argparse.ArgumentParser(description="Rebuild plan provenance embeddings.")
    ap.add_argument("--root", default=".", help="instance root (default: the current directory)")
    ap.add_argument("--plan-dir", default="docs/plan", help="plans folder, relative to the root")
    ap.add_argument("--commit", action="store_true", help="actually write")
    ap.add_argument("--reset", action="store_true", help="delete current rows for this model first")
    ap.add_argument("--no-embed", action="store_true", help="write rows with NULL embeddings")
    ap.add_argument("--limit", type=int, help="limit chunks, for smoke tests")
    ap.add_argument("--registry", action="store_true", help="also write plan_registry.json and .md")
    ap.add_argument("--report", help="write a JSON report here")
    args = ap.parse_args(argv)

    from agentloom_runtime.config import load_env
    from agentloom_runtime.db import connect, get_database_settings
    from agentloom_runtime.memory.embedding_provider import get_embedding_model

    root = Path(args.root).resolve()
    load_env(root)
    layout = PlanLayout(repo_root=root, plan_dir=args.plan_dir)
    model = get_embedding_model()
    settings = get_database_settings()
    target = (f"mysql://{settings.host}:{settings.port}/{settings.database}" if settings.driver == "mysql"
              else f"sqlite://{settings.path}")
    print("=== Plan Provenance Embedding Sync ===")
    print(f"Root:  {root}\nDB:    {target}\nModel: {model}\nMode:  {'COMMIT' if args.commit else 'DRY-RUN'}")
    conn = connect()
    try:
        result = sync_plans(conn, layout, model=model, commit=args.commit, reset=args.reset, no_embed=args.no_embed,
                            limit=args.limit, registry=args.registry)
    finally:
        conn.close()
    if args.report:
        write_report(Path(args.report), result, model=model, target=target, row_of=lambda c: c.registry_row())
        print(f"  report: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

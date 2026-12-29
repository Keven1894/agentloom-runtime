"""
rebuild_embeddings.py
=====================
Rebuild the ``knowledge_embeddings`` table from the current file tree.
One-way sync: files are the authoring source, the embedding table is the
execution source consumed by ``search_kg()`` at MCP runtime.

Design:

    1. Walk ``agents/knowledge-graphs/*.json`` for node metadata
       (domain-behaviors, domain-skills, domain-docs, builder-knowledge,
       builder-skills, builder-behaviors).
    2. For each node, build a *chunk*:
        - ``id``           stable string ``kg:<kind>:<node_id>`` (primary key).
        - ``content``      if the node points to a real ``.md`` file on disk
                           (``path`` / ``source_file`` / ``file_path`` field),
                           read that file and prefer its content for
                           embedding. Otherwise fall back to JSON metadata
                           (name + description + contains + etc).
        - ``topic``        display name.
        - ``content_hash`` sha256 of content, used to detect stale rows.
    3. Diff current DB state against the freshly-collected chunks:
        - **New**      (chunk.id not in DB)            -> embed + insert.
        - **Updated**  (chunk.id in DB, hash changed)   -> embed + replace.
        - **Unchanged** (chunk.id in DB, hash matches)  -> skip.
        - **Stale**    (row in DB, id no longer exists) -> delete.
    4. Atomic within the configured database. SQLite dev runs get a local file
       backup before writing; production MySQL must be backed up server-side.

Modes:

    --dry-run      Print the diff, don't touch the DB, don't call OpenAI.
    --commit       Actually write. Default is ``--dry-run``.
    --no-embed     Skip OpenAI calls; insert content with NULL embedding
                   (keyword fallback still works; useful when offline).
    --reset        Truncate the table first, then full re-embed.

    Owner check: the first committed run records this instance (``instance.id`` in
    ``.agentloom/instance.json``, or ``$AGENTLOOM_INSTANCE_ID``) as the owner of the table;
    any run, dry or not, refuses (exit 4) when the table belongs to another instance.
    --only KIND    Restrict to one extractor: domain-skills, builder-knowledge,
                   builder-skills, builder-behaviors, domain-behaviors,
                   domain-docs.
    --verbose      Show each chunk id as it's processed.

Output:

    Summary printed to stdout. A JSON report of the diff is written to
    ``Scripts/kg_sync/last_run.json`` for inspection by
    ``validate_kg_sync.py``.

AgentLoom runtime KG sync
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from agentloom_runtime.console import use_utf8
from agentloom_runtime.db import connect, get_database_settings, is_mysql
from agentloom_runtime.db import dialect as sql_dialect
from agentloom_runtime.kg.paths import get_instance_id, get_kg_dir, get_repo_root, get_sync_report_path, kg_files
from agentloom_runtime.kg.store_owner import StoreOwnedByAnotherInstance, check_owner, claim, guard_legacy_catalog
from agentloom_runtime.kg.sync.graph_sync import run_graph_sync
from agentloom_runtime.memory.chunking import CLIPPED, chunk_id, chunk_markdown
from agentloom_runtime.memory.release_validation import CandidateError, CandidateSources, validate_candidate_ids

# Legacy sync callers may override these locations. Preview never resolves them.
REPO_ROOT: Path | None = None
KG_DIR: Path | None = None
REPORT: Path | None = None

# ─── Config ───────────────────────────────────────────────────────────────────

EMBED_MODEL = "text-embedding-3-small"
EMBED_DIM   = 1536
BATCH_SIZE  = 50
MAX_CONTENT_CHARS = 6000   # clip each chunk to ~1500 tokens before embedding
MIN_CONTENT_CHARS = 30

# Fields on JSON nodes that may point at a concrete Markdown source file.
PATH_KEYS = ("path", "source_file", "file_path", "file")

logger = logging.getLogger("agentloom-runtime.kg.rebuild")


# ─── Env / OpenAI (lazy) ──────────────────────────────────────────────────────

def _load_env() -> None:
    env_file = os.environ.get("AGENTLOOM_ENV_FILE", "")
    env_path = Path(env_file) if env_file else get_repo_root() / ".env"
    if env_path.is_file():
        values: dict[str, str] = {}
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
        for key, value in values.items():
            os.environ.setdefault(key, value)
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path, override=False)
    except Exception:
        pass


def describe_db_target() -> str:
    settings = get_database_settings()
    if settings.driver == "sqlite":
        return f"sqlite:///{settings.path}"
    return f"mysql://{settings.host}:{settings.port}/{settings.database}"


_openai_client = None

def _get_openai():
    global _openai_client
    if _openai_client is not None:
        return _openai_client
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        return None
    import openai
    _openai_client = openai.OpenAI(api_key=api_key)
    return _openai_client


# ─── Data model ───────────────────────────────────────────────────────────────

@dataclass
class Chunk:
    id: str
    source_file: str      # JSON graph filename (for back-reference)
    node_id: str
    node_type: str        # behavior / skill / document / concept / pattern / component
    topic: str
    content: str
    content_source: str   # "markdown" | "json"
    md_path: str | None = None  # resolved MD file (if any), relative to repo

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()


@dataclass
class DiffReport:
    to_insert: list[Chunk] = field(default_factory=list)
    to_update: list[Chunk] = field(default_factory=list)
    unchanged: list[str]   = field(default_factory=list)  # chunk ids
    to_delete: list[str]   = field(default_factory=list)  # chunk ids

    def summary(self) -> dict[str, int]:
        return {
            "insert":    len(self.to_insert),
            "update":    len(self.to_update),
            "unchanged": len(self.unchanged),
            "delete":    len(self.to_delete),
        }


# ─── Markdown resolution ──────────────────────────────────────────────────────

def _strip_frontmatter(text: str) -> str:
    """Drop YAML frontmatter if present (saves tokens, same semantic content)."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4 :].lstrip("\n")
    return text


def _resolve_md(path_val: str | None) -> Path | None:
    """Resolve a KG node's path field to an actual readable .md file."""
    if not path_val:
        return None
    if not path_val.endswith(".md"):
        return None
    # normalize windows/unix separators
    candidate = (REPO_ROOT or get_repo_root()) / path_val.replace("\\", "/")
    if candidate.is_file():
        return candidate
    return None


def _read_md(md: Path, max_chars: int = MAX_CONTENT_CHARS) -> str:
    try:
        text = md.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        logger.warning("Failed to read %s: %s", md, e)
        return ""
    text = _strip_frontmatter(text).strip()
    if len(text) > max_chars:
        text = f"{text[:max_chars]}\n\n{CLIPPED}"
    return text


# ─── JSON extraction helpers ──────────────────────────────────────────────────

def _text_from_contains(items: list) -> str:
    parts: list[str] = []
    for item in items or []:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            name  = item.get("name", "")
            value = item.get("value") or item.get("description") or ""
            if name and value:
                parts.append(f"{name}: {value}")
            elif value:
                parts.append(str(value))
            elif name:
                parts.append(name)
    return "\n".join(parts)


def _pick_path(node: dict) -> str | None:
    for k in PATH_KEYS:
        v = node.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def _node_is_archived(node: dict) -> bool:
    if node.get("archived") is True:
        return True
    # Some schemas use status fields.
    status = (node.get("status") or "").lower()
    return status in {"archived", "deprecated", "deleted"}


def _build_content(title: str, json_body: str, source_path: str | None, *, shortest: int = MIN_CONTENT_CHARS,
                   longest: int = MAX_CONTENT_CHARS) -> tuple[str, str, str | None]:
    """
    Returns (content, content_source, md_relpath); content is "" for a node that says too little to keep.
    Prefers markdown content when available; always prepends a one-line title.
    """
    md_path = _resolve_md(source_path)
    if md_path is not None:
        md_body = _read_md(md_path, longest)
        if len(md_body) >= shortest:
            md_rel = str(md_path.relative_to(REPO_ROOT or get_repo_root())).replace("\\", "/")
            return (f"{title}\n\n{md_body}", "markdown", md_rel)
    # Fallback to JSON-derived body.
    content = f"{title}\n\n{json_body}".strip()
    return (content if len(content) >= shortest else "", "json", None)


#: (title, body from the graph, path of a page) -> (content or "", where it came from, path of the page used)
ContentBuilder = Callable[..., "tuple[str, str, str | None]"]


class GraphExtractor(Protocol):
    def __call__(self, path: Path, build_content: ContentBuilder = _build_content) -> list[Chunk]: ...


# ─── Extractors (one per JSON graph) ──────────────────────────────────────────

def extract_domain_behaviors(path: Path, build_content: ContentBuilder = _build_content) -> list[Chunk]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[Chunk] = []
    for b in data.get("behaviors", []):
        bid = b.get("id", "")
        if not bid or _node_is_archived(b):
            continue
        name = b.get("name") or bid

        desc     = b.get("description") or b.get("rule") or b.get("summary") or ""
        rules    = b.get("rules") or ([b["rule"]] if b.get("rule") else [])
        rule_txt = "\n".join(f"- {r}" for r in rules)
        rationale= b.get("rationale", "")
        example  = b.get("example", "")
        category = b.get("category", "")
        applies  = ", ".join(b.get("applies_to", []))

        impl = b.get("implementation_details", {})
        impl_txt = "\n".join(f"{k}: {v}" for k, v in impl.items() if v) if isinstance(impl, dict) else ""

        body_parts: list[str] = []
        if category:   body_parts.append(f"Category: {category}")
        if desc:       body_parts.append(f"Description: {desc}")
        if rule_txt:   body_parts.append(f"Rules:\n{rule_txt}")
        if rationale:  body_parts.append(f"Rationale: {rationale}")
        if example:    body_parts.append(f"Example: {example}")
        if impl_txt:   body_parts.append(f"Implementation:\n{impl_txt}")
        if applies:    body_parts.append(f"Applies to: {applies}")
        json_body = "\n\n".join(body_parts)

        content, source, md_rel = build_content(f"Behavior: {name}", json_body, _pick_path(b))
        if not content:
            continue

        out.append(Chunk(
            id=f"kg:behavior:{bid}",
            source_file=path.name,
            node_id=bid,
            node_type="behavior",
            topic=name,
            content=content,
            content_source=source,
            md_path=md_rel,
        ))
    return out


def extract_domain_skills(path: Path, build_content: ContentBuilder = _build_content) -> list[Chunk]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[Chunk] = []
    for s in data.get("skills", []):
        sid = s.get("id", "")
        if not sid or _node_is_archived(s):
            continue
        name = s.get("name") or sid

        desc = s.get("description", "")
        body = desc or _text_from_contains(s.get("contains", []))

        inbound_parts: list[str] = []
        for h in s.get("inbound_handling", []) or []:
            intent   = h.get("intent", "")
            triggers = "\n".join(f"- {t}" for t in h.get("triggers", []))
            steps    = "\n".join(h.get("steps", []))
            escalate = "\n".join(f"- {e}" for e in h.get("escalate_if", []))
            piece = f"Intent: {intent}\nTriggers:\n{triggers}\nSteps:\n{steps}"
            if escalate:
                piece += f"\nEscalate if:\n{escalate}"
            inbound_parts.append(piece)
        inbound_txt = "\n\n".join(inbound_parts)

        json_body = body
        if inbound_txt:
            json_body = f"{body}\n\nInbound handling:\n{inbound_txt}".strip()

        content, source, md_rel = build_content(f"Skill: {name}", json_body, _pick_path(s))
        if not content:
            continue

        out.append(Chunk(
            id=f"kg:skill:{sid}",
            source_file=path.name,
            node_id=sid,
            node_type="skill",
            topic=name,
            content=content,
            content_source=source,
            md_path=md_rel,
        ))
    return out


def extract_domain_docs(path: Path, build_content: ContentBuilder = _build_content) -> list[Chunk]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[Chunk] = []
    for d in data.get("documents", []):
        did = d.get("id", "")
        if not did or did.endswith("-root") or _node_is_archived(d):
            continue
        name = d.get("name") or did
        json_body = _text_from_contains(d.get("contains", []))

        content, source, md_rel = build_content(f"Documentation: {name}", json_body, _pick_path(d))
        if not content:
            continue

        out.append(Chunk(
            id=f"kg:doc:{did}",
            source_file=path.name,
            node_id=did,
            node_type="document",
            topic=name,
            content=content,
            content_source=source,
            md_path=md_rel,
        ))
    return out


def extract_builder_knowledge(path: Path, build_content: ContentBuilder = _build_content) -> list[Chunk]:
    return _extract_knowledge(path, id_prefix="kg:builder:", build_content=build_content)


def extract_domain_knowledge(path: Path, build_content: ContentBuilder = _build_content) -> list[Chunk]:
    """AgentLoom's domain knowledge graph: the same ``nodes`` shape as builder knowledge."""
    return _extract_knowledge(path, id_prefix="kg:domain:", build_content=build_content)


def _extract_knowledge(path: Path, *, id_prefix: str, build_content: ContentBuilder) -> list[Chunk]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[Chunk] = []
    for n in data.get("nodes", []):
        nid   = n.get("id", "")
        ntype = n.get("type") or "concept"
        node_data = n.get("data", {}) or {}
        if not nid or _node_is_archived(node_data) or _node_is_archived(n):
            continue
        name    = node_data.get("label") or node_data.get("name") or nid
        desc    = node_data.get("description") or node_data.get("summary") or ""
        details = node_data.get("details")     or node_data.get("content") or ""
        json_body = "\n\n".join(filter(None, [desc, details]))

        content, source, md_rel = build_content(
            f"{ntype.title()}: {name}", json_body, _pick_path(node_data) or _pick_path(n)
        )
        if not content:
            continue

        out.append(Chunk(
            id=f"{id_prefix}{nid}",
            source_file=path.name,
            node_id=nid,
            node_type=ntype,
            topic=name,
            content=content,
            content_source=source,
            md_path=md_rel,
        ))
    return out


def extract_builder_skills(path: Path, build_content: ContentBuilder = _build_content) -> list[Chunk]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[Chunk] = []
    skills = data.get("skills") or data.get("nodes") or []
    for s in skills:
        sid = s.get("id", "")
        if not sid or _node_is_archived(s):
            continue
        name = s.get("name") or s.get("label") or sid
        desc = s.get("description") or s.get("summary") or ""
        contains = _text_from_contains(s.get("contains", []))
        json_body = "\n\n".join(filter(None, [desc, contains]))

        content, source, md_rel = build_content(f"Skill: {name}", json_body, _pick_path(s))
        if not content:
            continue

        out.append(Chunk(
            id=f"kg:skill:builder:{sid}",
            source_file=path.name,
            node_id=sid,
            node_type="skill",
            topic=name,
            content=content,
            content_source=source,
            md_path=md_rel,
        ))
    return out


def extract_builder_behaviors(path: Path, build_content: ContentBuilder = _build_content) -> list[Chunk]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[Chunk] = []
    behaviors = data.get("behaviors") or data.get("nodes") or []
    for b in behaviors:
        bid = b.get("id", "")
        if not bid or _node_is_archived(b):
            continue
        name = b.get("name") or b.get("label") or bid
        desc = b.get("description") or b.get("rule") or b.get("summary") or ""
        rules    = b.get("rules") or ([b["rule"]] if b.get("rule") else [])
        rule_txt = "\n".join(f"- {r}" for r in rules)
        rationale = b.get("rationale", "")
        json_body = "\n\n".join(filter(None, [
            f"Description: {desc}" if desc else "",
            f"Rules:\n{rule_txt}" if rule_txt else "",
            f"Rationale: {rationale}" if rationale else "",
        ]))

        content, source, md_rel = build_content(f"Behavior: {name}", json_body, _pick_path(b))
        if not content:
            continue

        out.append(Chunk(
            id=f"kg:behavior:builder:{bid}",
            source_file=path.name,
            node_id=bid,
            node_type="behavior",
            topic=name,
            content=content,
            content_source=source,
            md_path=md_rel,
        ))
    return out


#: Logical graph -> extractor. File names come from the instance manifest
#: (``kg.paths.kg_files()``); an instance without a manifest keeps the old names.
EXTRACTOR_FUNCTIONS: dict[str, GraphExtractor] = {
    "domain-behaviors":  extract_domain_behaviors,
    "domain-skills":     extract_domain_skills,
    "domain-docs":       extract_domain_docs,
    "domain-knowledge":  extract_domain_knowledge,
    "builder-knowledge": extract_builder_knowledge,
    "builder-skills":    extract_builder_skills,
    "builder-behaviors": extract_builder_behaviors,
}


def resolve_extractors() -> dict[str, tuple[str, GraphExtractor]]:
    """``{logical name: (file name, extractor)}`` for the graphs this instance has."""
    files = kg_files()
    return {name: (files[name], fn) for name, fn in EXTRACTOR_FUNCTIONS.items() if files.get(name)}


EXTRACTORS: dict[str, tuple[str, GraphExtractor]] | None = None


def configured_extractors() -> dict[str, tuple[str, GraphExtractor]]:
    return EXTRACTORS if EXTRACTORS is not None else resolve_extractors()


def collect_chunks(only: str | None = None, verbose: bool = False, build_content: ContentBuilder | None = None) -> list[Chunk]:
    all_chunks: list[Chunk] = []
    for key, (fname, fn) in configured_extractors().items():
        if only and key != only:
            continue
        p = (KG_DIR or get_kg_dir()) / fname
        if not p.exists():
            print(f"  SKIP (not found): {fname}")
            continue
        try:
            chunks = fn(p, build_content) if build_content else fn(p)
            md_count = sum(1 for c in chunks if c.content_source == "markdown")
            print(f"  {fname:35}  {len(chunks):4} chunks  ({md_count} from .md, {len(chunks) - md_count} from JSON)")
            if verbose:
                for c in chunks[:3]:
                    print(f"      -> {c.id}  [{c.content_source}]  {c.topic[:60]}")
            all_chunks.extend(chunks)
        except Exception as e:
            print(f"  ERROR {fname}: {e}")
            raise

    # Guard: unique primary keys
    seen: dict[str, Chunk] = {}
    for c in all_chunks:
        if c.id in seen:
            print(f"  WARN duplicate chunk id: {c.id} from {c.source_file}")
        seen[c.id] = c
    return list(seen.values())


def collect_candidate_chunks(
    sources: CandidateSources,
    graphs: Mapping[str, str],
    *,
    previous_ids: Collection[str] = (),
    approved_deletions: Collection[str] = (),
) -> list[Chunk]:
    """Build knowledge rows from an approved source tree without opening a database."""
    root = sources.root.resolve()

    def build_content(title: str, json_body: str, source_path: str | None) -> tuple[str, str, str | None]:
        if not source_path:
            content = f"{title}\n\n{json_body}".strip()
            return content if len(content) >= MIN_CONTENT_CHARS else "", "json", None
        path = sources.require(source_path)
        body = _strip_frontmatter(path.read_text(encoding="utf-8")).strip()
        if not body:
            raise CandidateError(f"Blank Markdown source: {source_path}")
        content = f"{title}\n\n{body}"
        return content if len(content) >= MIN_CONTENT_CHARS else "", "markdown", path.relative_to(root).as_posix()

    chunks: list[Chunk] = []
    for name, source_path in sorted(graphs.items()):
        extractor = EXTRACTOR_FUNCTIONS.get(name)
        if extractor is None:
            raise CandidateError(f"Unknown knowledge graph: {name}")
        for chunk in extractor(sources.require(source_path), build_content):
            title, _, body = chunk.content.partition("\n\n")
            parts = chunk_markdown(title, body) or [chunk.content]
            chunks.extend(replace(chunk, id=chunk_id(chunk.id, index), source_file=source_path, content=part)
                          for index, part in enumerate(parts))
    validate_candidate_ids(
        (chunk.id for chunk in chunks),
        previous_ids=previous_ids,
        approved_deletions=approved_deletions,
        layer="knowledge",
    )
    return chunks


# ─── DB ───────────────────────────────────────────────────────────────────────

def ensure_table(conn: Any) -> None:
    if sql_dialect.of(conn) == sql_dialect.SQLITE:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_embeddings (
                id          TEXT PRIMARY KEY,
                source_file TEXT NOT NULL,
                node_id     TEXT,
                node_type   TEXT,
                topic       TEXT,
                content     TEXT NOT NULL,
                embedding   TEXT,
                created_at  AL_DATETIME_TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                updated_at  AL_DATETIME_TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime'))
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ke_source ON knowledge_embeddings (source_file)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ke_topic ON knowledge_embeddings (topic)")
        conn.commit()
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_embeddings (
            id          VARCHAR(191) PRIMARY KEY,
            source_file VARCHAR(191) NOT NULL,
            node_id     VARCHAR(191),
            node_type   VARCHAR(191),
            topic       LONGTEXT,
            content     LONGTEXT NOT NULL,
            embedding   JSON,
            created_at  DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at  DATETIME NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """)
    for sql in (
        "CREATE INDEX idx_ke_source ON knowledge_embeddings(source_file)",
        "CREATE INDEX idx_ke_topic ON knowledge_embeddings(topic(191))",
    ):
        try:
            conn.execute(sql)
        except Exception as e:
            if "Duplicate key name" not in str(e):
                raise
    conn.commit()


def load_existing(conn: Any) -> dict[str, tuple[str, str | None, bool]]:
    """Returns {id: (content, updated_at, has_embedding)} for every existing row."""
    existing: dict[str, tuple[str, str | None, bool]] = {}
    for row in conn.execute(
        "SELECT id, content, updated_at, embedding FROM knowledge_embeddings"
    ).fetchall():
        emb = row[3]
        has_embedding = emb is not None and not (
            isinstance(emb, (bytes, bytearray, memoryview)) and len(emb) == 0
        )
        existing[row[0]] = (row[1] or "", row[2], bool(has_embedding))
    return existing


def load_existing_or_empty(conn: Any) -> dict[str, tuple[str, str | None, bool]]:
    return load_existing(conn)


# ─── Diff ─────────────────────────────────────────────────────────────────────

def compute_diff(chunks: list[Chunk], existing: dict[str, tuple[str, str | None, bool]]) -> DiffReport:
    diff = DiffReport()
    new_ids = set()
    for c in chunks:
        new_ids.add(c.id)
        if c.id not in existing:
            diff.to_insert.append(c)
            continue
        old_content, _, has_embedding = existing[c.id]
        hash_mismatch = hashlib.sha256(old_content.encode("utf-8")).hexdigest() != c.content_hash
        if hash_mismatch or not has_embedding:
            diff.to_update.append(c)
        else:
            diff.unchanged.append(c.id)
    # Stale rows still in DB but no longer emitted by any extractor.
    for old_id in existing.keys():
        if old_id not in new_ids:
            diff.to_delete.append(old_id)
    return diff


# ─── Embed ────────────────────────────────────────────────────────────────────

def embed_texts(texts: list[str]) -> list[list[float]]:
    client = _get_openai()
    if client is None:
        raise RuntimeError("OPENAI_API_KEY missing (or openai package unavailable).")
    resp = client.embeddings.create(model=EMBED_MODEL, input=texts)
    return [item.embedding for item in resp.data]


def embed_chunks(chunks: list[Chunk], no_embed: bool = False) -> dict[str, str | None]:
    """Return {chunk_id: embedding_json_or_None}."""
    out: dict[str, str | None] = {}
    if not chunks:
        return out
    if no_embed:
        for c in chunks:
            out[c.id] = None
        return out
    for i in range(0, len(chunks), BATCH_SIZE):
        batch = chunks[i : i + BATCH_SIZE]
        texts = [c.content for c in batch]
        try:
            vectors = embed_texts(texts)
            for c, v in zip(batch, vectors):
                out[c.id] = json.dumps(v)
            print(f"  embedded {i + len(batch)}/{len(chunks)}")
            if i + BATCH_SIZE < len(chunks):
                time.sleep(0.3)
        except Exception as e:
            print(f"  ERROR batch starting at {i}: {e}")
            for c in batch:
                out[c.id] = None
    return out


def log_embedding_cost(conn: Any, n_chunks: int) -> None:
    # text-embedding-3-small: $0.02 / 1M tokens, ~150 tokens/chunk average.
    if n_chunks <= 0:
        return
    est_tokens = n_chunks * 150
    est_cost   = (est_tokens / 1_000_000) * 0.02
    try:
        conn.execute(
            """
            INSERT INTO llm_usage_log
              (timestamp, module, model, prompt_tokens, completion_tokens,
               total_tokens, estimated_cost_usd, success)
            VALUES (?, 'kg_sync.rebuild_embeddings', ?, ?, 0, ?, ?, 1)
            """,
            (datetime.now().isoformat(), EMBED_MODEL, est_tokens, est_tokens, round(est_cost, 6)),
        )
        conn.commit()
    except Exception as e:
        # llm_usage_log may have a different schema in some environments.
        print(f"  (cost log skipped: {e})")
    print(f"  Estimated embedding cost: ${est_cost:.4f} ({est_tokens:,} tokens across {n_chunks} chunks)")


# ─── Apply ────────────────────────────────────────────────────────────────────

def apply_diff(
    conn: Any,
    diff: DiffReport,
    embeddings: dict[str, str | None],
    chunks_by_id: dict[str, Chunk],
) -> None:
    now = datetime.now().isoformat()

    try:
        guard_legacy_catalog(conn, lock=True)
        # Delete stale rows.
        if diff.to_delete:
            placeholders = ",".join("?" * len(diff.to_delete))
            conn.execute(f"DELETE FROM knowledge_embeddings WHERE id IN ({placeholders})", diff.to_delete)

        d = sql_dialect.of(conn)
        upsert = sql_dialect.upsert(d, ["id"], {
            col: sql_dialect.incoming(d, col)
            for col in ("source_file", "node_id", "node_type", "topic", "content", "embedding", "updated_at")
        })
        for c in [*diff.to_insert, *diff.to_update]:
            conn.execute(
                f"""
                INSERT INTO knowledge_embeddings
                  (id, source_file, node_id, node_type, topic, content, embedding, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                {upsert}
                """,
                (c.id, c.source_file, c.node_id, c.node_type, c.topic,
                 c.content, embeddings.get(c.id), now, now),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ─── Reporting ────────────────────────────────────────────────────────────────

def write_report(diff: DiffReport, chunks_by_id: dict[str, Chunk], committed: bool) -> None:
    def _chunk_row(c: Chunk) -> dict:
        d = asdict(c)
        d.pop("content", None)  # keep report small
        d["content_hash"] = c.content_hash
        d["content_len"]  = len(c.content)
        return d

    payload = {
        "timestamp":  datetime.now().isoformat(),
        "committed":  committed,
        "summary":    diff.summary(),
        "to_insert":  [_chunk_row(c) for c in diff.to_insert],
        "to_update":  [_chunk_row(c) for c in diff.to_update],
        "to_delete":  diff.to_delete,
        "unchanged_count": len(diff.unchanged),
    }
    report = REPORT or get_sync_report_path()
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    try:
        print(f"  report: {report.relative_to(REPO_ROOT or get_repo_root())}")
    except ValueError:
        print(f"  report: {report}")


# ─── CLI ──────────────────────────────────────────────────────────────────────

def main() -> int:
    use_utf8()
    _load_env()

    ap = argparse.ArgumentParser(description="Rebuild knowledge_embeddings from the file tree.")
    ap.add_argument("--dry-run", action="store_true", default=True,
                    help="Default. Print diff, don't touch DB or call OpenAI.")
    ap.add_argument("--commit",  action="store_true",
                    help="Actually write to the DB (overrides --dry-run).")
    ap.add_argument("--reset",   action="store_true",
                    help="Truncate knowledge_embeddings before rebuilding.")
    ap.add_argument("--no-embed", action="store_true",
                    help="Insert content without calling OpenAI (embedding=NULL).")
    ap.add_argument("--only", choices=sorted(configured_extractors()),
                    help="Restrict to one extractor.")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    dry_run = not args.commit
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(message)s")

    print("=== KG Sync: file tree -> knowledge_embeddings ===")
    print(f"Repo:  {REPO_ROOT or get_repo_root()}")
    print(f"KG:    {KG_DIR or get_kg_dir()}")
    print(f"DB:    {describe_db_target()}")
    print(f"Mode:  {'DRY-RUN' if dry_run else 'COMMIT'}"
          + ("  +reset" if args.reset else "")
          + ("  +no-embed" if args.no_embed else "")
          + (f"  only={args.only}" if args.only else ""))
    print()

    # 1. Collect target chunks.
    print("1) Collecting chunks from file tree...")
    chunks = collect_chunks(only=args.only, verbose=args.verbose)
    print(f"   total: {len(chunks)} chunks")
    chunks_by_id = {c.id: c for c in chunks}

    # 2. Load current DB state. Dry-run must not create tables or indexes.
    conn = connect()
    instance = get_instance_id()
    owner = check_owner(conn, instance)
    if not owner.ok:
        print(f"\n   REFUSED: {owner.reason}")
        conn.close()
        return 4
    if not dry_run:
        try:
            guard_legacy_catalog(conn)
        except StoreOwnedByAnotherInstance as exc:
            print(f"   REFUSED: {exc}")
            conn.close()
            return 4
        ensure_table(conn)
        if instance:
            claim(conn, instance)
        else:
            print("   note: no instance id, so the store is not claimed (set instance.id in .agentloom/instance.json)")

    if args.reset and not dry_run:
        print("\n2) --reset: truncating knowledge_embeddings")
        try:
            guard_legacy_catalog(conn, lock=True)
            conn.execute("DELETE FROM knowledge_embeddings")
            conn.commit()
        except StoreOwnedByAnotherInstance as exc:
            conn.rollback()
            conn.close()
            print(f"   REFUSED: {exc}")
            return 4
        existing: dict[str, tuple[str, str | None]] = {}
    elif args.reset and dry_run:
        print("\n2) --reset requested but in DRY-RUN, skipping truncate")
        existing = load_existing_or_empty(conn)
    else:
        existing = load_existing_or_empty(conn)
    print(f"   existing rows in DB: {len(existing)}")

    # 3. Diff.
    print("\n3) Computing diff...")
    diff = compute_diff(chunks, existing)
    s = diff.summary()
    print(f"   insert: {s['insert']}   update: {s['update']}   unchanged: {s['unchanged']}   delete: {s['delete']}")

    if args.verbose:
        for c in diff.to_insert[:10]:
            print(f"     + {c.id}  [{c.content_source}]  {c.topic[:60]}")
        for c in diff.to_update[:10]:
            print(f"     ~ {c.id}  [{c.content_source}]  {c.topic[:60]}")
        for i in diff.to_delete[:10]:
            print(f"     - {i}")

    # 4. Commit?
    if dry_run:
        print("\n4) DRY-RUN — no changes written. Re-run with --commit to apply.")
        write_report(diff, chunks_by_id, committed=False)
        conn.close()
        return 0

    nothing_to_do = not (diff.to_insert or diff.to_update or diff.to_delete)
    if nothing_to_do:
        print("\n4) Nothing to do. DB already matches file tree.")
        write_report(diff, chunks_by_id, committed=True)
        conn.close()
        return 0

    print("\n4) Backup")
    if get_database_settings().driver == "sqlite":
        print("   SQLite target: copy the database file to keep a backup.")
    else:
        print("   MySQL target: no local file backup is made.")
        print("   Ensure server-side backup/snapshot policy is in place before production rebuilds.")

    # 5. Embed new/changed chunks.
    to_embed = diff.to_insert + diff.to_update
    print(f"\n5) Embedding {len(to_embed)} chunks...")
    if not to_embed:
        embeddings: dict[str, str | None] = {}
    elif args.no_embed:
        embeddings = {c.id: None for c in to_embed}
        print("   --no-embed: skipping OpenAI calls")
    else:
        if _get_openai() is None:
            print("   ERROR: OPENAI_API_KEY not set.  Pass --no-embed to insert without vectors.")
            conn.close()
            return 2
        embeddings = embed_chunks(to_embed)

    # 6. Apply.
    print("\n6) Applying diff to DB...")
    try:
        apply_diff(conn, diff, embeddings, chunks_by_id)
    except Exception as e:
        print(f"   ERROR: {e}  (rolled back; nothing was written)")
        conn.close()
        return 3

    if not args.no_embed and to_embed:
        log_embedding_cost(conn, len(to_embed))

    # 6b. Sync kg_nodes / kg_edges + DocShare backlink.
    print("\n6b) Syncing kg_nodes / kg_edges + DocShare backlink...")
    try:
        graph_summary = run_graph_sync(conn, is_mysql=is_mysql(), dry_run=False)
        conn.commit()
        print(
            f"   nodes: +{graph_summary['nodes_inserted']} "
            f"superseded={graph_summary['nodes_superseded']} "
            f"unchanged={graph_summary['nodes_unchanged']} "
            f"edges={graph_summary['edges_written']}"
        )
        print(
            f"   docshare: linked={graph_summary['docshare_linked']} "
            f"unlinked={graph_summary['docshare_unlinked']}"
        )
    except Exception as e:
        print(f"   WARNING: kg_graph sync failed: {e}")

    # 7. Verify.
    final = conn.execute("SELECT COUNT(*) FROM knowledge_embeddings").fetchone()[0]
    with_emb = conn.execute(
        "SELECT COUNT(*) FROM knowledge_embeddings WHERE embedding IS NOT NULL"
    ).fetchone()[0]
    print(f"\n7) DONE.  rows: {final}  (with embedding: {with_emb})")
    write_report(diff, chunks_by_id, committed=True)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

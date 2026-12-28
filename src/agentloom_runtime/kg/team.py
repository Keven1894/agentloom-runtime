"""A team of instances: partners' curated knowledge in the owner's store, with partitioned search.

One instance is the **owner**: its own knowledge stays in ``knowledge_embeddings``, written only by
``kg.sync.rebuild`` (guarded by ``kg.store_owner``). Every other instance is a **partner**: it sends
its knowledge to the owner's service, which keeps it in ``team_kg_embeddings``, one slice per
instance (migration group ``team``).

Writing (``sync_instance``)
    The partner sends its full chunk set, built by the runtime's own extractors
    (``collect_partner_chunks``), with the Git commit it was built from. The service takes the
    instance from the caller's token, never from the arguments; diffs by content hash within that
    instance's rows only; deletes stale rows of that instance only; and embeds on the server, so a
    partner needs no embedding key. It refuses credential-like content, an empty set (unless
    ``allow_empty``), an oversized set, a second embedding model, and a sync whose
    ``expected_last_commit`` is not the commit last recorded (someone synced in between). The
    client checks first that the recorded commit is an ancestor of its ``HEAD``; that is what
    stops a stale clone from erasing knowledge pushed from another machine.

Sharing (``SharePolicy``)
    The standing policy is a ``share`` field on the owner's KG node (reviewed, in Git). The
    ``kg_share`` table is a fast lane: grants expire, revokes win over any grant, and
    ``share_drift`` lists every row that differs from the field so it can be folded into the KG.

Reading (``search_team``)
    The owner sees its own knowledge and every partner's. A partner sees its own slice plus the
    owner nodes shared with it at or below the team's ceiling (never ``private_pii``), on the
    vector path only: the keyword fallback is off for partners. Every hit names its instance.

    With ``spaces`` (``kg.spaces``) the rules are the same for everyone instead: each instance, the
    owner included, sees its own items and what others shared with it, and every hit says with whom
    it is shared.

    A team without an embedding provider sets ``embedding_model`` to ``KEYWORDS``: rows are stored
    without vectors and matched by their words (``kg.words``). With ``spaces``, words also stand in for
    a search whose query could not be embedded, and for every search until ``reindex`` has given the
    rows their vectors, so neither looks like "nothing found".
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import sqlite3
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

import numpy as np

from agentloom_runtime.db import dialect as sql_dialect
from agentloom_runtime.kg import words
from agentloom_runtime.memory import embedding_sync
from agentloom_runtime.memory.chunking import CLIPPED
from agentloom_runtime.memory.partition import VISIBILITY_ORDER

if TYPE_CHECKING:
    from agentloom_runtime.kg.spaces import Spaces

TEAM_TABLE = "team_kg_embeddings"
STATE_TABLE = "team_kg_sync_state"
SHARE_TABLE = "kg_share"
ID_SEP = "::"
EVERYONE = "*"
LOCAL = "local"  # a node's ``share`` value for "never upload"

DEFAULT_EMBED_MODEL = "text-embedding-3-small"
KEYWORDS = "keywords"  # an ``embedding_model`` that means: no vectors, match words
DEFAULT_MAX_CHUNKS = 5000
DEFAULT_MAX_CONTENT_CHARS = 6000
MAX_HEADING_CHARS = 500
MAX_ID_CHARS = 191
DEFAULT_GRANT_DAYS = 30
LOCK_WAIT_SECONDS = 60
PARTNER_CEILINGS = ("public", "internal_research", "internal_ops")

_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_PART_RE = re.compile(r"#\d{4,}$")  # what ``chunking.chunk_id`` adds to the later parts of a page

#: Credential shapes refused in synced content. A backstop: the boundary is that credentials
#: and personal matters stay out of ``agents/``.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("agentloom token", re.compile(r"\bals_[A-Za-z0-9]{6,}_[A-Za-z0-9_-]{16,}")),
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----")),
)


class TeamSyncRefused(Exception):
    """A sync the service will not perform. ``code`` is stable; the message says what to do."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class TeamSettings:
    owner_instance: str
    partner_ceiling: str = "internal_research"
    embedding_model: str = DEFAULT_EMBED_MODEL
    max_chunks: int = DEFAULT_MAX_CHUNKS
    max_content_chars: int = DEFAULT_MAX_CONTENT_CHARS

    def __post_init__(self) -> None:
        check_instance_id(self.owner_instance)
        if self.partner_ceiling not in PARTNER_CEILINGS:
            raise ValueError(f"partner_ceiling must be one of {PARTNER_CEILINGS} (private_pii is never served to "
                             f"partners), not {self.partner_ceiling!r}")


def check_instance_id(value: Any) -> str:
    if not isinstance(value, str) or not _INSTANCE_RE.match(value):
        raise ValueError(f"not an instance id: {value!r} (letters, digits, '.', '_', '-'; at most 64)")
    return value


def find_secrets(text: Optional[str]) -> list[str]:
    """Names of the credential shapes found in ``text`` (never the values)."""
    if not text:
        return []
    return [name for name, pattern in SECRET_PATTERNS if pattern.search(text)]


# --- chunks --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TeamChunk:
    instance_id: str
    chunk_id: str
    source_file: str
    node_id: Optional[str]
    node_type: Optional[str]
    topic: Optional[str]
    content: str

    @property
    def id(self) -> str:
        return f"{self.instance_id}{ID_SEP}{self.chunk_id}"

    @property
    def content_hash(self) -> str:
        import hashlib

        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()


def _clip(value: Any, width: int) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= width else text[:width]


def parse_chunks(raw: Sequence[Mapping[str, Any]], instance: str, settings: TeamSettings) -> list[TeamChunk]:
    """Validate a submitted chunk set. Content hashes are computed here, never taken from the client."""
    if not isinstance(raw, (list, tuple)):
        raise TeamSyncRefused("bad_request", "chunks must be a list")
    if len(raw) > settings.max_chunks:
        raise TeamSyncRefused("too_many", f"{len(raw)} chunks; the limit is {settings.max_chunks}")
    out: dict[str, TeamChunk] = {}
    leaks: list[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise TeamSyncRefused("bad_request", f"chunk {i} is not an object")
        chunk_id = item.get("chunk_id") or item.get("id")
        content = item.get("content")
        source_file = item.get("source_file")
        if not isinstance(chunk_id, str) or not chunk_id.strip() or len(chunk_id) > MAX_ID_CHARS:
            raise TeamSyncRefused("bad_request", f"chunk {i}: chunk_id must be a string of 1-{MAX_ID_CHARS} characters")
        if not isinstance(content, str) or not content.strip():
            raise TeamSyncRefused("bad_request", f"chunk {chunk_id}: content must be non-empty text")
        if not isinstance(source_file, str) or not source_file.strip():
            raise TeamSyncRefused("bad_request", f"chunk {chunk_id}: source_file is required")
        content = content[: settings.max_content_chars]
        topic = _clip(item.get("topic"), 512)
        found = find_secrets(content) + find_secrets(topic)
        if found:
            leaks.append(f"{chunk_id} ({', '.join(sorted(set(found)))})")
            continue
        out[chunk_id] = TeamChunk(instance, chunk_id, _clip(source_file, 191), _clip(item.get("node_id"), 191),
                                  _clip(item.get("node_type"), 64), topic, content)
    for page in _pages([{"chunk_id": c.chunk_id, "node_id": c.node_id, "content": c.content} for c in out.values()]):
        found = find_secrets(_page_text(page)) if len(page) > 1 else []  # one that a cut goes through
        if found:
            leaks.append(f"{page[0]['chunk_id']} ({', '.join(found)})")
    _refuse_leaks(leaks)
    return list(out.values())


def _refuse_leaks(leaks: Sequence[str]) -> None:
    if leaks:
        raise TeamSyncRefused("credential", "credential-like content in " + "; ".join(leaks[:10])
                              + (f" and {len(leaks) - 10} more" if len(leaks) > 10 else "")
                              + ". Remove it from agents/ and sync again.")


def team_spec() -> embedding_sync.TableSpec:
    """The team table for the shared writer engine. Its DDL is the packaged migration's."""
    return embedding_sync.TableSpec(
        table=TEAM_TABLE,
        columns=(
            embedding_sync.Column("instance_id"),
            embedding_sync.Column("chunk_id"),
            embedding_sync.Column("source_file"),
            embedding_sync.Column("node_id"),
            embedding_sync.Column("node_type"),
            embedding_sync.Column("topic"),
            embedding_sync.Column("content"),
        ),
        mysql_ddl=_migration_statement("mysql", TEAM_TABLE),
        sqlite_ddl=_migration_statement("sqlite", TEAM_TABLE),
    )


def _migration_statement(dialect: str, table: str) -> str:
    from agentloom_runtime.db.migrate import migrations_dir, split_statements

    name = "025_team_kg.sql" if dialect == "mysql" else "0003_team_kg.sql"
    text = (migrations_dir(dialect) / name).read_text(encoding="utf-8")
    for statement in split_statements(text):
        if re.match(rf"CREATE TABLE IF NOT EXISTS `?{table}`?\s*\(", statement):
            return statement
    raise RuntimeError(f"{name} has no CREATE TABLE for {table}")


# --- writing -------------------------------------------------------------------------------------


@dataclass
class TeamSyncResult:
    instance_id: str
    committed: bool
    summary: dict[str, int]
    chunk_count: int
    embedding_model: str
    last_commit: Optional[str]
    previous_commit: Optional[str]
    forced: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"instance_id": self.instance_id, "committed": self.committed, "summary": self.summary,
                "chunk_count": self.chunk_count, "embedding_model": self.embedding_model,
                "last_commit": self.last_commit, "previous_commit": self.previous_commit, "forced": self.forced}


def _require_installed(conn: Any) -> None:
    for table in (TEAM_TABLE, STATE_TABLE):
        if not sql_dialect.table_exists(conn, table):
            raise TeamSyncRefused("not_installed", f"table {table} is missing; apply the 'team' migrations "
                                  "(agentloom_runtime.db.migrate.apply_migrations('team'))")


def sync_status(conn: Any, instance: str) -> Optional[dict[str, Any]]:
    """The last recorded sync of ``instance``, or ``None``."""
    _require_installed(conn)
    row = conn.execute(f"SELECT instance_id, last_commit, forced, embedding_model, chunk_count, synced_by, synced_at "
                       f"FROM {STATE_TABLE} WHERE instance_id = ?", [instance]).fetchone()
    if not row:
        return None
    return {"instance_id": row["instance_id"], "last_commit": row["last_commit"], "forced": bool(row["forced"]),
            "embedding_model": row["embedding_model"], "chunk_count": int(row["chunk_count"] or 0),
            "synced_by": row["synced_by"], "synced_at": str(row["synced_at"]) if row["synced_at"] else None}


@contextmanager
def _instance_lock(conn: Any, instance: str) -> Iterator[None]:
    """Hold one instance's slice from the version check to the commit.

    Without it two syncs carrying the same ``expected_last_commit`` both pass the check. MySQL takes
    a named lock per database and instance. SQLite takes the store's write lock, so other writers to
    that file wait while this sync embeds. Either way an earlier read view on ``conn`` is ended first,
    so the check reads what the previous holder committed. The block commits; anything it leaves
    uncommitted is rolled back.
    """
    busy = TeamSyncRefused("busy", f"another write of {instance} is still running; try again")
    if sql_dialect.of(conn) == sql_dialect.MYSQL:
        database = conn.execute("SELECT DATABASE() AS db").fetchone()["db"]
        # Server-wide names of at most 64 characters; the table's collation ignores case, so must this.
        name = "agentloom_team:" + hashlib.sha256(f"{database}\0{instance}".lower().encode()).hexdigest()[:40]
        if conn.execute("SELECT GET_LOCK(?, ?) AS got", [name, LOCK_WAIT_SECONDS]).fetchone()["got"] != 1:
            raise busy
        try:
            conn.commit()
            yield
        finally:
            conn.rollback()
            conn.execute("SELECT RELEASE_LOCK(?) AS released", [name]).fetchone()
    else:
        conn.commit()
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            raise busy from None
        try:
            yield
        finally:
            conn.rollback()


def sync_instance(
    conn: Any,
    instance: str,
    raw_chunks: Sequence[Mapping[str, Any]],
    *,
    settings: TeamSettings,
    commit_sha: Optional[str],
    expected_last_commit: Optional[str] = None,
    force: bool = False,
    allow_empty: bool = False,
    dry_run: bool = False,
    synced_by: Optional[str] = None,
    embed: Optional[Callable[..., list[list[float]]]] = None,
    mysql: Optional[bool] = None,
    log: Callable[[str], None] = lambda _s: None,
) -> TeamSyncResult:
    """Bring ``instance``'s slice of the team table in line with ``raw_chunks``. See the module docstring."""
    try:
        check_instance_id(instance)
    except ValueError as exc:
        raise TeamSyncRefused("bad_instance", str(exc)) from None
    if instance == settings.owner_instance:
        raise TeamSyncRefused("owner", f"{instance} is the owner; it syncs knowledge_embeddings with "
                              "kg.sync.rebuild, not the team table")
    _require_installed(conn)
    if not force and (not isinstance(commit_sha, str) or not _COMMIT_RE.match(commit_sha)):
        raise TeamSyncRefused("no_commit", "a sync names the Git commit it was built from (commit_sha)")
    chunks = parse_chunks(raw_chunks, instance, settings)
    if not chunks and not allow_empty:
        raise TeamSyncRefused("empty", "an empty set would delete every row of this instance; "
                              "pass allow_empty to mean it")

    args = dict(commit_sha=commit_sha, expected_last_commit=expected_last_commit, force=force, dry_run=dry_run,
                synced_by=synced_by, embed=embed, mysql=mysql, log=log)
    if dry_run:  # writes nothing, so needs no lock
        return _apply_sync(conn, instance, chunks, settings, **args)
    with _instance_lock(conn, instance):
        return _apply_sync(conn, instance, chunks, settings, **args)


def _apply_sync(
    conn: Any,
    instance: str,
    chunks: list[TeamChunk],
    settings: TeamSettings,
    *,
    commit_sha: Optional[str],
    expected_last_commit: Optional[str],
    force: bool,
    dry_run: bool,
    synced_by: Optional[str],
    embed: Optional[Callable[..., list[list[float]]]],
    mysql: Optional[bool],
    log: Callable[[str], None],
) -> TeamSyncResult:
    """The version check, diff and write of :func:`sync_instance`."""
    state = sync_status(conn, instance)
    previous = state["last_commit"] if state else None
    if not force and previous and expected_last_commit != previous:
        raise TeamSyncRefused("stale", f"the store's last sync of {instance} was built from {previous}, not "
                              f"{expected_last_commit or 'nothing'}. Pull, check that {previous} is an ancestor "
                              "of HEAD, and sync again (or --force after checking)")

    model = settings.embedding_model
    other = conn.execute(f"SELECT embedding_model FROM {TEAM_TABLE} WHERE embedding_model <> ? LIMIT 1",
                         [model]).fetchone()
    if other:
        raise TeamSyncRefused("model_mismatch", f"the team table holds vectors from {other['embedding_model']}; "
                              f"this service embeds with {model}. One table, one model")

    spec = team_spec()
    scope = {"instance_id": instance}
    existing = embedding_sync.load_existing(conn, spec, model, scope)
    diff = embedding_sync.compute_diff(chunks, existing)
    result = TeamSyncResult(instance, False, diff.summary(), len(chunks), model,
                            previous if dry_run else commit_sha, previous, force)
    if dry_run:
        return result

    to_embed = [*diff.to_insert, *diff.to_update]
    vectors = embedding_sync.embed_chunks(to_embed, no_embed=model == KEYWORDS, model=model, embed=embed, log=log) \
        if to_embed else {}
    embedding_sync.apply_diff(conn, spec, diff, vectors, model, mysql=mysql, scope=scope, commit=False)
    try:
        now = datetime.now().isoformat(sep=" ", timespec="milliseconds")
        d = sql_dialect.of(conn)
        upsert = sql_dialect.upsert(d, ["instance_id"], {
            col: sql_dialect.incoming(d, col)
            for col in ("last_commit", "forced", "embedding_model", "chunk_count", "synced_by", "synced_at")
        })
        conn.execute(f"INSERT INTO {STATE_TABLE} (instance_id, last_commit, forced, embedding_model, chunk_count, "
                     f"synced_by, synced_at) VALUES (?, ?, ?, ?, ?, ?, ?) {upsert}",
                     [instance, commit_sha, 1 if force else 0, model, len(chunks), synced_by, now])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    result.committed = True
    return result


def reindex(conn: Any, model: str, *, embed: Optional[Callable[..., list[list[float]]]] = None) -> int:
    """Move every stored row to another ``embedding_model`` (``KEYWORDS``: no vectors), all or nothing.

    ``sync_instance`` refuses to mix models in one table; this is how a team changes its mind. Returns the
    number of rows changed. With a model, their text is sent to the embedding provider. The rows are locked
    only while they are written: what a sync changed in the meantime is embedded again first.
    """
    if embed is None and model != KEYWORDS:
        from agentloom_runtime.memory.embedding_provider import embed_texts as embed
    sqlite = sql_dialect.of(conn) == sql_dialect.SQLITE
    vectors: dict[str, str] = {}  # by content hash
    try:
        while True:
            conn.rollback()
            if sqlite:
                conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(f"SELECT id, content, content_hash FROM {TEAM_TABLE} WHERE embedding_model <> ? "
                                f"ORDER BY id{'' if sqlite else ' FOR UPDATE'}", [model]).fetchall()
            missing = {r["content_hash"]: r["content"] for r in rows if r["content_hash"] not in vectors}
            if model == KEYWORDS or not missing:
                break
            conn.rollback()
            got = embed(list(missing.values()), model=model)
            if len(got) != len(missing):
                raise RuntimeError(f"the embedding provider returned {len(got)} vectors for {len(missing)} texts")
            vectors.update(zip(missing, (json.dumps(v) for v in got)))
        now = datetime.now().isoformat()
        for row in rows:
            conn.execute(f"UPDATE {TEAM_TABLE} SET embedding = ?, embedding_model = ?, updated_at = ? WHERE id = ?",
                         [vectors.get(row["content_hash"]), model, now, row["id"]])
        conn.execute(f"UPDATE {STATE_TABLE} SET embedding_model = ?", [model])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(rows)


def remove_instance(conn: Any, instance: str) -> dict[str, int]:
    """Delete one instance's rows and sync state (leaving the team). Its Git repository is untouched."""
    check_instance_id(instance)
    _require_installed(conn)
    with _instance_lock(conn, instance):
        rows = conn.execute(f"SELECT COUNT(*) AS n FROM {TEAM_TABLE} WHERE instance_id = ?",
                            [instance]).fetchone()["n"]
        conn.execute(f"DELETE FROM {TEAM_TABLE} WHERE instance_id = ?", [instance])
        conn.execute(f"DELETE FROM {STATE_TABLE} WHERE instance_id = ?", [instance])
        conn.commit()
    return {"rows_deleted": int(rows)}


def collect_partner_chunks(only: Optional[str] = None, *, verbose: bool = False) -> list[dict[str, Any]]:
    """The chunk set a partner sends: this instance's KG chunks without framework-managed files
    (templates and pack content, identical in every instance), without ``:root`` nodes and without
    nodes marked ``"share": "local"``, which never leave the machine.

    A page is sent whole, however short it is; a long one goes in parts with the same ``node_id``, each short
    enough for a server, which would cut a longer one without a word (``read_item`` puts them together again).
    ``TeamSyncRefused`` for text that looks like a credential: it does not leave the machine."""
    from agentloom_runtime.kg.paths import framework_managed_paths
    from agentloom_runtime.kg.sync import rebuild
    from agentloom_runtime.memory.chunking import MIN_TAIL_CHARS, chunk_id, split_exact

    managed = framework_managed_paths()
    kg_dir = Path(rebuild.KG_DIR or rebuild.get_kg_dir())
    local, titles = load_local_only(kg_dir), load_titles(kg_dir)
    whole = functools.partial(rebuild._build_content, shortest=1, longest=sys.maxsize)
    out: list[dict[str, Any]] = []
    leaks: list[str] = []
    for c in rebuild.collect_chunks(only=only, verbose=verbose, build_content=whole):
        if (c.node_id or "").endswith(":root") or c.node_id in local:
            continue
        if c.md_path and c.md_path.replace("\\", "/") in managed:
            continue
        heading, _, body = c.content.partition("\n\n")
        topic = c.topic
        if topic == c.node_id and titles.get(c.node_id):  # a graph that names its nodes with ``title``
            topic = titles[c.node_id]
            heading = heading.replace(c.node_id, topic)
        if len(heading) > MAX_HEADING_CHARS:  # a whole paragraph as the name: keep all of it, as text
            heading, body = heading[:MAX_HEADING_CHARS].rstrip(), f"{heading}\n\n{body}".strip()
        found = find_secrets(f"{topic}\n{heading}\n{body}")
        if found:
            leaks.append(f"{c.node_id or c.id} ({', '.join(found)})")
            continue
        parts = split_exact(body, DEFAULT_MAX_CONTENT_CHARS - len(heading) - 2 * MIN_TAIL_CHARS - 2)  # never full
        base = c.id
        if len(parts) > 1 and len(chunk_id(base, 1)) > MAX_ID_CHARS:
            base = f"{base[:MAX_ID_CHARS - 20]}~{hashlib.sha256(base.encode()).hexdigest()[:12]}"
        for n, part in enumerate(parts or [""]):
            out.append({"chunk_id": chunk_id(base, n), "source_file": c.source_file, "node_id": c.node_id,
                        "node_type": c.node_type, "topic": topic, "content": f"{heading}\n\n{part}" if part else heading})
    _refuse_leaks(leaks)
    return out


def _pages(rows: Iterable[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    """Rows of the team table by page: the parts of one page are one list, in order."""
    rows = sorted(rows, key=lambda r: r["chunk_id"])
    first = {(r["node_id"], r["chunk_id"]) for r in rows}
    pages: dict[tuple[Optional[str], str], list[Mapping[str, Any]]] = {}
    for row in rows:
        page = (row["node_id"], _PART_RE.sub("", row["chunk_id"]))
        # an id may end like the number of a part, as in "issue#1234"
        pages.setdefault(page if page in first else (row["node_id"], row["chunk_id"]), []).append(row)
    return list(pages.values())


def _page_text(parts: Sequence[Mapping[str, Any]]) -> str:
    """A page as it was before ``collect_partner_chunks`` cut it, without the heading that each part carries."""
    split = [str(p["content"] or "").partition("\n\n") for p in parts]
    return "".join(body for _, _, body in split) or split[0][0]


def read_item(conn: Any, instance: str, node_id: str, *,
              longest: int = DEFAULT_MAX_CONTENT_CHARS) -> Optional[dict[str, Any]]:
    """One item of ``instance`` with its whole text; None when the store has no such item. ``truncated``: an older
    client clipped it, or sent more than the ``longest`` row that the store keeps."""
    rows = conn.execute(f"SELECT chunk_id, node_id, node_type, topic, content FROM {TEAM_TABLE} WHERE instance_id = ? "
                        "AND node_id = ?", [instance, node_id]).fetchall()
    pages = _pages(r for r in rows if r["node_id"] == node_id)  # to MySQL "Plan" and "plan" are one name
    if not pages:
        return None
    return {"node_type": pages[0][0]["node_type"], "topic": pages[0][0]["topic"], "text": "\n\n".join(map(_page_text, pages)),
            "truncated": any(len(row["content"]) >= longest or row["content"].endswith(CLIPPED) for page in pages for row in page)}


# --- sharing -------------------------------------------------------------------------------------


def _graph_nodes(kg_dir: Path) -> Iterator[dict[str, Any]]:
    """Every object with an ``id`` in the graphs under ``kg_dir``; an unreadable file is skipped."""
    def walk(obj: Any) -> Iterator[dict[str, Any]]:
        if isinstance(obj, dict):
            if isinstance(obj.get("id"), str):
                yield obj
            for value in obj.values():
                yield from walk(value)
        elif isinstance(obj, list):
            for item in obj:
                yield from walk(item)

    for path in sorted(Path(kg_dir).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        yield from walk(data)


def load_titles(kg_dir: Path) -> dict[str, str]:
    """The ``title`` of every node that has one."""
    found = {}
    for node in _graph_nodes(kg_dir):
        data = node.get("data")
        title = node.get("title") or (data.get("title") if isinstance(data, dict) else None)
        if isinstance(title, str) and title.strip():
            found[node["id"]] = " ".join(title.split())
    return found


def load_local_only(kg_dir: Path) -> set[str]:
    """Nodes marked ``"share": "local"``: they stay on the machine and in its repository."""
    return {node["id"] for node in _graph_nodes(kg_dir) if node.get("share") == LOCAL}


def _audiences(value: Any) -> frozenset[str]:
    if value == LOCAL:
        return frozenset()
    if value is True or value in ("team", EVERYONE):
        return frozenset({EVERYONE})
    if isinstance(value, str) and value.strip():
        return frozenset({value.strip()})
    if isinstance(value, (list, tuple)):
        out = set()
        for item in value:
            out |= _audiences(item)
        return frozenset(out)
    return frozenset()


def load_share_fields(kg_dir: Path) -> dict[str, frozenset[str]]:
    """``{node_id: audiences}`` from every node with a ``share`` field in the graphs under ``kg_dir``."""
    out: dict[str, set[str]] = {}
    for node in _graph_nodes(kg_dir):
        aud = _audiences(node.get("share"))
        if aud:
            out.setdefault(node["id"], set()).update(aud)
    return {k: frozenset(v) for k, v in out.items()}


@dataclass(frozen=True)
class ShareRow:
    node_id: str
    audience: str
    action: str
    expires_at: Optional[datetime] = None
    reason: Optional[str] = None
    created_by: Optional[str] = None


def _ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("T", " ")[:26])


def load_share_rows(conn: Any, owner_instance: str, *, now: Optional[datetime] = None) -> list[ShareRow]:
    """The owner's unexpired ``kg_share`` rows (none if the table is not installed)."""
    if not sql_dialect.table_exists(conn, SHARE_TABLE):
        return []
    now = now or datetime.now()
    rows = conn.execute(f"SELECT node_id, audience, action, expires_at, reason, created_by FROM {SHARE_TABLE} "
                        "WHERE owner_instance = ?", [owner_instance]).fetchall()
    out = []
    for r in rows:
        expires = _ts(r["expires_at"])
        if expires is not None and expires <= now:
            continue
        out.append(ShareRow(r["node_id"], r["audience"], r["action"], expires, r["reason"], r["created_by"]))
    return out


def add_share(conn: Any, owner_instance: str, node_id: str, *, audience: str = EVERYONE, action: str = "grant",
              created_by: Optional[str] = None, reason: Optional[str] = None,
              expires_days: Optional[int] = DEFAULT_GRANT_DAYS, now: Optional[datetime] = None) -> ShareRow:
    """Record a fast-lane grant (expires, default 30 days) or revoke (no expiry unless given)."""
    if action not in ("grant", "revoke"):
        raise ValueError("action must be 'grant' or 'revoke'")
    if audience != EVERYONE:
        check_instance_id(audience)
    if not isinstance(node_id, str) or not node_id.strip():
        raise ValueError("node_id is required")
    now = now or datetime.now()
    if action == "grant" and expires_days is None:
        raise ValueError("a table grant expires; a standing share belongs in the node's share field")
    expires = now + timedelta(days=expires_days) if expires_days is not None else None
    conn.execute(f"INSERT INTO {SHARE_TABLE} (owner_instance, node_id, audience, action, reason, created_by, "
                 "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 [owner_instance, node_id, audience, action, reason, created_by,
                  now.isoformat(sep=" ", timespec="milliseconds"),
                  expires.isoformat(sep=" ", timespec="milliseconds") if expires else None])
    conn.commit()
    return ShareRow(node_id, audience, action, expires, reason, created_by)


def _applies(audience: str, partner: str) -> bool:
    return audience == EVERYONE or audience == partner


def effective_shares(fields: Mapping[str, Iterable[str]], rows: Iterable[ShareRow], partner: str) -> set[str]:
    """Owner nodes shared with ``partner``: (field grants ∪ table grants) − table revokes. Revoke wins."""
    rows = list(rows)
    shared = {node for node, aud in fields.items() if any(_applies(a, partner) for a in aud)}
    shared |= {r.node_id for r in rows if r.action == "grant" and _applies(r.audience, partner)}
    shared -= {r.node_id for r in rows if r.action == "revoke" and _applies(r.audience, partner)}
    return shared


def share_drift(fields: Mapping[str, Iterable[str]], rows: Iterable[ShareRow]) -> list[dict[str, Any]]:
    """Table rows that differ from the KG's ``share`` fields, to fold into the KG or let expire."""
    out = []
    for r in rows:
        aud = set(fields.get(r.node_id, ()))
        in_field = EVERYONE in aud or r.audience in aud
        if r.action == "grant" and not in_field:
            out.append({"node_id": r.node_id, "audience": r.audience, "kind": "grant_not_in_kg",
                        "expires_at": r.expires_at.isoformat() if r.expires_at else None,
                        "fix": "add it to the node's share field, or let it expire"})
        elif r.action == "revoke" and in_field:
            out.append({"node_id": r.node_id, "audience": r.audience, "kind": "revoke_not_in_kg",
                        "fix": "remove it from the node's share field, then delete the revoke row"})
    return out


def shares_above_ceiling(node_ids: Iterable[str], ceiling: str,
                         resolve: Optional[Callable[..., tuple[Optional[str], str]]] = None) -> list[dict[str, str]]:
    """Shared nodes the ceiling withholds, with their tier. An unclassified node counts as
    ``internal_ops`` (fail closed), so under the default ceiling it must be classified to be served."""
    if resolve is None:
        from agentloom_runtime.memory.partition import resolve_partition as resolve
    limit = VISIBILITY_ORDER[ceiling]
    out = []
    for node in sorted(set(node_ids)):
        _category, tier = resolve(node)
        if VISIBILITY_ORDER.get(tier, VISIBILITY_ORDER["private_pii"]) > limit:
            out.append({"node_id": node, "tier": tier, "ceiling": ceiling})
    return out


class SharePolicy:
    """Effective sharing for one owner: the KG field plus the table, re-read at most every ``ttl_s``."""

    def __init__(self, owner_instance: str, *, fields: Callable[[], Mapping[str, Iterable[str]]],
                 connect: Callable[[], Any], ttl_s: float = 60.0):
        self.owner_instance = owner_instance
        self._fields = fields
        self._connect = connect
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._loaded_at: Optional[datetime] = None
        self._cache: tuple[Mapping[str, Iterable[str]], list[ShareRow]] = ({}, [])

    def invalidate(self) -> None:
        with self._lock:
            self._loaded_at = None

    def _current(self) -> tuple[Mapping[str, Iterable[str]], list[ShareRow]]:
        with self._lock:
            now = datetime.now()
            if self._loaded_at is None or (now - self._loaded_at).total_seconds() > self.ttl_s:
                conn = self._connect()
                try:
                    rows = load_share_rows(conn, self.owner_instance, now=now)
                finally:
                    conn.close()
                self._cache = (self._fields(), rows)
                self._loaded_at = now
            return self._cache

    def shared_with(self, partner: str) -> set[str]:
        fields, rows = self._current()
        return effective_shares(fields, rows, partner)

    def drift(self) -> list[dict[str, Any]]:
        fields, rows = self._current()
        return share_drift(fields, rows)


# --- reading -------------------------------------------------------------------------------------


def _item(row: Mapping[str, Any]) -> tuple[str, str]:
    """What a person shares, reads and finds as one thing; a long page is several rows of it."""
    return row["instance_id"], row["node_id"] or str(row["id"])


class TeamIndex:
    """In-process vectors of the team table, reloaded when its watermark changes."""

    def __init__(self, connect: Callable[[], Any]):
        self._connect = connect
        self._lock = threading.Lock()
        self._watermark: Any = None
        self._matrix = np.zeros((0, 0), dtype=np.float32)
        self._meta: list[dict[str, Any]] = []
        self._rows: list[dict[str, Any]] = []  # every row, also those without a vector
        self._texts: Optional[list[tuple[str, str]]] = None  # (id, folded text) of every row, made when first needed
        self._models: frozenset[str] = frozenset()

    def _load(self, conn: Any) -> None:
        mark = conn.execute(f"SELECT COUNT(*) AS n, MAX(updated_at) AS m FROM {TEAM_TABLE}").fetchone()
        watermark = (int(mark["n"] or 0), str(mark["m"]))
        if watermark == self._watermark:
            return
        rows = conn.execute(f"SELECT id, instance_id, chunk_id, source_file, node_id, node_type, topic, content, "
                            f"embedding, embedding_model FROM {TEAM_TABLE}").fetchall()
        vectors, meta, every, models = [], [], [], set()
        for r in rows:
            item = {k: r[k] for k in ("id", "instance_id", "chunk_id", "source_file", "node_id", "node_type",
                                      "topic", "content")}
            every.append(item)
            vec = r["embedding"]
            if isinstance(vec, (str, bytes)):
                vec = json.loads(vec)
            if vec:
                vectors.append(vec)
                meta.append(item)
                models.add(r["embedding_model"])
        if vectors:
            matrix = np.array(vectors, dtype=np.float32)
            matrix /= np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-9
        else:
            matrix = np.zeros((0, 0), dtype=np.float32)
        parts = Counter(map(_item, every))
        for item in every:
            item["parts"] = parts[_item(item)]
        self._matrix, self._meta, self._rows, self._watermark = matrix, meta, every, watermark
        self._texts, self._models = None, frozenset(models)

    def holds(self, model: str) -> bool:
        """Whether the rows have vectors that a query embedded with ``model`` can be compared with."""
        with self._lock:
            conn = self._connect()
            try:
                self._load(conn)
            finally:
                conn.close()
            return self._models == {model}

    def search(self, query_vec: Sequence[float], *, instances: Optional[Iterable[str]] = None,
               allow: Optional[Callable[[Mapping[str, Any]], bool]] = None, limit: int = 10) -> list[dict[str, Any]]:
        """Items ranked by cosine score, each by its best part; ``instances`` limits to those slices (an empty
        set: none), and ``allow`` decides row by row before the ``limit`` cut."""
        allowed = set(instances) if instances is not None else None
        if allowed is not None and not allowed:
            return []
        with self._lock:
            conn = self._connect()
            try:
                self._load(conn)
            finally:
                conn.close()
            matrix, meta = self._matrix, self._meta
        if matrix.size == 0:
            return []
        q = np.array(query_vec, dtype=np.float32)
        q /= np.linalg.norm(q) + 1e-9
        scores = matrix @ q
        order = np.argsort(-scores)
        out, items = [], set()
        for idx in order:
            m = meta[int(idx)]
            if (_item(m) in items or (allowed is not None and m["instance_id"] not in allowed)
                    or (allow is not None and not allow(m))):
                continue
            items.add(_item(m))
            out.append({**m, "score": float(scores[int(idx)]), "store": "l1.team", "search_mode": "vector-index"})
            if len(out) >= limit:
                break
        return out

    def search_words(self, query: str, *, allow: Callable[[Mapping[str, Any]], bool],
                     limit: int = 10) -> list[dict[str, Any]]:
        """Items that contain the query's words, best first, each by its best part (``kg.words``). No text leaves
        the process."""
        with self._lock:
            conn = self._connect()
            try:
                self._load(conn)
            finally:
                conn.close()
            if self._texts is None:
                self._texts = [(str(m["id"]), words.fold("\n".join((m["topic"] or "", (m["node_id"] or "").rpartition(":")[2],
                                                                    m["content"] or "")))) for m in self._rows]
            every, texts = self._rows, self._texts
        rows, found = {str(m["id"]): m for m in every if allow(m)}, {}
        for key, score in words.rank(query, (x for x in texts if x[0] in rows)):
            found.setdefault(_item(rows[key]), {**rows[key], "score": score, "store": "l1.team", "search_mode": "keyword"})
        return list(found.values())[:limit]


@dataclass(frozen=True)
class TeamView:
    """Who is asking: the owner (sees everything, unless ``spaces`` rules apply) or one partner."""

    instance: str
    owner: bool


def search_team(
    query: str,
    view: TeamView,
    *,
    settings: TeamSettings,
    index: TeamIndex,
    shares: Optional[SharePolicy] = None,
    top_k: int = 5,
    min_score: float = 0.3,
    embed: Optional[Callable[[str], Optional[list[float]]]] = None,
    owner_search: Optional[Callable[..., list[dict[str, Any]]]] = None,
    spaces: Optional["Spaces"] = None,
    plan_rows: Optional[Callable[[], Iterable[Mapping[str, Any]]]] = None,
) -> list[dict[str, Any]]:
    """Ranked hits for ``view``, each carrying ``instance_id`` and ``store``; identity is (instance, id).

    ``spaces`` replaces ``shares`` and the owner's view of every slice. ``plan_rows`` yields the owner's
    published plan chunks (``path``, ``title``, ``content``, ``embedding``), searched for the documents
    shared with a partner.
    """
    if not query or not query.strip():
        return []
    if settings.embedding_model == KEYWORDS:
        def embed(text: str) -> Optional[list[float]]:
            return None
    if embed is None:
        from agentloom_runtime.memory.embedding_provider import embed_query

        def embed(text: str) -> Optional[list[float]]:
            return embed_query(text, model=settings.embedding_model)  # the model the rows were embedded with
    if owner_search is None:
        from agentloom_runtime.kg.retrieval import search_kg as owner_search

    vec = embed(query.strip())
    visible: Mapping[tuple[str, str, str], tuple[str, ...]] = {}
    if spaces is not None:
        visible = spaces.visible_to(view.instance)

        def allow(m: Mapping[str, Any]) -> bool:
            return m["instance_id"] == view.instance or (m["instance_id"], "kg_node", m["node_id"]) in visible

        team_hits = (index.search(vec, limit=top_k, allow=allow) if vec and index.holds(settings.embedding_model)
                     else index.search_words(query, limit=top_k, allow=allow))
    else:
        team_hits = index.search(vec, instances=None if view.owner else {view.instance}, limit=top_k) if vec else []
    if view.owner:
        owner_hits = owner_search(query, top_k=top_k, min_score=min_score)
    else:
        if spaces is not None:
            shared = {item for owner, kind, item in visible if owner == settings.owner_instance and kind == "kg_node"}
        else:
            shared = shares.shared_with(view.instance) if shares is not None else set()
        owner_hits = owner_search(query, top_k=top_k, min_score=min_score, max_visibility=settings.partner_ceiling,
                                  node_ids=shared, lexical=False) if shared else []
        if spaces is not None and plan_rows is not None and vec:
            paths = {item for owner, kind, item in visible if owner == settings.owner_instance and kind == "plan_doc"}
            team_hits = team_hits + _plan_hits(vec, plan_rows() if paths else (), paths, settings.owner_instance, top_k)
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for hit in owner_hits:
        item = {**hit, "instance_id": settings.owner_instance, "store": "l1.kg"}
        merged[(item["instance_id"], str(item.get("id")))] = item
    for hit in team_hits:
        if hit["score"] < min_score and hit.get("search_mode") != "keyword":
            continue  # ``min_score`` is a cosine; words have their own cut
        merged[(hit["instance_id"], str(hit["id"]))] = hit
    ranked = sorted(merged.values(), key=lambda h: h.get("score") or 0.0, reverse=True)[:top_k]
    if spaces is not None:
        mine = spaces.audiences_of(view.instance) if any(h["instance_id"] == view.instance for h in ranked) else {}
        for hit in ranked:
            kind = "plan_doc" if hit["store"] == "l1.plan" else "kg_node"
            item = (hit["instance_id"], kind, hit.get("node_id"))
            source = mine if hit["instance_id"] == view.instance else visible
            hit["kind"], hit["audience"] = kind, list(source.get(item, ())) or ["private"]
    return ranked


def _plan_hits(vec: Sequence[float], rows: Iterable[Mapping[str, Any]], paths: set[str], owner: str,
               limit: int) -> list[dict[str, Any]]:
    """The owner's plan chunks from the shared documents only, ranked by cosine score."""
    q = np.array(vec, dtype=np.float32)
    q /= np.linalg.norm(q) + 1e-9
    rows, out = [row for row in rows if row.get("path") in paths], []
    parts = Counter(row["path"] for row in rows)
    for row in rows:
        if not row.get("embedding"):
            continue
        v = np.array(row["embedding"], dtype=np.float32)
        if v.shape != q.shape:
            continue
        out.append({"id": row.get("id"), "instance_id": owner, "store": "l1.plan", "node_id": row["path"],
                    "node_type": "plan", "topic": row.get("title"), "content": row.get("content"), "parts": parts[row["path"]],
                    "score": float(v @ q / (np.linalg.norm(v) + 1e-9)), "search_mode": "vector-index"})
    return sorted(out, key=lambda h: h["score"], reverse=True)[:limit]


__all__ = [
    "DEFAULT_GRANT_DAYS", "EVERYONE", "ID_SEP", "LOCAL", "PARTNER_CEILINGS", "SECRET_PATTERNS", "SHARE_TABLE", "STATE_TABLE",
    "TEAM_TABLE", "SharePolicy", "ShareRow", "TeamChunk", "TeamIndex", "TeamSettings", "TeamSyncRefused",
    "TeamSyncResult", "TeamView", "add_share", "check_instance_id", "collect_partner_chunks", "effective_shares",
    "find_secrets", "KEYWORDS", "reindex", "load_local_only", "load_share_fields", "load_share_rows", "parse_chunks", "read_item",
    "remove_instance", "search_team", "share_drift", "shares_above_ceiling", "sync_instance", "sync_status", "team_spec",
]

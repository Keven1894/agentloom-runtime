"""Layer 0 working-session memory.

Read/write operations for cross-host session continuity. All lookups key on
``(agent_id, operator_id, workspace_key, lane)``; nothing here reads
editor-local storage, and no session lookup filters on a machine name,
filesystem path, or IDE.

Machine names appear in exactly two places, both advisory. They are written as
provenance on sessions and checkpoints, and they identify rows in
``session_hosts``, which records which machines are active in a session so a
human can be told that someone else is already working here. Neither reaches a
session-lookup predicate.
"""

from __future__ import annotations

import hashlib
import json
import sys
import uuid
import zlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Optional

from agentloom_runtime.db import connect
from agentloom_runtime.db import dialect as sql
from agentloom_runtime.memory import index_events
from agentloom_runtime.session.identity import DEFAULT_LANE, HostContext
from agentloom_runtime.session.index import (
    ArchiveHit,
    TranscriptChunk,
    apply_turn_overlay,
    chunk_document,
    cjk_runs,
    decode_vector,
    encode_vector,
    fuse_channels,
    hybrid_rank,
    snippet as make_snippet,
)
from agentloom_runtime.session.transcript import TranscriptDocument

__all__ = [
    "ArchiveHit",
    "archive_transcript",
    "LanesUnavailableError",
    "ResumePack",
    "SessionInUseError",
    "SessionOpenError",
    "SessionRecord",
    "TranscriptRecord",
    "checkpoint",
    "close_session",
    "list_session_hosts",
    "live_hosts",
    "touch_host",
    "get_session_lineage",
    "get_workspace_session_tree",
    "index_transcript",
    "compact_embeddings",
    "count_transcripts",
    "index_workspace",
    "add_workspace_alias",
    "hours_since_last_checkpoint",
    "is_auto_checkpoint",
    "list_workspace_aliases",
    "resolve_workspace_key",
    "list_checkpoints",
    "session_progress",
    "stopping_points",
    "list_decisions",
    "list_transcripts",
    "load_transcript",
    "get_transcript_record",
    "get_transcript_search_state",
    "index_pending_transcripts",
    "set_transcript_title",
    "set_transcript_presentation",
    "normalize_presentation",
    "open_session",
    "park_session",
    "render_other_lanes",
    "render_resume_pack",
    "resume",
    "set_session_title",
    "search_archive",
    "search_sessions",
    "store_transcript",
]

CHECKPOINT_SCHEMA_VERSION = 1

# Marks a checkpoint written by automation rather than by a human stopping to
# say where things stand. Recorded in `payload_json` rather than a column: it
# changes how the row is *read*, not how it is looked up, and a free-form key
# costs no migration.
AUTO_CHECKPOINT_PAYLOAD = {"checkpoint_kind": "auto"}

# How long a machine keeps counting as active in a session after its last
# recorded activity. The two ways of being wrong are not symmetric: calling a
# finished host "live" costs an unnecessary lane, while calling a working host
# "gone" invites the fork that parks it. So the window is generous, and there
# is an explicit override for the case it gets wrong.
DEFAULT_LIVE_WINDOW_MINUTES = 240

# Hours of silence after which an open lane is probably finished work that
# nobody parked. Far longer than the liveness window, because these answer
# different questions: liveness asks "is someone working right now", this asks
# "did you walk away from this in a previous week".
DEFAULT_STALE_LANE_HOURS = 72

_SESSION_COLUMNS = (
    "session_id, agent_id, operator_id, workspace_key, lane, parent_session_id, "
    "fork_checkpoint_id, fork_reason, status, title, workspace_path_hint, "
    "host_hint, ide_hint, created_at, updated_at, last_checkpoint_at"
)

_CHECKPOINT_COLUMNS = (
    "checkpoint_id, session_id, schema_version, created_at, host_hint, ide_hint, "
    "vcs_head, vcs_branch, vcs_status_summary, open_plan_path, next_action, "
    "decisions_json, transcript_citations_json, payload_json"
)
_UNOBSERVED = object()


def _as_json(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _from_json(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def as_naive_datetime(value: Any) -> Optional[datetime]:
    """Host file mtimes arrive as Unix timestamps; MySQL DATETIME is naive local."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone().replace(tzinfo=None)
        return value
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value)
    return None


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        # A computed timestamp from the SQLite store ('YYYY-MM-DD HH:MM:SS.fff').
        try:
            return datetime.fromisoformat(value).isoformat()
        except ValueError:
            return value
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _col(row: Any, name: str, default: Any = None) -> Any:
    """Read a column that older rows, or hand-built test rows, may not carry."""
    if isinstance(row, dict):
        return row.get(name, default)
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return default


def _live_window_minutes() -> int:
    """Minutes of silence after which a machine stops counting as active."""
    import os

    raw = os.environ.get("AGENTLOOM_SESSION_LIVE_MINUTES")
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_LIVE_WINDOW_MINUTES


def _stale_lane_hours() -> int:
    """Hours of silence after which an open lane is worth asking about."""
    import os

    raw = os.environ.get("AGENTLOOM_SESSION_STALE_LANE_HOURS")
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_STALE_LANE_HOURS


class SessionOpenError(RuntimeError):
    """A session could not be opened, for a reason the operator can act on.

    Every subclass carries a message that names the next step, so a caller can
    print it verbatim instead of surfacing a database error about a generated
    column nobody at the keyboard has heard of.
    """


class LanesUnavailableError(SessionOpenError):
    """Raised when the database still keys open sessions without the lane."""


class SessionInUseError(SessionOpenError):
    """Raised when an operation would displace a session another host is using.

    Carries the live hosts so the caller can name them instead of making the
    operator go and look.
    """

    def __init__(self, session_id: str, hosts: list[dict[str, Any]]):
        self.session_id = session_id
        self.hosts = hosts
        where = ", ".join(
            f"{h.get('host')} (last seen {h.get('last_seen_at')})" for h in hosts
        )
        super().__init__(
            f"session {session_id} is still active on {where}. "
            "Forking would park it out from under that host."
        )


@dataclass
class SessionRecord:
    session_id: str
    agent_id: str
    operator_id: str
    workspace_key: str
    status: str
    lane: str = DEFAULT_LANE
    parent_session_id: Optional[str] = None
    fork_checkpoint_id: Optional[str] = None
    fork_reason: Optional[str] = None
    title: Optional[str] = None
    workspace_path_hint: Optional[str] = None
    host_hint: Optional[str] = None
    ide_hint: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    last_checkpoint_at: Optional[str] = None

    @classmethod
    def from_row(cls, row: Any) -> "SessionRecord":
        return cls(
            session_id=row["session_id"],
            agent_id=row["agent_id"],
            operator_id=row["operator_id"],
            workspace_key=row["workspace_key"],
            status=row["status"],
            lane=_col(row, "lane") or DEFAULT_LANE,
            parent_session_id=_col(row, "parent_session_id"),
            fork_checkpoint_id=_col(row, "fork_checkpoint_id"),
            fork_reason=_col(row, "fork_reason"),
            title=row["title"],
            workspace_path_hint=row["workspace_path_hint"],
            host_hint=row["host_hint"],
            ide_hint=row["ide_hint"],
            created_at=_iso(row["created_at"]),
            updated_at=_iso(row["updated_at"]),
            last_checkpoint_at=_iso(row["last_checkpoint_at"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ResumePack:
    """Everything an agent needs to continue work on another host."""

    session: SessionRecord
    checkpoint: Optional[dict[str, Any]] = None
    # Other machines currently active in this session. Advisory: it changes
    # what the operator is asked, never which session was found.
    live_hosts: list[dict[str, Any]] = field(default_factory=list)
    # This identity's other open lanes. Also advisory, and for the opposite
    # reason: nothing expires a session, so a lane somebody finished with stays
    # open and keeps its slot until a human parks it.
    other_lanes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session": self.session.to_dict(),
            "checkpoint": self.checkpoint,
            "live_hosts": self.live_hosts,
            "other_lanes": self.other_lanes,
        }


def _fetch_session(conn: Any, session_id: str) -> Optional[SessionRecord]:
    row = conn.execute(
        f"SELECT {_SESSION_COLUMNS} FROM agent_sessions WHERE session_id = ?",
        [session_id],
    ).fetchone()
    return SessionRecord.from_row(row) if row else None


def _find_open(
    conn: Any,
    agent_id: str,
    operator_id: str,
    workspace_key: str,
    lane: str = DEFAULT_LANE,
):
    return conn.execute(
        f"""
        SELECT {_SESSION_COLUMNS} FROM agent_sessions
        WHERE agent_id = ? AND operator_id = ? AND workspace_key = ? AND lane = ?
          AND status = 'open'
        LIMIT 1
        """,
        [agent_id, operator_id, workspace_key, lane],
    ).fetchone()


def _host_row(row: Any) -> dict[str, Any]:
    return {
        "host": row["host"],
        "ide": row["ide"],
        "first_seen_at": _iso(row["first_seen_at"]),
        "last_seen_at": _iso(row["last_seen_at"]),
    }


def _touch_host(conn: Any, session_id: str, host: HostContext, *, commit: bool = True) -> None:
    """Record that this machine is active in this session, as of now.

    ``last_seen_at`` is written explicitly rather than by ON UPDATE, so a row
    only moves when a host actually does something — the lesson 012 learned
    about letting the server stamp a column behind the application's back.
    """
    d = sql.of(conn)
    now = sql.now(d)
    conn.execute(
        f"""
        INSERT INTO session_hosts (session_id, host, ide, first_seen_at, last_seen_at)
        VALUES (?, ?, ?, {now}, {now})
        {sql.upsert(d, ["session_id", "host"], {"ide": sql.incoming(d, "ide"), "last_seen_at": now})}
        """,
        [session_id, host.host_hint, host.ide_hint],
    )
    if commit:
        conn.commit()


def _live_hosts(
    conn: Any,
    session_id: str,
    exclude_host: Optional[str] = None,
    within_minutes: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Machines recently active in this session, newest first.

    The freshness arithmetic runs server-side on purpose. Comparing a
    server-written timestamp against the calling machine's clock would make the
    answer depend on how well two hosts agree about the time, which is exactly
    the kind of skew this layer exists to tolerate.
    """
    window = int(_live_window_minutes() if within_minutes is None else within_minutes)
    rows = conn.execute(
        f"""
        SELECT host, ide, first_seen_at, last_seen_at FROM session_hosts
        WHERE session_id = ? AND last_seen_at >= {sql.minutes_ago(sql.of(conn), window)}
        ORDER BY last_seen_at DESC
        """,
        [session_id],
    ).fetchall()
    return [_host_row(r) for r in rows if not exclude_host or r["host"] != exclude_host]


def _other_open_lanes(
    conn: Any,
    agent_id: str,
    operator_id: str,
    workspace_key: str,
    exclude_lane: str,
) -> list[dict[str, Any]]:
    """This identity's open sessions in other lanes, oldest activity first.

    A lane is created by whoever needs one and closed by nobody: nothing
    expires an open session, so a work stream that was finished and walked away
    from keeps its slot and goes on looking live to the next machine. Resume is
    the one moment somebody is certainly reading, which makes it the only place
    this can be said where it will be heard.

    Advisory in the same sense as ``live_hosts``: it never changes which
    session was found.
    """
    stale_after = _stale_lane_hours()
    d = sql.of(conn)
    seen = sql.greatest(d, "COALESCE(last_checkpoint_at, updated_at)", "updated_at")
    rows = conn.execute(
        f"""
        SELECT session_id, lane, title,
               {seen} AS seen_at,
               {sql.hours_since(d, seen)} AS idle_hours
        FROM agent_sessions
        WHERE agent_id = ? AND operator_id = ? AND workspace_key = ?
          AND lane <> ? AND status = 'open'
        ORDER BY idle_hours DESC
        """,
        [agent_id, operator_id, workspace_key, exclude_lane],
    ).fetchall()
    return [
        {
            "session_id": _col(r, "session_id"),
            "lane": _col(r, "lane"),
            "title": _col(r, "title"),
            "last_active_at": _iso(_col(r, "seen_at")),
            "idle_hours": int(_col(r, "idle_hours") or 0),
            "stale": int(_col(r, "idle_hours") or 0) >= stale_after,
        }
        for r in rows
    ]


def _implied_activity(
    conn: Any,
    session_id: str,
    exclude_host: Optional[str] = None,
    within_minutes: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Recent activity inferred from the session row, for hosts with no heartbeat.

    ``session_hosts`` is only written by lane-aware code, so during a rollout —
    or against any host still running an older release — it is empty, and a
    guard that trusted it alone would wave through exactly the case it exists
    to stop. The session's own ``host_hint`` and timestamps are written by every
    version, which makes them the floor this can never fall below.

    Used only to refuse a destructive action, never to resolve a session.
    """
    window = int(_live_window_minutes() if within_minutes is None else within_minutes)
    d = sql.of(conn)
    seen = sql.greatest(d, "COALESCE(last_checkpoint_at, updated_at)", "updated_at")
    row = conn.execute(
        f"""
        SELECT host_hint, ide_hint, {seen} AS seen_at
        FROM agent_sessions
        WHERE session_id = ?
          AND {seen} >= {sql.minutes_ago(d, window)}
        """,
        [session_id],
    ).fetchone()
    if not row or not row["host_hint"]:
        return []
    if exclude_host and row["host_hint"] == exclude_host:
        return []
    return [
        {
            "host": row["host_hint"],
            "ide": row["ide_hint"],
            "first_seen_at": None,
            "last_seen_at": _iso(row["seen_at"]),
        }
    ]


def touch_host(session_id: str, host: HostContext) -> None:
    """Record this machine's activity in a session."""
    conn = connect()
    try:
        _touch_host(conn, session_id, host)
    finally:
        conn.close()


def live_hosts(
    session_id: str,
    exclude_host: Optional[str] = None,
    within_minutes: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Machines recently active in a session, excluding one if asked."""
    conn = connect()
    try:
        return _live_hosts(conn, session_id, exclude_host, within_minutes)
    finally:
        conn.close()


def get_session(session_id: str) -> Optional[SessionRecord]:
    """One session by id, or None. Used to check ownership before acting on it."""
    conn = connect()
    try:
        return _fetch_session(conn, session_id)
    finally:
        conn.close()


def list_session_hosts(session_id: str) -> list[dict[str, Any]]:
    """Every machine ever seen in a session, newest activity first."""
    conn = connect()
    try:
        rows = conn.execute(
            """
            SELECT host, ide, first_seen_at, last_seen_at FROM session_hosts
            WHERE session_id = ? ORDER BY last_seen_at DESC
            """,
            [session_id],
        ).fetchall()
        return [_host_row(r) for r in rows]
    finally:
        conn.close()


def open_session(
    agent_id: str,
    operator_id: str,
    workspace_key: str,
    title: Optional[str] = None,
    host: Optional[HostContext] = None,
    parent_session_id: Optional[str] = None,
    fork_checkpoint_id: Optional[str] = None,
    fork_reason: Optional[str] = None,
    lane: str = DEFAULT_LANE,
    force: bool = False,
) -> tuple[SessionRecord, bool]:
    """Return the open session for this identity and lane, creating it if absent.

    Returns ``(session, created)``. At most one open session can exist per
    identity and lane; the database enforces this with a unique generated key,
    so a concurrent opener loses the insert and reads the winner's row instead.

    Forking parks the session it forks from, which is correct for a handoff and
    destructive during concurrent work. When another machine is still active in
    that session this raises :class:`SessionInUseError` rather than parking it;
    ``force`` overrides, and picking a different ``lane`` avoids the collision
    altogether.
    """
    conn = connect()
    try:
        existing = _find_open(conn, agent_id, operator_id, workspace_key, lane)
        if existing and parent_session_id:
            if not force:
                mine = host.host_hint if host else None
                intruders = _live_hosts(
                    conn, existing["session_id"], exclude_host=mine
                ) or _implied_activity(conn, existing["session_id"], exclude_host=mine)
                if intruders:
                    raise SessionInUseError(existing["session_id"], intruders)
            conn.execute(
                "UPDATE agent_sessions SET status = 'parked', "
                f"updated_at = {sql.now(sql.of(conn))} WHERE session_id = ?",
                [existing["session_id"]],
            )
            conn.commit()
            existing = None

        if existing:
            if host:
                _touch_host(conn, existing["session_id"], host)
            return SessionRecord.from_row(existing), False

        if parent_session_id and not fork_checkpoint_id:
            cp_row = _latest_checkpoint(conn, parent_session_id)
            if cp_row:
                fork_checkpoint_id = cp_row["checkpoint_id"]
            if not fork_reason:
                fork_reason = "continuation"

        session_id = str(uuid.uuid4())
        try:
            conn.execute(
                """
                INSERT INTO agent_sessions
                    (session_id, agent_id, operator_id, workspace_key, lane,
                     parent_session_id, fork_checkpoint_id, fork_reason,
                     status, title, workspace_path_hint, host_hint, ide_hint)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)
                """,
                [
                    session_id,
                    agent_id,
                    operator_id,
                    workspace_key,
                    lane,
                    parent_session_id,
                    fork_checkpoint_id,
                    fork_reason,
                    title,
                    host.workspace_path_hint if host else None,
                    host.host_hint if host else None,
                    host.ide_hint if host else None,
                ],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            existing = _find_open(conn, agent_id, operator_id, workspace_key, lane)
            if existing:
                return SessionRecord.from_row(existing), False
            # Losing the insert with no open session in *this* lane means the
            # unique key still spans only (agent, operator, workspace): the
            # database is mid-rollout, with 016 applied and 017 not. Say that,
            # rather than surfacing a bare integrity error from a generated
            # column nobody reading this call has heard of.
            other_lane = conn.execute(
                "SELECT lane FROM agent_sessions WHERE agent_id = ? AND operator_id = ? "
                "AND workspace_key = ? AND status = 'open' LIMIT 1",
                [agent_id, operator_id, workspace_key],
            ).fetchone()
            if other_lane and other_lane["lane"] != lane:
                raise LanesUnavailableError(
                    f"cannot open lane '{lane}': this database still allows only one "
                    f"open session per identity, and lane '{other_lane['lane']}' holds "
                    "it. Apply migration 017 (agentloom-session init) once every host "
                    "runs lane-aware code."
                ) from None
            raise

        record = _fetch_session(conn, session_id)
        assert record is not None
        if host:
            _touch_host(conn, session_id, host)
        return record, True
    finally:
        conn.close()


def checkpoint(
    session_id: str,
    next_action: Optional[str] = None,
    open_plan_path: Optional[str] = None,
    vcs_head: Optional[str] = None,
    vcs_branch: Optional[str] = None,
    vcs_status_summary: Optional[str] = None,
    decisions: Optional[list[Any]] = None,
    transcript_citations: Optional[list[Any]] = None,
    payload: Optional[dict[str, Any]] = None,
    host: Optional[HostContext] = None,
    source_token_id: Optional[str] = None,
    *,
    event_id: Optional[str] = None,
    occurred_at: Optional[str] = None,
    expected_checkpoint_id: Optional[str] | object = _UNOBSERVED,
    check_previous: bool = False,
) -> str:
    """Record a resume point for a session. Returns the checkpoint id.

    ``source_token_id`` is the id of the service token that made the call. Only the session
    service passes it (from the authenticated principal, never from the request); a client that
    talks to the database directly leaves it ``None``. The column is part of the statement only
    when a value is given, so a database that has not been migrated yet still accepts every
    other writer.

    Guarded events carry a UUID, an offset-aware occurrence time and the observed predecessor.
    Explicit ``None`` means the session had no checkpoint. An omitted predecessor does not
    qualify as an observation. A stale event is retained in history without moving progress.
    """
    guarded = (check_previous or event_id is not None or occurred_at is not None
               or expected_checkpoint_id is not _UNOBSERVED)
    digest = None
    if guarded:
        if (check_previous is not True or not isinstance(event_id, str)
                or not isinstance(occurred_at, str) or expected_checkpoint_id is _UNOBSERVED):
            raise ValueError("a guarded checkpoint needs an event ID, time and observed predecessor")
        checkpoint_id = str(uuid.UUID(event_id))
        if datetime.fromisoformat(occurred_at.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("occurred_at must include a timezone")
        if expected_checkpoint_id is not None and not isinstance(expected_checkpoint_id, str):
            raise ValueError("expected_checkpoint_id must be a checkpoint ID or null")
        # The writer's current credential is transport metadata. A repeat with a
        # rotated credential must return the original event and its original source.
        body = dict(session_id=session_id, next_action=next_action, open_plan_path=open_plan_path,
                    vcs_head=vcs_head, vcs_branch=vcs_branch, vcs_status_summary=vcs_status_summary,
                    decisions=decisions, transcript_citations=transcript_citations, payload=payload,
                    host=asdict(host) if host else None, occurred_at=occurred_at,
                    expected_checkpoint_id=expected_checkpoint_id, check_previous=check_previous)
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
                                          separators=(",", ":"), default=str).encode()).hexdigest()
    else:
        checkpoint_id = str(uuid.uuid4())
    if payload is not None and "checkpoint_event" in payload:
        raise ValueError("checkpoint_event is reserved metadata")

    stamp, mark = (", source_token_id", ", ?") if source_token_id else ("", "")
    conn = connect()
    try:
        dialect = sql.of(conn)
        if dialect == sql.SQLITE:
            conn.execute("BEGIN IMMEDIATE")
        lock = " FOR UPDATE" if dialect == sql.MYSQL else ""
        session = conn.execute("SELECT status FROM agent_sessions WHERE session_id = ?" + lock,
                               [session_id]).fetchone()
        if session is None:
            raise ValueError("unknown session")
        if guarded:
            existing = conn.execute(
                "SELECT checkpoint_id, session_id, payload_json FROM session_checkpoints WHERE checkpoint_id = ?",
                [checkpoint_id],
            ).fetchone()
            if existing:
                if existing["session_id"] != session_id or _checkpoint_event(existing).get("body_sha256") != digest:
                    raise ValueError("checkpoint event ID was already used for a different body")
                conn.rollback()
                return checkpoint_id

        previous = _latest_checkpoint(conn, session_id)
        previous_id = previous["checkpoint_id"] if previous else None
        previous_event = _checkpoint_event(previous)
        historical = guarded and (expected_checkpoint_id != previous_id or session["status"] != "open")
        if guarded or previous_event:
            payload = dict(payload or {})
            payload["checkpoint_event"] = {
                "event_id": checkpoint_id,
                "occurred_at": occurred_at or datetime.now(timezone.utc).isoformat(),
                "expected_checkpoint_id": expected_checkpoint_id if guarded else None,
                "observed_checkpoint_id": previous_id,
                "historical": historical,
                "sequence": previous_event.get("sequence", 0) + 1,
                "body_sha256": digest,
            }
        conn.execute(
            f"""
            INSERT INTO session_checkpoints
                (checkpoint_id, session_id, schema_version, host_hint, ide_hint,
                 vcs_head, vcs_branch, vcs_status_summary, open_plan_path, next_action,
                 decisions_json, transcript_citations_json, payload_json{stamp})
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{mark})
            """,
            [
                checkpoint_id,
                session_id,
                CHECKPOINT_SCHEMA_VERSION,
                host.host_hint if host else None,
                host.ide_hint if host else None,
                vcs_head,
                vcs_branch,
                vcs_status_summary,
                open_plan_path,
                next_action,
                _as_json(decisions),
                _as_json(transcript_citations),
                _as_json(payload),
                *([source_token_id] if source_token_id else []),
            ],
        )
        if not historical:
            now = sql.now(dialect)
            conn.execute(
                f"UPDATE agent_sessions SET last_checkpoint_at = {now}, updated_at = {now} "
                "WHERE session_id = ?",
                [session_id],
            )
            if host:
                _touch_host(conn, session_id, host, commit=False)
        conn.commit()
        return checkpoint_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _checkpoint_provenance(conn: Any, checkpoint_id: str, agent_id: str) -> dict[str, Any]:
    """Which device wrote a checkpoint, named by the note of the token that wrote it.

    ``{"source": "<note>", "revoked": bool}`` when the writer's token is known and belongs to
    ``agent_id``; ``{"source": "unknown"}`` otherwise: a row written before the column existed,
    by a client that talks to the database directly, by a purged token, or on a store without a
    token table. A token that belongs to another agent is never resolved, so one person's device
    names do not reach another person (a team partner resuming sees no owner devices).

    Provenance is shown, never used as a filter, and grants nothing. It must never make a
    resume fail: any lookup error (an unmigrated database, no token table) reads as unknown.
    """
    unknown: dict[str, Any] = {"source": "unknown"}
    try:
        row = conn.execute(
            "SELECT t.agent_id AS agent_id, t.note AS note, t.revoked_at AS revoked_at "
            "FROM session_checkpoints c JOIN session_service_tokens t ON t.token_id = c.source_token_id "
            "WHERE c.checkpoint_id = ?",
            [checkpoint_id],
        ).fetchone()
    except Exception:  # noqa: BLE001 - provenance is advisory
        return unknown
    if row is None or row["agent_id"] != agent_id:
        return unknown
    note = (row["note"] or "").strip()
    if not note:
        return unknown
    return {"source": note, "revoked": row["revoked_at"] is not None}


def _checkpoint_from_row(row: Any) -> dict[str, Any]:
    return {
        "checkpoint_id": row["checkpoint_id"],
        "session_id": row["session_id"],
        "schema_version": row["schema_version"],
        "created_at": _iso(row["created_at"]),
        "host_hint": row["host_hint"],
        "ide_hint": row["ide_hint"],
        "vcs_head": row["vcs_head"],
        "vcs_branch": row["vcs_branch"],
        "vcs_status_summary": row["vcs_status_summary"],
        "open_plan_path": row["open_plan_path"],
        "next_action": row["next_action"],
        "decisions": _from_json(row["decisions_json"]),
        "transcript_citations": _from_json(row["transcript_citations_json"]),
        "payload": _from_json(row["payload_json"]),
    }


def _checkpoint_event(row: Any) -> dict[str, Any]:
    payload = _from_json(row["payload_json"]) if row is not None else None
    event = payload.get("checkpoint_event") if isinstance(payload, dict) else None
    return event if isinstance(event, dict) and event.get("event_id") == row["checkpoint_id"] else {}


def _event_value(conn: Any, field: str) -> str:
    mysql = sql.of(conn) == sql.MYSQL
    payload = "payload_json" if mysql else "CASE WHEN JSON_VALID(payload_json) THEN payload_json END"

    def read(key: str) -> str:
        value = f"JSON_EXTRACT({payload}, '$.checkpoint_event.{key}')"
        return f"JSON_UNQUOTE({value})" if mysql else value

    return f"CASE WHEN {read('event_id')} = checkpoint_id THEN {read(field)} END"


def _current_checkpoint_filter(conn: Any) -> str:
    historical = _event_value(conn, "historical")
    return (f"COALESCE({historical}, 'false') != 'true'" if sql.of(conn) == sql.MYSQL
            else f"COALESCE({historical}, 0) != 1")


def _checkpoint_order(conn: Any) -> str:
    value = _event_value(conn, "sequence")
    cast_type = "UNSIGNED" if sql.of(conn) == sql.MYSQL else "INTEGER"
    return f"COALESCE(CAST(({value}) AS {cast_type}), 0) DESC, created_at DESC, checkpoint_id DESC"


def _latest_checkpoint(conn: Any, session_id: str) -> Any:
    return conn.execute(
        f"SELECT {_CHECKPOINT_COLUMNS} FROM session_checkpoints WHERE session_id = ? "
        f"AND {_current_checkpoint_filter(conn)} ORDER BY {_checkpoint_order(conn)} LIMIT 1",
        [session_id],
    ).fetchone()


def list_checkpoints(session_id: str, limit: int = 10, *, include_history: bool = False) -> list[dict[str, Any]]:
    """List progress checkpoints, or include historical conflicts for reconciliation."""
    conn = connect()
    try:
        current_only = "" if include_history else f" AND {_current_checkpoint_filter(conn)}"
        order = "created_at DESC, checkpoint_id DESC" if include_history else _checkpoint_order(conn)
        rows = conn.execute(
            f"""
            SELECT {_CHECKPOINT_COLUMNS} FROM session_checkpoints
            WHERE session_id = ?{current_only} ORDER BY {order} LIMIT ?
            """,
            [session_id, int(limit)],
        ).fetchall()
        return [_checkpoint_from_row(row) for row in rows]
    finally:
        conn.close()


def stopping_points(agent_id: str, limit: int = 20) -> list[ResumePack]:
    """Where an agent's work stopped, in every repository and on every computer: one entry for each lane.

    A lane's open session speaks for it, else the one parked last, which is what ``resume`` would continue. Open
    lanes come first, then the newest. Closed sessions are over and left out. Reading this marks no computer as active.
    """
    first = "CASE status WHEN 'open' THEN 0 ELSE 1 END, updated_at DESC, session_id"
    conn = connect()
    try:
        # To the database "Prices" and "prices" are one lane, as they are to ``resume``. "Ana" and "ana" may be two people: HEX.
        rows = conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM (SELECT {_SESSION_COLUMNS}, ROW_NUMBER() OVER "
            f"(PARTITION BY operator_id, workspace_key, lane ORDER BY {first}) AS place FROM agent_sessions "
            "WHERE agent_id = ? AND HEX(agent_id) = ? AND status IN ('open', 'parked')) AS lanes "
            f"WHERE place = 1 ORDER BY {first} LIMIT ?",
            [agent_id, agent_id.encode().hex().upper(), int(limit)],
        ).fetchall()
        return [ResumePack(record, next(iter(_checkpoints_with_origin(conn, record, 1)), None))
                for record in map(SessionRecord.from_row, rows)]
    finally:
        conn.close()


def session_progress(agent_id: str, session_id: str, limit: int = 20) -> Optional[tuple[SessionRecord, list[dict[str, Any]]]]:
    """An agent's own session with its checkpoints, newest first; ``None`` when there is no such session or it is
    another agent's, so that asking tells nobody which."""
    conn = connect()
    try:
        record = _fetch_session(conn, session_id)
        if record is None or record.agent_id != agent_id:
            return None
        return record, _checkpoints_with_origin(conn, record, limit)
    finally:
        conn.close()


def _checkpoints_with_origin(conn: Any, session: SessionRecord, limit: int) -> list[dict[str, Any]]:
    """A session's checkpoints, newest first, each with the computer that wrote it (``provenance``)."""
    rows = conn.execute(
        f"SELECT {_CHECKPOINT_COLUMNS} FROM session_checkpoints WHERE session_id = ? "
        f"AND {_current_checkpoint_filter(conn)} ORDER BY {_checkpoint_order(conn)} LIMIT ?",
        [session.session_id, int(limit)],
    ).fetchall()
    return [{**_checkpoint_from_row(row), "provenance": _checkpoint_provenance(conn, row["checkpoint_id"], session.agent_id)}
            for row in rows]


def get_checkpoint(session_id: str, checkpoint_id: str) -> Optional[dict[str, Any]]:
    """Read the receipt for an exact event, including one retained in history."""
    with connect() as conn:
        row = conn.execute(
            f"SELECT {_CHECKPOINT_COLUMNS} FROM session_checkpoints WHERE session_id = ? AND checkpoint_id = ?",
            [session_id, checkpoint_id],
        ).fetchone()
        return _checkpoint_from_row(row) if row else None


def checkpoint_storage_ready() -> bool:
    """Verify that the service can record source and event metadata."""
    with connect() as conn:
        conn.execute("SELECT source_token_id, payload_json FROM session_checkpoints LIMIT 0")
        conn.execute("SELECT status FROM agent_sessions LIMIT 0")
    return True


# Every table that files a row under a workspace, mapped to the column that
# must be pinned when a row is re-filed. Listed once, because a remap that
# moves the sessions but leaves the archive behind produces a workspace whose
# conversations cannot be searched from the key that now owns them.
#
# The pinned columns carry ON UPDATE CURRENT_TIMESTAMP. Letting them float
# would date every moved row to the day of the remap, which is worse here than
# it looks: `resume` falls back to the most recently updated *parked* session
# in a lane, so a years-old session recovered by an alias would outrank the one
# somebody actually paused yesterday.
_WORKSPACE_KEYED_TABLES: dict[str, Optional[str]] = {
    "agent_sessions": "updated_at",
    "session_transcripts": None,
    "session_transcript_chunks": "updated_at",
    "session_job_runs": None,
}


def resolve_workspace_key(workspace_key: str) -> str:
    """Map a derived workspace key through its alias, if one is registered.

    Called on the identity path of every command, so it is one indexed lookup
    and exactly one hop — `add_workspace_alias` refuses to point an alias at
    another alias, which makes a cycle impossible to create rather than
    something this has to detect.

    Fails open. If the database cannot be reached, the derived key is returned
    unchanged so offline commands like `whoami` keep working; anything that
    actually touches session state will fail on its own connection a moment
    later, with a better error than this one could give.
    """
    if not workspace_key:
        return workspace_key
    try:
        conn = connect()
    except Exception:
        return workspace_key
    try:
        row = conn.execute(
            "SELECT canonical_key FROM workspace_aliases WHERE alias_key = ?",
            [workspace_key],
        ).fetchone()
    except Exception:
        # Also covers a database that predates migration 019.
        return workspace_key
    finally:
        conn.close()
    return _col(row, "canonical_key") if row else workspace_key


def list_workspace_aliases() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT alias_key, canonical_key, note, created_at FROM workspace_aliases "
            "ORDER BY created_at DESC"
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "alias_key": _col(r, "alias_key"),
            "canonical_key": _col(r, "canonical_key"),
            "note": _col(r, "note"),
            "created_at": _iso(_col(r, "created_at")),
        }
        for r in rows
    ]


def add_workspace_alias(
    alias_key: str,
    canonical_key: str,
    note: Optional[str] = None,
    migrate_existing: bool = False,
) -> dict[str, Any]:
    """Register ``alias_key`` as another name for ``canonical_key``.

    Three refusals, each closing a way the table could stop being a flat
    one-hop map:

    - An alias may not equal its canonical key, which would be a no-op row that
      still costs a lookup.
    - A canonical key may not itself be an alias, because resolution is one
      hop; allowing it would silently drop the second.
    - An existing alias may not be pointed somewhere new by this call. Moving a
      workspace twice is a real situation, but it is not one to handle by
      accident, and the rows already filed under it need a decision.

    ``migrate_existing`` re-files rows already stored under the old key. That
    is the difference between "future lookups find the shared session" and
    "the work stranded under the old key becomes visible again".
    """
    alias_key = (alias_key or "").strip()
    canonical_key = (canonical_key or "").strip()
    if not alias_key or not canonical_key:
        raise ValueError("both the alias and the canonical workspace key are required")
    if alias_key == canonical_key:
        raise ValueError("an alias cannot point at itself")

    conn = connect()
    try:
        existing = conn.execute(
            "SELECT canonical_key FROM workspace_aliases WHERE alias_key = ?",
            [alias_key],
        ).fetchone()
        if existing:
            raise ValueError(
                f"{alias_key} is already an alias for {_col(existing, 'canonical_key')}"
            )
        chained = conn.execute(
            "SELECT canonical_key FROM workspace_aliases WHERE alias_key = ?",
            [canonical_key],
        ).fetchone()
        if chained:
            raise ValueError(
                f"{canonical_key} is itself an alias for "
                f"{_col(chained, 'canonical_key')}; point this one there instead"
            )

        conn.execute(
            "INSERT INTO workspace_aliases (alias_key, canonical_key, note) "
            "VALUES (?, ?, ?)",
            [alias_key, canonical_key, note],
        )

        moved: dict[str, int] = {}
        if migrate_existing:
            # `open_key` enforces one open session per identity and lane, so
            # re-filing an open session into a lane that already has one hits
            # a unique index. Caught here to name the fix, because the raw
            # error is a duplicate-entry message about a generated column
            # nobody at the keyboard has heard of.
            clash = conn.execute(
                """
                SELECT a.session_id, a.lane FROM agent_sessions a
                JOIN agent_sessions b
                  ON b.agent_id = a.agent_id AND b.operator_id = a.operator_id
                 AND b.lane = a.lane AND b.workspace_key = ?
                 AND b.status = 'open' AND b.session_id <> a.session_id
                WHERE a.workspace_key = ? AND a.status = 'open'
                LIMIT 1
                """,
                [canonical_key, alias_key],
            ).fetchone()
            if clash:
                raise ValueError(
                    f"session {_col(clash, 'session_id')} is open under the old key "
                    f"in lane '{_col(clash, 'lane')}', and that lane is already open "
                    f"under {canonical_key}. Park one of them first, then re-run."
                )

            for table, pinned in _WORKSPACE_KEYED_TABLES.items():
                if not sql.table_exists(conn, table):
                    continue  # e.g. the local SQLite store has no transcript archive
                before = conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE workspace_key = ?",
                    [alias_key],
                ).fetchone()
                count = int(_col(before, "n") or 0)
                if count:
                    keep = f", {pinned} = {pinned}" if pinned else ""
                    conn.execute(
                        f"UPDATE {table} SET workspace_key = ?{keep} "
                        "WHERE workspace_key = ?",
                        [canonical_key, alias_key],
                    )
                moved[table] = count
        conn.commit()
        return {
            "alias_key": alias_key,
            "canonical_key": canonical_key,
            "note": note,
            "moved": moved,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def hours_since_last_checkpoint(session_id: str) -> Optional[float]:
    """Age of the newest checkpoint in hours, or ``None`` if there is none.

    The arithmetic runs server-side for the same reason the liveness window
    does: comparing a server-written timestamp against the calling machine's
    clock would make the answer depend on how well two hosts agree about the
    time, which is the skew this layer exists to tolerate.

    ``None`` means "never checkpointed", which every caller should read as
    stale rather than as fresh.
    """
    conn = connect()
    try:
        row = conn.execute(
            f"""
            SELECT {sql.minutes_since(sql.of(conn), "MAX(created_at)")} AS age_minutes
            FROM session_checkpoints WHERE session_id = ? AND {_current_checkpoint_filter(conn)}
            """,
            [session_id],
        ).fetchone()
    finally:
        conn.close()
    age = _col(row, "age_minutes") if row else None
    return None if age is None else float(age) / 60.0


def list_decisions(
    session_id: str, limit: int = 50, include_lineage: bool = False
) -> list[dict[str, Any]]:
    """Decisions authored in a session's checkpoints, newest first.

    A decision is written into a checkpoint and then, at the CLI, never read
    again: the next checkpoint replaces what ``resume`` shows, so the only
    surface that ever displayed the older ones was the web UI. That made the
    most durable thing this layer collects the least reachable part of it.

    ``include_lineage`` walks the fork chain. A lane forked for a host switch
    inherits the reasoning that produced it, and stopping at the fork point
    would cut the list on how the session was created rather than on what was
    decided.

    ``limit`` bounds checkpoints read as well as decisions returned, so a long
    history cannot be pulled across the wire to be thrown away after the first
    screenful. A checkpoint normally carries at least one decision, so the two
    bounds agree in practice.
    """
    session_ids = [session_id]
    if include_lineage:
        lineage = get_session_lineage(session_id)
        session_ids += [a["session_id"] for a in lineage["ancestors"]]

    placeholders = ", ".join("?" for _ in session_ids)
    conn = connect()
    try:
        rows = conn.execute(
            f"""
            SELECT checkpoint_id, session_id, created_at, host_hint, decisions_json, payload_json
            FROM session_checkpoints
            WHERE session_id IN ({placeholders})
              AND {_current_checkpoint_filter(conn)}
              AND (decisions_json IS NOT NULL OR payload_json LIKE '%supersedes%')
            ORDER BY created_at DESC, checkpoint_id DESC
            LIMIT ?
            """,
            [*session_ids, int(limit)],
        ).fetchall()
    finally:
        conn.close()

    # Newest first, so a superseding checkpoint is seen before the one it replaces.
    superseded_by: dict[str, str] = {}
    for row in rows:
        payload = _from_json(_col(row, "payload_json")) or {}
        for old in (payload.get("supersedes") or []) if isinstance(payload, dict) else []:
            superseded_by.setdefault(str(old), _col(row, "checkpoint_id"))

    out: list[dict[str, Any]] = []
    for row in rows:
        checkpoint_id = _col(row, "checkpoint_id")
        for text in _from_json(_col(row, "decisions_json")) or []:
            out.append(
                {
                    "decision": text,
                    "checkpoint_id": checkpoint_id,
                    "session_id": _col(row, "session_id"),
                    "created_at": _iso(_col(row, "created_at")),
                    "host_hint": _col(row, "host_hint"),
                    "superseded_by": superseded_by.get(checkpoint_id),
                }
            )
            if len(out) >= limit:
                return out
    return out


def resume(
    agent_id: str,
    operator_id: str,
    workspace_key: str,
    lane: str = DEFAULT_LANE,
    host: Optional[HostContext] = None,
    peek: bool = False,
) -> Optional[ResumePack]:
    """Return the resume pack for an identity and lane, or ``None`` if empty.

    Prefers the open session. If none is open, falls back to the most recently
    updated parked session in the same lane, so a deliberate pause can still be
    picked up.

    Passing ``host`` records this machine as active in the session, which is
    what later lets another machine be told the lane is already occupied.
    ``peek`` suppresses that write: looking at a session from a second machine
    otherwise marks that machine active and makes the first one see contention
    that never happened.
    """
    conn = connect()
    try:
        row = _find_open(conn, agent_id, operator_id, workspace_key, lane)
        if row is None:
            row = conn.execute(
                f"""
                SELECT {_SESSION_COLUMNS} FROM agent_sessions
                WHERE agent_id = ? AND operator_id = ? AND workspace_key = ?
                  AND lane = ? AND status = 'parked'
                ORDER BY updated_at DESC LIMIT 1
                """,
                [agent_id, operator_id, workspace_key, lane],
            ).fetchone()
        if row is None:
            return None

        session = SessionRecord.from_row(row)
        latest = _latest_checkpoint(conn, session.session_id)

        # Read liveness before recording our own, or this host shows up as its
        # own company on the very first resume.
        others = _live_hosts(
            conn, session.session_id, exclude_host=host.host_hint if host else None
        )
        if host and session.status == "open" and not peek:
            _touch_host(conn, session.session_id, host)

        latest_checkpoint = _checkpoint_from_row(latest) if latest else None
        if latest_checkpoint:
            latest_checkpoint["provenance"] = _checkpoint_provenance(
                conn, latest_checkpoint["checkpoint_id"], session.agent_id
            )
        return ResumePack(
            session=session,
            checkpoint=latest_checkpoint,
            live_hosts=others,
            other_lanes=_other_open_lanes(
                conn, agent_id, operator_id, workspace_key, session.lane
            ),
        )
    finally:
        conn.close()


def search_sessions(
    agent_id: Optional[str] = None,
    operator_id: Optional[str] = None,
    workspace_key: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 20,
    lane: Optional[str] = None,
) -> list[SessionRecord]:
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("agent_id", agent_id),
        ("operator_id", operator_id),
        ("workspace_key", workspace_key),
        ("status", status),
        ("lane", lane),
    ):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))

    conn = connect()
    try:
        rows = conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM agent_sessions {where} "
            "ORDER BY updated_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [SessionRecord.from_row(row) for row in rows]
    finally:
        conn.close()


def set_session_title(session_id: str, title: str) -> Optional[SessionRecord]:
    """Rename a session, or return ``None`` if there is no such session.

    A title is set when the session is opened and never revisited, so it
    describes what somebody expected the work to be rather than what it became.
    That is tolerable for a parked session and misleading for a long-lived one:
    the title is the only human-readable field in ``tree``, so a stale one makes
    the DAG render a confident and wrong story about where work happened.

    ``updated_at`` is pinned in the UPDATE. It carries ``ON UPDATE
    CURRENT_TIMESTAMP``, so renaming a lane would otherwise stamp it as active
    and hide the very staleness the rename is usually correcting.
    """
    wanted = (title or "").strip()
    if not wanted:
        raise ValueError("a session title cannot be empty")
    conn = connect()
    try:
        if _fetch_session(conn, session_id) is None:
            return None
        conn.execute(
            "UPDATE agent_sessions SET title = ?, updated_at = updated_at "
            "WHERE session_id = ?",
            [wanted, session_id],
        )
        conn.commit()
        return _fetch_session(conn, session_id)
    finally:
        conn.close()


def _set_status(session_id: str, status: str) -> bool:
    conn = connect()
    try:
        # updated_at moves with the status. ``status <> ?`` keeps the old answer
        # for a no-op (parking a parked session returns False) on both stores.
        cursor = conn.execute(
            f"UPDATE agent_sessions SET status = ?, updated_at = {sql.now(sql.of(conn))} "
            "WHERE session_id = ? AND status <> ?",
            [status, session_id, status],
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def park_session(session_id: str) -> bool:
    """Pause a session without ending it. Frees the identity's open slot."""
    return _set_status(session_id, "parked")


def close_session(session_id: str) -> bool:
    return _set_status(session_id, "closed")


def get_session_lineage(session_id: str) -> dict[str, Any]:
    """Retrieve ancestor chain, current session, and direct child sessions."""
    conn = connect()
    try:
        current = _fetch_session(conn, session_id)
        if current is None:
            raise ValueError(f"session not found: {session_id}")

        ancestors: list[dict[str, Any]] = []
        curr_parent_id = current.parent_session_id
        visited = {session_id}
        while curr_parent_id and curr_parent_id not in visited:
            visited.add(curr_parent_id)
            parent = _fetch_session(conn, curr_parent_id)
            if parent is None:
                break
            ancestors.append(parent.to_dict())
            curr_parent_id = parent.parent_session_id

        child_rows = conn.execute(
            f"""
            SELECT {_SESSION_COLUMNS} FROM agent_sessions
            WHERE parent_session_id = ?
            ORDER BY created_at ASC
            """,
            [session_id],
        ).fetchall()
        children = [SessionRecord.from_row(r).to_dict() for r in child_rows]

        return {
            "session": current.to_dict(),
            "ancestors": ancestors,
            "children": children,
        }
    finally:
        conn.close()


def get_workspace_session_tree(workspace_key: str) -> list[dict[str, Any]]:
    """Return the hierarchical DAG of all sessions in a workspace."""
    conn = connect()
    try:
        rows = conn.execute(
            f"""
            SELECT {_SESSION_COLUMNS} FROM agent_sessions
            WHERE workspace_key = ?
            ORDER BY created_at ASC
            """,
            [workspace_key],
        ).fetchall()
        sessions = [SessionRecord.from_row(r).to_dict() for r in rows]

        session_map: dict[str, dict[str, Any]] = {
            s["session_id"]: {**s, "children": []} for s in sessions
        }
        roots: list[dict[str, Any]] = []
        for s in sessions:
            sid = s["session_id"]
            pid = s.get("parent_session_id")
            if pid and pid in session_map:
                session_map[pid]["children"].append(session_map[sid])
            else:
                roots.append(session_map[sid])
        return roots
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Transcript archive
# ---------------------------------------------------------------------------


class ArchiveUnavailableError(RuntimeError):
    """The transcript archive needs MySQL; the local SQLite store does not have it."""


class TranscriptConflictError(RuntimeError):
    """The archive already has this source reference under another identity."""


def _archive_connect():
    conn = connect()
    if sql.of(conn) != sql.MYSQL:
        conn.close()
        raise ArchiveUnavailableError(
            "The transcript archive (archive, index, search, transcripts, replay) needs "
            "MySQL. This instance uses the local SQLite store, which keeps sessions, "
            "checkpoints, lanes and decisions. Point AGENTLOOM_DB_* at a MySQL database "
            "or AGENTLOOM_SESSION_URL at a session service to use the archive."
        )
    return conn

_TRANSCRIPT_COLUMNS = (
    "transcript_id, session_id, source_host, source_ref, workspace_key, agent_id, "
    "operator_id, title, title_source, presentation_json, captured_at, turn_count, "
    "redaction_count, body_bytes, content_sha256"
)

TITLE_MAX_CHARS = 255
TITLE_SOURCE_DERIVED = "derived"
TITLE_SOURCE_USER = "user"
PRESENTATION_LOCALES = ("original", "en", "es")
PRESENTATION_FIELDS = ("title", "description")


def _parse_presentation(value: Any) -> Optional[dict[str, Any]]:
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    try:
        if key in row:
            return row[key]
    except TypeError:
        pass
    return default


def normalize_presentation(payload: Any) -> dict[str, Any]:
    """Keep title/description × original/en/es, plus optional translated turns."""
    if not isinstance(payload, dict):
        raise ValueError("presentation must be an object")
    out: dict[str, Any] = {}
    for field in PRESENTATION_FIELDS:
        raw = payload.get(field) or {}
        if not isinstance(raw, dict):
            continue
        loc = {
            locale: " ".join(str(raw[locale]).split())
            for locale in PRESENTATION_LOCALES
            if raw.get(locale)
        }
        if loc:
            out[field] = loc
    turns_raw = payload.get("turns")
    if isinstance(turns_raw, dict):
        cleaned_turns: dict[str, dict[str, list[str]]] = {}
        for locale, by_seq in turns_raw.items():
            if locale not in ("en", "es") or not isinstance(by_seq, dict):
                continue
            loc_map: dict[str, list[str]] = {}
            for seq, blocks in by_seq.items():
                if not isinstance(blocks, list):
                    continue
                texts = [str(b) for b in blocks]
                if texts:
                    loc_map[str(seq)] = texts
            if loc_map:
                cleaned_turns[str(locale)] = loc_map
        if cleaned_turns:
            out["turns"] = cleaned_turns
    if not out:
        raise ValueError("presentation needs at least one title, description, or translated turn")
    return out


def normalize_transcript_title(text: Optional[str]) -> Optional[str]:
    """Collapse whitespace and cap length. Empty becomes None (reset)."""
    if text is None:
        return None
    cleaned = " ".join(str(text).split())
    if not cleaned:
        return None
    return cleaned[:TITLE_MAX_CHARS]


def next_archive_title(
    derived: Optional[str],
    existing_title: Optional[str],
    existing_source: Optional[str],
) -> tuple[Optional[str], str]:
    """Choose the title written on an archive upsert.

    A user rename outlives the next capture. Derived titles follow the body.
    """
    if existing_source == TITLE_SOURCE_USER and existing_title:
        return existing_title, TITLE_SOURCE_USER
    return derived, TITLE_SOURCE_DERIVED


@dataclass
class TranscriptRecord:
    """Archive metadata. The body is fetched separately — it is large."""

    transcript_id: str
    session_id: Optional[str]
    source_host: str
    source_ref: str
    workspace_key: str
    agent_id: Optional[str] = None
    operator_id: Optional[str] = None
    title: Optional[str] = None
    title_source: str = TITLE_SOURCE_DERIVED
    presentation: Optional[dict[str, Any]] = None
    captured_at: Optional[str] = None
    turn_count: int = 0
    redaction_count: int = 0
    body_bytes: int = 0
    content_sha256: str = ""

    @classmethod
    def from_row(cls, row: Any) -> "TranscriptRecord":
        return cls(
            transcript_id=row["transcript_id"],
            session_id=row["session_id"],
            source_host=row["source_host"],
            source_ref=row["source_ref"],
            workspace_key=row["workspace_key"],
            agent_id=row["agent_id"],
            operator_id=row["operator_id"],
            title=row["title"],
            title_source=row["title_source"] or TITLE_SOURCE_DERIVED,
            presentation=_parse_presentation(_row_value(row, "presentation_json")),
            captured_at=_iso(row["captured_at"]),
            turn_count=int(row["turn_count"]),
            redaction_count=int(row["redaction_count"]),
            body_bytes=int(row["body_bytes"]),
            content_sha256=row["content_sha256"],
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def store_transcript(
    doc: TranscriptDocument,
    workspace_key: str,
    session_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    operator_id: Optional[str] = None,
    occurred_at: Any = None,
    source_token_id: Optional[str] = None,
) -> tuple[str, bool]:
    """Archive a normalized transcript using the legacy ``(id, changed)`` receipt."""
    transcript_id, changed, _ = _store_transcript(
        doc, workspace_key, session_id, agent_id, operator_id, occurred_at, source_token_id, require_queue=False,
    )
    return transcript_id, changed


def archive_transcript(
    doc: TranscriptDocument, workspace_key: str, agent_id: str,
    operator_id: Optional[str] = None, occurred_at: Any = None, source_token_id: Optional[str] = None,
) -> dict[str, Any]:
    """Commit one explicit archive and its lexical indexing event together."""
    if not agent_id or not doc.turns:
        raise ValueError("Archiving requires an agent identity and a readable conversation.")
    transcript_id, changed, search_state = _store_transcript(
        doc, workspace_key, None, agent_id, operator_id, occurred_at, source_token_id, require_queue=True,
    )
    return {"transcript_id": transcript_id, "archive_state": "stored" if changed else "unchanged",
            "search_state": search_state}


def _store_transcript(
    doc: TranscriptDocument, workspace_key: str, session_id: Optional[str], agent_id: Optional[str],
    operator_id: Optional[str], occurred_at: Any, source_token_id: Optional[str], *, require_queue: bool,
) -> tuple[str, bool, str]:
    body = json.dumps(doc.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    compressed = zlib.compress(body, 6)
    derived_title = normalize_transcript_title(doc.title)
    when = as_naive_datetime(occurred_at)
    stamp_col, stamp_mark = (", source_token_id", ", ?") if source_token_id else ("", "")
    stamp_set = ",\n                    source_token_id = ?" if source_token_id else ""

    conn = _archive_connect()
    try:
        queue = sql.table_exists(conn, "memory_index_events")
        if require_queue and not queue:
            raise ArchiveUnavailableError("Apply `agentloom-session init --group events` on the archive server first.")
        existing = conn.execute(
            "SELECT transcript_id, content_sha256, title, title_source, agent_id, workspace_key, presentation_json "
            "FROM session_transcripts WHERE source_host = ? AND source_ref = ? FOR UPDATE",
            [doc.source_host, doc.source_ref],
        ).fetchone()

        if existing and (existing["agent_id"] != agent_id or existing["workspace_key"].casefold() != workspace_key.casefold()):
            raise TranscriptConflictError("The conversation reference is unavailable for this archive identity.")
        changed = not existing or existing["content_sha256"] != digest
        if existing and not changed:
            transcript_id = existing["transcript_id"]
            if when is not None:
                _stamp_captured_at(conn, transcript_id, when)
        elif existing:
            transcript_id = existing["transcript_id"]
            title, title_source = next_archive_title(
                derived_title, existing["title"], existing["title_source"]
            )
            conn.execute(
                f"""
                UPDATE session_transcripts
                SET session_id = COALESCE(?, session_id),
                    operator_id = ?,
                    title = ?, title_source = ?,
                    turn_count = ?, redaction_count = ?, body_bytes = ?,
                    content_sha256 = ?, body_zlib = ?,
                    captured_at = COALESCE(?, captured_at){stamp_set}
                WHERE transcript_id = ?
                """,
                [
                    session_id,
                    operator_id,
                    title,
                    title_source,
                    doc.turn_count,
                    doc.redaction_count,
                    len(body),
                    digest,
                    compressed,
                    when,
                    *([source_token_id] if source_token_id else []),
                    transcript_id,
                ],
            )
            if when is not None:
                _stamp_chunk_captured_at(conn, transcript_id, when)
        else:
            transcript_id = str(uuid.uuid4())
            conn.execute(
                f"""
                INSERT INTO session_transcripts
                    (transcript_id, session_id, source_host, source_ref, workspace_key,
                     agent_id, operator_id, title, title_source, turn_count, redaction_count,
                     body_bytes, content_sha256, body_zlib, captured_at{stamp_col})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP(3)){stamp_mark})
                """,
                [
                    transcript_id,
                    session_id,
                    doc.source_host,
                    doc.source_ref,
                    workspace_key,
                    agent_id,
                    operator_id,
                    derived_title,
                    TITLE_SOURCE_DERIVED,
                    doc.turn_count,
                    doc.redaction_count,
                    len(body),
                    digest,
                    compressed,
                    when,
                    *([source_token_id] if source_token_id else []),
                ],
            )
        search_state = "untracked"
        if queue:
            presentation = existing["presentation_json"] if existing else None
            version = _transcript_index_version(digest, presentation)
            index_events.enqueue(conn, "transcript", transcript_id, version)
            if require_queue:
                search_state = _transcript_search_state(conn, transcript_id, version)
        conn.commit()
        return transcript_id, changed, search_state
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _stamp_captured_at(conn, transcript_id: str, when: datetime) -> None:
    conn.execute(
        "UPDATE session_transcripts SET captured_at = ? WHERE transcript_id = ?",
        [when, transcript_id],
    )
    _stamp_chunk_captured_at(conn, transcript_id, when)


def _stamp_chunk_captured_at(conn, transcript_id: str, when: datetime) -> None:
    conn.execute(
        "UPDATE session_transcript_chunks SET captured_at = ? WHERE transcript_id = ?",
        [when, transcript_id],
    )


def count_transcripts(
    workspace_key: Optional[str] = None,
    session_id: Optional[str] = None,
    source_ref: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> int:
    """Return the total number of archived transcripts matching the filters."""
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("workspace_key", workspace_key),
        ("session_id", session_id),
        ("source_ref", source_ref),
        ("agent_id", agent_id),
    ):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    conn = _archive_connect()
    try:
        row = conn.execute(
            f"SELECT COUNT(*) FROM session_transcripts {where}",
            params,
        ).fetchone()
        if not row:
            return 0
        return int(row[0])
    finally:
        conn.close()


def list_transcripts(
    workspace_key: Optional[str] = None,
    session_id: Optional[str] = None,
    source_ref: Optional[str] = None,
    limit: int = 20,
    offset: int = 0,
    agent_id: Optional[str] = None,
) -> list[TranscriptRecord]:
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("workspace_key", workspace_key),
        ("session_id", session_id),
        ("source_ref", source_ref),
        ("agent_id", agent_id),
    ):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    if offset > 0:
        params.append(int(offset))
        pagination = "LIMIT ? OFFSET ?"
    else:
        pagination = "LIMIT ?"

    conn = _archive_connect()
    try:
        rows = conn.execute(
            f"SELECT {_TRANSCRIPT_COLUMNS} FROM session_transcripts {where} "
            f"ORDER BY captured_at DESC {pagination}",
            params,
        ).fetchall()
        return [TranscriptRecord.from_row(row) for row in rows]
    finally:
        conn.close()


def get_transcript_record(transcript_id: str) -> Optional[TranscriptRecord]:
    conn = _archive_connect()
    try:
        row = conn.execute(
            f"SELECT {_TRANSCRIPT_COLUMNS} FROM session_transcripts WHERE transcript_id = ?",
            [transcript_id],
        ).fetchone()
        return TranscriptRecord.from_row(row) if row else None
    finally:
        conn.close()


def set_transcript_title(transcript_id: str, title: Optional[str]) -> TranscriptRecord:
    """Rename an archived conversation, or clear the name to restore the derived one.

    The compressed body is left alone: a rename is metadata, and rewriting the
    archive just to change a heading would look like the conversation changed.
    ``captured_at`` is pinned in the UPDATE so MySQL's ``ON UPDATE CURRENT_TIMESTAMP``
    does not float a renamed conversation to the top of the list.
    """
    wanted = normalize_transcript_title(title)
    conn = _archive_connect()
    try:
        row = conn.execute(
            f"SELECT {_TRANSCRIPT_COLUMNS}, body_zlib FROM session_transcripts "
            "WHERE transcript_id = ?",
            [transcript_id],
        ).fetchone()
        if row is None:
            raise KeyError(transcript_id)

        if wanted is None:
            derived = None
            if row["body_zlib"] is not None:
                payload = json.loads(zlib.decompress(row["body_zlib"]).decode("utf-8"))
                derived = normalize_transcript_title(
                    TranscriptDocument.from_dict(payload).title
                )
            conn.execute(
                "UPDATE session_transcripts SET title = ?, title_source = ?, "
                "captured_at = captured_at WHERE transcript_id = ?",
                [derived, TITLE_SOURCE_DERIVED, transcript_id],
            )
        else:
            conn.execute(
                "UPDATE session_transcripts SET title = ?, title_source = ?, "
                "captured_at = captured_at WHERE transcript_id = ?",
                [wanted, TITLE_SOURCE_USER, transcript_id],
            )
        conn.commit()
        updated = conn.execute(
            f"SELECT {_TRANSCRIPT_COLUMNS} FROM session_transcripts WHERE transcript_id = ?",
            [transcript_id],
        ).fetchone()
        return TranscriptRecord.from_row(updated)
    except KeyError:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_transcript_presentation(transcript_id: str, payload: Any) -> TranscriptRecord:
    """Store a trilingual listing pack without rewriting the conversation body.

    ``captured_at`` is pinned so a summarizer write does not float the row.
    Re-archiving does not touch this column.
    """
    pack = normalize_presentation(payload)
    conn = _archive_connect()
    try:
        row = conn.execute(
            "SELECT content_sha256 FROM session_transcripts WHERE transcript_id = ? FOR UPDATE",
            [transcript_id],
        ).fetchone()
        if row is None:
            raise KeyError(transcript_id)
        conn.execute(
            "UPDATE session_transcripts SET presentation_json = ?, "
            "captured_at = captured_at WHERE transcript_id = ?",
            [_as_json(pack), transcript_id],
        )
        if sql.table_exists(conn, "memory_index_events"):
            index_events.enqueue(conn, "transcript", transcript_id, _transcript_index_version(row["content_sha256"], pack))
        conn.commit()
        updated = conn.execute(
            f"SELECT {_TRANSCRIPT_COLUMNS} FROM session_transcripts WHERE transcript_id = ?",
            [transcript_id],
        ).fetchone()
        return TranscriptRecord.from_row(updated)
    except KeyError:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def load_transcript(
    transcript_id: Optional[str] = None,
    source_ref: Optional[str] = None,
    workspace_key: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> Optional[TranscriptDocument]:
    """Fetch and decompress one archived conversation.

    With neither identifier, returns the most recent transcript for the
    workspace — the common "show me what we were just doing" case.
    """
    if transcript_id:
        where, params = "WHERE transcript_id = ?", [transcript_id]
    elif source_ref:
        where, params = "WHERE source_ref = ?", [source_ref]
    elif workspace_key:
        where, params = "WHERE workspace_key = ?", [workspace_key]
    else:
        raise ValueError("one of transcript_id, source_ref, or workspace_key is required")
    if agent_id:
        where, params = f"{where} AND agent_id = ?", [*params, agent_id]

    conn = _archive_connect()
    try:
        row = conn.execute(
            f"SELECT body_zlib FROM session_transcripts {where} "
            "ORDER BY captured_at DESC LIMIT 1",
            params,
        ).fetchone()
        if row is None or row["body_zlib"] is None:
            return None
        payload = json.loads(zlib.decompress(row["body_zlib"]).decode("utf-8"))
        return TranscriptDocument.from_dict(payload)
    finally:
        conn.close()


def _parse_embedding(value: Any) -> Optional[list[float]]:
    if value is None:
        return None
    if isinstance(value, list):
        return [float(x) for x in value]
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        if isinstance(parsed, list):
            return [float(x) for x in parsed]
    return None


@lru_cache(maxsize=None)
def _has_legacy_embedding_column() -> bool:
    """Whether the pre-009 JSON embedding column is still present.

    Cached: the answer only changes when a migration runs, which does not happen
    inside a live process, and the alternative is an information_schema lookup
    on the read path of every search.
    """
    conn = _archive_connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM information_schema.columns "
            "WHERE table_schema = DATABASE() "
            "  AND table_name = 'session_transcript_chunks' "
            "  AND column_name = 'embedding'"
        ).fetchone()
        return bool(row and int(row["n"]))
    except Exception:
        return False
    finally:
        conn.close()


@lru_cache(maxsize=None)
def _has_cjk_column() -> bool:
    """Whether migration 021 added ``content_cjk``. Cached like the legacy probe."""
    conn = _archive_connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM information_schema.columns "
            "WHERE table_schema = DATABASE() "
            "  AND table_name = 'session_transcript_chunks' "
            "  AND column_name = 'content_cjk'"
        ).fetchone()
        return bool(row and int(row["n"]))
    except Exception:
        return False
    finally:
        conn.close()


def backfill_content_cjk(*, workspace_key: Optional[str] = None, batch_size: int = 500) -> dict[str, int]:
    """Fill ``content_cjk`` for rows written before migration 021."""
    stats = {"scanned": 0, "updated": 0}
    if not _has_cjk_column():
        return stats
    where = "content_cjk IS NULL"
    params: list[Any] = []
    if workspace_key:
        where += " AND workspace_key = ?"
        params.append(workspace_key)
    conn = _archive_connect()
    try:
        while True:
            rows = conn.execute(
                f"SELECT chunk_id, content FROM session_transcript_chunks "
                f"WHERE {where} LIMIT {int(batch_size)}",
                params,
            ).fetchall()
            if not rows:
                break
            for row in rows:
                stats["scanned"] += 1
                conn.execute(
                    "UPDATE session_transcript_chunks SET content_cjk = ? WHERE chunk_id = ?",
                    [cjk_runs(row["content"] or ""), row["chunk_id"]],
                )
                stats["updated"] += 1
            conn.commit()
    finally:
        conn.close()
    return stats


def _fill_legacy_embeddings(items: list[dict[str, Any]]) -> None:
    """Supply vectors for rows that predate the compact format.

    Dropping such rows would quietly shrink the vector half of the ranking
    while still reporting a hybrid search, so they are fetched — but only the
    rows that need it, and only while the legacy column still exists. After
    migration 009 the column is gone and this is a no-op.

    Run ``agentloom-session compact`` to make this path unnecessary.
    """
    if not _has_legacy_embedding_column():
        return
    missing = [item["id"] for item in items if not item.get("embedding")]
    if not missing:
        return

    placeholders = ",".join("?" * len(missing))
    conn = _archive_connect()
    try:
        rows = conn.execute(
            f"SELECT chunk_id, embedding FROM session_transcript_chunks "
            f"WHERE chunk_id IN ({placeholders})",
            missing,
        ).fetchall()
    finally:
        conn.close()

    legacy = {row["chunk_id"]: _parse_embedding(row["embedding"]) for row in rows}
    for item in items:
        if not item.get("embedding"):
            item["embedding"] = legacy.get(item["id"])


def _load_transcript_row(
    transcript_id: Optional[str] = None,
    source_ref: Optional[str] = None,
    workspace_key: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if transcript_id:
        where, params = "WHERE transcript_id = ?", [transcript_id]
    elif source_ref:
        where, params = "WHERE source_ref = ?", [source_ref]
    elif workspace_key:
        where, params = "WHERE workspace_key = ?", [workspace_key]
    else:
        raise ValueError("one of transcript_id, source_ref, or workspace_key is required")

    conn = _archive_connect()
    try:
        row = conn.execute(
            f"SELECT {_TRANSCRIPT_COLUMNS}, body_zlib FROM session_transcripts {where} "
            "ORDER BY captured_at DESC LIMIT 1",
            params,
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _transcript_index_version(content_sha256: str, presentation: Any) -> str:
    fingerprint = json.dumps([content_sha256, _parse_presentation(presentation)],
                             ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def _transcript_search_state(conn: Any, transcript_id: str, version: str) -> str:
    from agentloom_runtime.memory.embedding_provider import get_embedding_model

    state = index_events.get_state(conn, "transcript", transcript_id)
    if state is None:
        return "untracked"
    if state["source_version"] != version:
        return "stale"
    if state["state"] != "indexed":
        return state["state"]
    chunk = conn.execute(
        "SELECT 1 FROM session_transcript_chunks WHERE transcript_id = ? AND embedding_model = ? LIMIT 1",
        [transcript_id, get_embedding_model()],
    ).fetchone()
    return "lexical_ready" if chunk else "no_indexable_prose"


def get_transcript_search_state(transcript_id: str) -> str:
    """Read the lexical index status for an archived conversation."""
    with _archive_connect() as conn:
        if not sql.table_exists(conn, "memory_index_events"):
            return "untracked"
        row = conn.execute(
            "SELECT content_sha256, presentation_json FROM session_transcripts WHERE transcript_id = ?",
            [transcript_id],
        ).fetchone()
        if row is None:
            return "untracked"
        version = _transcript_index_version(row["content_sha256"], row["presentation_json"])
        return _transcript_search_state(conn, transcript_id, version)


def _transcript_chunks(row: dict[str, Any]) -> list[TranscriptChunk]:
    doc = TranscriptDocument.from_dict(
        json.loads(zlib.decompress(row["body_zlib"]).decode("utf-8"))
    )
    presentation = _parse_presentation(_row_value(row, "presentation_json"))
    chunks = list(chunk_document(doc, locale="original"))
    if presentation:
        titles = presentation.get("title") or {}
        descriptions = presentation.get("description") or {}
        overlays = presentation.get("turns") or {}
        for loc in ("en", "es"):
            overlay = overlays.get(loc)
            if not overlay:
                continue
            heading = " ".join(
                part for part in (titles.get(loc), descriptions.get(loc)) if part
            )
            chunks.extend(
                chunk_document(
                    apply_turn_overlay(doc, overlay),
                    heading=heading or None,
                    locale=loc,
                )
            )
    return chunks


def _index_source_for_update(conn: Any, transcript_id: str, version: str, *, nowait: bool = False) -> dict[str, Any]:
    # Uploads hold the source lock while enqueueing. A worker already holds
    # the queue row, so it must not wait on an upload holding the source row.
    lock = " FOR UPDATE NOWAIT" if nowait else " FOR UPDATE"
    row = conn.execute(
        "SELECT content_sha256, presentation_json, captured_at, workspace_key, source_host, source_ref "
        "FROM session_transcripts WHERE transcript_id = ?" + lock, [transcript_id],
    ).fetchone()
    if row is None or _transcript_index_version(row["content_sha256"], row["presentation_json"]) != version:
        raise TranscriptConflictError("The archive changed while it was being indexed.")
    return dict(row)


def index_pending_transcripts(limit: int = 20) -> list[dict[str, Any]]:
    """Consume committed transcript jobs without calling an embedding provider."""
    from agentloom_runtime.memory.embedding_provider import get_embedding_model

    model = get_embedding_model()

    def prepare(event: index_events.IndexEvent) -> index_events.IndexWrite:
        row = _load_transcript_row(transcript_id=event.source_id)
        if row is None or row["body_zlib"] is None:
            raise TranscriptConflictError("The archived conversation is unavailable.")
        version = _transcript_index_version(row["content_sha256"], row["presentation_json"])
        if version != event.source_version:
            raise TranscriptConflictError("The queued archive version no longer matches.")
        chunks = _transcript_chunks(row)

        def apply(conn):
            current = _index_source_for_update(conn, event.source_id, version, nowait=True)
            _write_transcript_chunks(conn, event.source_id, current, chunks, model=model)

        return apply

    return index_events.process({"transcript": prepare}, limit=limit, connect_fn=_archive_connect)


def index_transcript(
    transcript_id: str,
    *,
    model: str,
    embed_fn: Optional[Any] = None,
) -> dict[str, int]:
    """Index an archived conversation and its presentation overlays."""
    row = _load_transcript_row(transcript_id=transcript_id)
    if row is None or row.get("body_zlib") is None:
        return {"chunks": 0, "embedded": 0, "unchanged": 0}
    chunks = _transcript_chunks(row)
    version = _transcript_index_version(row["content_sha256"], row["presentation_json"])
    with _archive_connect() as conn:
        current = _index_source_for_update(conn, transcript_id, version)
        stats = _write_transcript_chunks(conn, transcript_id, current, chunks, model=model, embed_fn=embed_fn)
        conn.commit()
        return stats


def _write_transcript_chunks(
    conn: Any, transcript_id: str, row: dict[str, Any], chunks: list[TranscriptChunk],
    *, model: str, embed_fn: Optional[Any] = None,
) -> dict[str, int]:
    captured_at = row["captured_at"]
    workspace_key = row["workspace_key"]
    source_host = row["source_host"]
    source_ref = row["source_ref"]

    # Test for a vector's presence rather than selecting it: re-indexing
    # only needs to know whether one exists, and pulling the column here
    # would move the whole archive's embeddings for a no-op run.
    existing_rows = conn.execute(
        "SELECT chunk_id, locale, granularity, seq_start, seq_end, content_sha256, "
        "       (embedding_f32 IS NOT NULL) AS has_vector "
        "FROM session_transcript_chunks "
        "WHERE transcript_id = ? AND embedding_model = ?",
        [transcript_id, model],
    ).fetchall()
    existing = {
        (
            r.get("locale") or "original",
            r["granularity"],
            int(r["seq_start"]),
            int(r["seq_end"]),
        ): r
        for r in existing_rows
    }

    wanted_keys = {(c.locale, c.granularity, c.seq_start, c.seq_end) for c in chunks}
    stale = [r["chunk_id"] for key, r in existing.items() if key not in wanted_keys]
    if stale:
        placeholders = ",".join("?" * len(stale))
        conn.execute(
            f"DELETE FROM session_transcript_chunks WHERE chunk_id IN ({placeholders})",
            stale,
        )

    to_embed: list[tuple[str, str]] = []  # (chunk_id, content)
    unchanged = 0
    for chunk in chunks:
        key = (chunk.locale, chunk.granularity, chunk.seq_start, chunk.seq_end)
        prev = existing.get(key)
        if prev and prev["content_sha256"] == chunk.content_sha256:
            has_vec = bool(prev["has_vector"])
            if has_vec or embed_fn is None:
                unchanged += 1
                continue
            to_embed.append((prev["chunk_id"], chunk.content))
            continue

        chunk_id = prev["chunk_id"] if prev else str(uuid.uuid4())
        cjk_insert = ", content_cjk" if _has_cjk_column() else ""
        cjk_value = ", ?" if cjk_insert else ""
        cjk_update = ",\n                    content_cjk = VALUES(content_cjk)" if cjk_insert else ""
        params = [
            chunk_id,
            transcript_id,
            workspace_key,
            source_host,
            source_ref,
            chunk.granularity,
            chunk.locale,
            chunk.seq_start,
            chunk.seq_end,
            captured_at,
            chunk.content,
            chunk.content_sha256,
            model,
        ]
        if cjk_insert:
            params.append(cjk_runs(chunk.content))
        conn.execute(
            f"""
            INSERT INTO session_transcript_chunks
                (chunk_id, transcript_id, workspace_key, source_host, source_ref,
                 granularity, locale, seq_start, seq_end, captured_at, content,
                 content_sha256, embedding_f32, embedding_dim,
                 embedding_model{cjk_insert})
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?{cjk_value})
            ON DUPLICATE KEY UPDATE
                workspace_key = VALUES(workspace_key),
                source_host = VALUES(source_host),
                source_ref = VALUES(source_ref),
                captured_at = VALUES(captured_at),
                content = VALUES(content),
                content_sha256 = VALUES(content_sha256),
                embedding_f32 = NULL,
                embedding_dim = NULL{cjk_update}
            """,
            params,
        )
        to_embed.append((chunk_id, chunk.content))

    embedded = 0
    if embed_fn and to_embed:
        vectors = embed_fn([content for _, content in to_embed])
        if len(vectors) != len(to_embed):
            raise RuntimeError(
                f"embed_fn returned {len(vectors)} vectors for {len(to_embed)} chunks"
            )
        for (chunk_id, _), vector in zip(to_embed, vectors):
            conn.execute(
                "UPDATE session_transcript_chunks "
                "SET embedding_f32 = ?, embedding_dim = ? WHERE chunk_id = ?",
                [encode_vector(vector), len(vector) if vector else None, chunk_id],
            )
            embedded += 1

    return {
        "chunks": len(chunks),
        "embedded": embedded,
        "unchanged": unchanged,
        "deleted": len(stale),
    }


def compact_embeddings(
    *,
    workspace_key: Optional[str] = None,
    batch_size: int = 200,
) -> dict[str, int]:
    """Convert legacy JSON embeddings to the compact float32 column.

    A pure re-encoding: the vectors are identical, so this costs no embedding
    API calls and can run repeatedly. Rows are processed in batches because the
    JSON column is the very thing that makes a full scan expensive.

    Once migration 009 has dropped the JSON column there is nothing left to
    convert, and this reports zero rather than failing — the command stays safe
    to leave in a scheduled job.
    """
    stats = {"scanned": 0, "converted": 0, "unreadable": 0}
    if not _has_legacy_embedding_column():
        return stats

    where = "embedding IS NOT NULL AND embedding_f32 IS NULL"
    params: list[Any] = []
    if workspace_key:
        where += " AND workspace_key = ?"
        params.append(workspace_key)

    conn = _archive_connect()
    try:
        while True:
            rows = conn.execute(
                f"SELECT chunk_id, embedding FROM session_transcript_chunks "
                f"WHERE {where} LIMIT {int(batch_size)}",
                params,
            ).fetchall()
            if not rows:
                break
            for row in rows:
                stats["scanned"] += 1
                vector = _parse_embedding(row["embedding"])
                if not vector:
                    # Leave it for inspection rather than silently blanking a row.
                    stats["unreadable"] += 1
                    continue
                conn.execute(
                    "UPDATE session_transcript_chunks "
                    "SET embedding_f32 = ?, embedding_dim = ? WHERE chunk_id = ?",
                    [encode_vector(vector), len(vector), row["chunk_id"]],
                )
                stats["converted"] += 1
            conn.commit()
            if stats["unreadable"] and stats["converted"] == 0:
                break  # nothing convertible left; avoid looping on bad rows
    finally:
        conn.close()
    return stats


def index_workspace(
    workspace_key: str,
    *,
    model: str,
    embed_fn: Optional[Any] = None,
    limit: int = 0,
) -> dict[str, int]:
    """Index every archived conversation for a workspace."""
    records = list_transcripts(workspace_key=workspace_key, limit=limit or 10_000)
    totals = {"transcripts": 0, "chunks": 0, "embedded": 0, "unchanged": 0, "deleted": 0}
    for record in records:
        stats = index_transcript(record.transcript_id, model=model, embed_fn=embed_fn)
        totals["transcripts"] += 1
        for key in ("chunks", "embedded", "unchanged", "deleted"):
            totals[key] += stats.get(key, 0)
    return totals


# Rows MATCH may return before hybrid ranking. Common tokens hit about a tenth
# of the archive, so an uncapped MATCH only moves the scan. Override with
# AGENTLOOM_SEARCH_CANDIDATES when a recall gate has to be re-measured.
DEFAULT_SEARCH_CANDIDATES = 400

# MySQL: Can't find FULLTEXT index matching the column list.
_MISSING_FULLTEXT_ERRNO = 1191

# None: not yet known. True: migration 020 is present. False: this process
# already saw errno 1191, so later queries skip MATCH instead of failing and
# falling back on every call.
_fulltext_index_present: Optional[bool] = None
_search_fallback_warned = False


def _search_candidate_cap() -> int:
    import os

    raw = os.environ.get("AGENTLOOM_SEARCH_CANDIDATES")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_SEARCH_CANDIDATES


def _missing_fulltext(exc: BaseException) -> bool:
    args = getattr(exc, "args", ())
    return bool(args) and args[0] == _MISSING_FULLTEXT_ERRNO


def _note_search_fallback(reason: str) -> None:
    """One line per process. A fallback on every query would bury the cause."""
    global _search_fallback_warned
    if _search_fallback_warned:
        return
    _search_fallback_warned = True
    print(f"[search] {reason}; scanning the workspace", file=sys.stderr)


def _chunk_select(vector_columns: str, where: str, match: bool) -> str:
    """One SELECT for archive chunks.

    ``match`` adds the full-text predicate and the candidate cap. The SELECT
    list and the WHERE clause each carry one ``AGAINST`` placeholder, in that
    order, then ``LIMIT``. Callers pass the query string twice.
    """
    score = ""
    tail = ""
    if match:
        score = ", MATCH (content) AGAINST (? IN NATURAL LANGUAGE MODE) AS ft_score"
        where = f"{where} AND MATCH (content) AGAINST (? IN NATURAL LANGUAGE MODE)"
        tail = " ORDER BY ft_score DESC LIMIT ?"
    where_sql = f"WHERE {where}" if where else ""
    return f"""
        SELECT chunk_id, transcript_id, workspace_key, source_host, source_ref,
               granularity, locale, seq_start, seq_end, captured_at, content{vector_columns}{score}
        FROM session_transcript_chunks
        {where_sql}{tail}
    """


def _scan_chunks(
    conn: Any, vector_columns: str, where: str, params: list[Any]
) -> list[Any]:
    return conn.execute(
        _chunk_select(vector_columns, where, match=False),
        params,
    ).fetchall()


def _fulltext_requested() -> bool:
    """The candidate path is opt-in until the recall gate passes.

    Latency at cap 400 and cap 800 beat the gates (lexical ~80 ms, hybrid
    ~150 ms). Recall did not: fewer than 3 of each probe's previous top-5
    chunk ids survived in the new top 20. Shipping that as the default would
    make search faster by answering a different question.
    """
    import os

    return os.environ.get("AGENTLOOM_SEARCH_FULLTEXT", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _load_search_rows(
    clauses: list[str],
    params: list[Any],
    vector_columns: str,
    *,
    query: str,
    workspace_key: Optional[str],
) -> list[Any]:
    """Candidate rows for one search.

    With a workspace key, try the full-text index first and keep at most the
    candidate cap. An empty MATCH, or errno 1191 because migration 020 is not
    applied yet, falls back to the unfiltered scan. Once 1191 has been seen,
    later queries in this process skip MATCH.
    """
    global _fulltext_index_present

    where = " AND ".join(clauses)
    conn = _archive_connect()
    try:
        if (
            workspace_key
            and _fulltext_requested()
            and _fulltext_index_present is not False
        ):
            match_params = [query, *params, query, _search_candidate_cap()]
            try:
                rows = conn.execute(
                    _chunk_select(vector_columns, where, match=True),
                    match_params,
                ).fetchall()
            except Exception as exc:
                if not _missing_fulltext(exc):
                    raise
                _fulltext_index_present = False
                _note_search_fallback("full-text index is not available")
            else:
                _fulltext_index_present = True
                if rows:
                    return rows
                _note_search_fallback("full-text match returned nothing")
        return _scan_chunks(conn, vector_columns, where, params)
    finally:
        conn.close()


CHANNEL_DEPTH = 100
_CHANNEL_COLUMNS = (
    "chunk_id, transcript_id, workspace_key, source_host, source_ref, "
    "granularity, locale, seq_start, seq_end, captured_at, content"
)


def _search_mode() -> str:
    """``channels`` runs lexical and dense independently. Default is the scan.

    The channel path is measured against labeled relevance before it becomes
    the default (unified memory retrieval plan, G-quality).
    """
    import os

    raw = os.environ.get("AGENTLOOM_SEARCH_MODE", "").strip().lower()
    return "channels" if raw == "channels" else "scan"


def _lexical_channel(
    conn: Any,
    column: str,
    text: str,
    clauses: list[str],
    params: list[Any],
) -> list[str]:
    where = " AND ".join([*clauses, f"MATCH ({column}) AGAINST (? IN NATURAL LANGUAGE MODE)"])
    rows = conn.execute(
        f"SELECT chunk_id, MATCH ({column}) AGAINST (? IN NATURAL LANGUAGE MODE) AS ft_score "
        f"FROM session_transcript_chunks WHERE {where} "
        "ORDER BY ft_score DESC LIMIT ?",
        [text, *params, text, CHANNEL_DEPTH],
    ).fetchall()
    return [row["chunk_id"] for row in rows]


def _search_channels(
    query: str,
    *,
    workspace_key: str,
    since: Optional[str],
    limit: int,
    query_vec: Optional[list[float]],
    model: Optional[str],
) -> Optional[list[ArchiveHit]]:
    """Lexical and dense candidates, each at depth 100, fused per transcript.

    Returns ``None`` when the full-text index is missing so the caller scans.
    """
    from agentloom_runtime.session.sidecar import VectorSidecar

    clauses = ["workspace_key = ?"]
    params: list[Any] = [workspace_key]
    if since:
        clauses.append("captured_at >= ?")
        params.append(since)
    if model:
        clauses.append("embedding_model = ?")
        params.append(model)

    conn = _archive_connect()
    try:
        try:
            lexical_ids = _lexical_channel(conn, "content", query, clauses, params)
        except Exception as exc:
            if _missing_fulltext(exc):
                _note_search_fallback("full-text index is not available")
                return None
            raise
        cjk_ids: list[str] = []
        cjk_query = cjk_runs(query)
        if cjk_query and _has_cjk_column():
            try:
                cjk_ids = _lexical_channel(conn, "content_cjk", cjk_query, clauses, params)
            except Exception as exc:
                if not _missing_fulltext(exc):
                    raise
    finally:
        conn.close()

    dense_ids: list[str] = []
    if query_vec and not model:
        from agentloom_runtime.memory.embedding_provider import get_embedding_model

        model = get_embedding_model()
    if query_vec and model:
        sidecar = VectorSidecar(workspace_key, model, connect=connect)
        sidecar.ensure_synced()
        dense_ids = [cid for cid, _ in sidecar.search(query_vec, limit=CHANNEL_DEPTH, since=since)]

    lexical_merged = list(lexical_ids)
    for cid in cjk_ids:
        if cid not in lexical_merged:
            lexical_merged.append(cid)
    wanted = list(dict.fromkeys([*lexical_merged, *dense_ids]))
    if not wanted:
        return []

    conn = _archive_connect()
    try:
        rows: list[Any] = []
        for start in range(0, len(wanted), 500):
            batch = wanted[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            rows.extend(
                conn.execute(
                    f"SELECT {_CHANNEL_COLUMNS} FROM session_transcript_chunks "
                    f"WHERE chunk_id IN ({placeholders})",
                    batch,
                ).fetchall()
            )
    finally:
        conn.close()

    items = [
        {
            "id": row["chunk_id"],
            "transcript_id": row["transcript_id"],
            "workspace_key": row["workspace_key"],
            "source_host": row["source_host"],
            "source_ref": row["source_ref"],
            "granularity": row["granularity"],
            "locale": row.get("locale") or "original",
            "seq_start": int(row["seq_start"]),
            "seq_end": int(row["seq_end"]),
            "captured_at": _iso(row["captured_at"]),
            "content": row["content"] or "",
        }
        for row in rows
    ]
    ranked = fuse_channels(items, lexical_merged, dense_ids, limit=limit)
    return [_archive_hit(item, query) for item in ranked]


def _archive_hit(item: dict[str, Any], query: str) -> ArchiveHit:
    return ArchiveHit(
        chunk_id=item["id"],
        transcript_id=item["transcript_id"],
        source_host=item["source_host"],
        source_ref=item["source_ref"],
        workspace_key=item["workspace_key"],
        granularity=item["granularity"],
        locale=item.get("locale") or "original",
        seq_start=item["seq_start"],
        seq_end=item["seq_end"],
        captured_at=item.get("captured_at"),
        score=float(item["score"]),
        snippet=make_snippet(item.get("content") or "", query),
        search_mode=item.get("search_mode", "hybrid"),
        content=item.get("content") or "",
    )


def search_archive(
    query: str,
    *,
    workspace_key: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = 8,
    query_vec: Optional[list[float]] = None,
    model: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> list[ArchiveHit]:
    """Locate conversations. Returns pointers; does not load transcript bodies.

    ``agent_id`` restricts hits to that agent's transcripts. The channel search
    does not take extra predicates, so a scoped search always uses the scan.
    """
    query = (query or "").strip()
    if not query:
        return []

    if workspace_key and not agent_id and _search_mode() == "channels":
        hits = _search_channels(
            query,
            workspace_key=workspace_key,
            since=since,
            limit=limit,
            query_vec=query_vec,
            model=model,
        )
        if hits is not None:
            return hits

    clauses: list[str] = []
    params: list[Any] = []
    if workspace_key:
        clauses.append("workspace_key = ?")
        params.append(workspace_key)
    if since:
        clauses.append("captured_at >= ?")
        params.append(since)
    if model:
        clauses.append("embedding_model = ?")
        params.append(model)
    if agent_id:
        # Chunks carry no agent column; scope through their transcript.
        clauses.append(
            "transcript_id IN (SELECT transcript_id FROM session_transcripts WHERE agent_id = ?)"
        )
        params.append(agent_id)

    vector_columns = ", embedding_f32, embedding_dim" if query_vec else ""
    rows = _load_search_rows(
        clauses, params, vector_columns, query=query, workspace_key=workspace_key
    )

    items: list[dict[str, Any]] = []
    for row in rows:
        item = {
            "id": row["chunk_id"],
            "transcript_id": row["transcript_id"],
            "workspace_key": row["workspace_key"],
            "source_host": row["source_host"],
            "source_ref": row["source_ref"],
            "granularity": row["granularity"],
            "locale": row.get("locale") or "original",
            "seq_start": int(row["seq_start"]),
            "seq_end": int(row["seq_end"]),
            "captured_at": _iso(row["captured_at"]),
            "content": row["content"] or "",
        }
        if query_vec:
            item["embedding"] = decode_vector(
                row["embedding_f32"],
                int(row["embedding_dim"]) if row["embedding_dim"] else None,
            )
        items.append(item)

    if query_vec:
        _fill_legacy_embeddings(items)

    ranked = hybrid_rank(query, items, query_vec=query_vec, limit=limit)
    hits: list[ArchiveHit] = []
    for item in ranked:
        hits.append(
            ArchiveHit(
                chunk_id=item["id"],
                transcript_id=item["transcript_id"],
                source_host=item["source_host"],
                source_ref=item["source_ref"],
                workspace_key=item["workspace_key"],
                granularity=item["granularity"],
                locale=item.get("locale") or "original",
                seq_start=item["seq_start"],
                seq_end=item["seq_end"],
                captured_at=item.get("captured_at"),
                score=float(item["score"]),
                snippet=make_snippet(item.get("content") or "", query),
                search_mode=item.get("search_mode", "hybrid"),
                content=item.get("content") or "",
            )
        )
    return hits


def detect_host_switch(
    pack: Optional[ResumePack], current_host: Optional[str]
) -> Optional[dict[str, Any]]:
    """Report that this machine is not the only one that has been in here.

    Comparing machine names alone conflates two situations that call for
    opposite actions:

    ``handoff``
        The last checkpoint came from another machine and nothing has been
        active since. One machine stopped, this one picks the thread up. This
        is what the fork machinery was built for, and forking is right.

    ``contention``
        Another machine has been active inside the liveness window. Forking
        here parks a session somebody is still using; the way forward is a
        separate lane.

    Reading machine names here does not break the write-only-provenance
    invariant: session lookup is unchanged and none of this reaches a lookup
    predicate. It only ever advises.
    """
    if pack is None or not current_host:
        return None

    others = [h for h in (pack.live_hosts or []) if h.get("host") != current_host]
    cp = pack.checkpoint or {}
    recorded = cp.get("host_hint")

    if others:
        kind = "contention"
    elif recorded and recorded != current_host:
        kind = "handoff"
    else:
        return None

    return {
        "kind": kind,
        "session_id": pack.session.session_id,
        "lane": pack.session.lane,
        "checkpoint_id": cp.get("checkpoint_id"),
        "checkpoint_host": recorded,
        "checkpoint_ide": cp.get("ide_hint"),
        "current_host": current_host,
        "live_hosts": others,
    }


def _fork_command(switch: dict[str, Any]) -> str:
    fork = f"agentloom-session open --fork-from {switch['session_id']}"
    if switch.get("checkpoint_id"):
        fork += f" --checkpoint {switch['checkpoint_id']}"
    return fork + " --reason host_switch"


def _render_handoff_banner(switch: dict[str, Any]) -> list[str]:
    origin = " / ".join(
        x for x in (switch.get("checkpoint_host"), switch.get("checkpoint_ide")) if x
    )
    return [
        "!!! HOST SWITCH — ask the operator before continuing !!!",
        f"  last checkpoint recorded on: {origin}",
        f"  this machine:                {switch['current_host']}",
        "",
        "  Ask which they want, then do exactly one:",
        f"    continue the same thread -> nothing to run; keep session {switch['session_id'][:8]}..",
        f"    branch for this machine  -> {_fork_command(switch)}",
        "",
        "  Do not choose for them.",
        "",
    ]


def _render_contention_banner(switch: dict[str, Any]) -> list[str]:
    lines = [
        "!!! ANOTHER MACHINE IS WORKING HERE — ask the operator before continuing !!!",
        f"  lane:         {switch.get('lane') or DEFAULT_LANE}",
    ]
    for host in switch.get("live_hosts") or []:
        where = " / ".join(x for x in (host.get("host"), host.get("ide")) if x)
        lines.append(f"  also active:  {where} (last seen {host.get('last_seen_at')})")
    lines += [
        f"  this machine: {switch['current_host']}",
        "",
        "  Forking would park their session out from under them. Do not do it.",
        "",
        "  Ask which they want, then do exactly one:",
        "    different work -> agentloom-session open --lane <name> --title \"...\"",
        "                      then pass --lane <name> to every later command here",
        f"    take over      -> {_fork_command(switch)} --force",
        "",
        "  Do not choose for them.",
        "",
    ]
    return lines


def render_host_switch_banner(switch: Optional[dict[str, Any]]) -> list[str]:
    """Render the stop-and-ask block for whichever situation was detected."""
    if not switch:
        return []
    if switch.get("kind") == "contention":
        return _render_contention_banner(switch)
    return _render_handoff_banner(switch)


def is_auto_checkpoint(checkpoint: Optional[dict[str, Any]]) -> bool:
    """Was this checkpoint written by automation rather than by a person?"""
    payload = (checkpoint or {}).get("payload") or {}
    return payload.get("checkpoint_kind") == "auto"


def _format_idle(hours: int) -> str:
    """Idle time at the coarsest unit that still distinguishes the cases."""
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def newer_computer(lane: str, updated_at: Any, lanes: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The computer's lane used last, when this lane is another computer's and is older.

    Only between lanes named after a computer (``dev/...``): those belong to one line of work, and a person who
    changes desks expects to find it. Lanes with a name of their own are separate on purpose.
    """
    others = [x for x in lanes if str(x["lane"]).startswith("dev/")] if lane.startswith("dev/") else []
    last = max(others, key=lambda x: str(x["last_active_at"]), default=None)
    return last if last and str(last["last_active_at"])[:19] > str(_iso(updated_at))[:19] else None


def render_other_lanes(lanes: list[dict[str, Any]]) -> list[str]:
    """Report this identity's other open lanes, stale ones named as such.

    Deliberately at the end of the resume output: it is housekeeping, and it
    must never come between the reader and the next action.
    """
    if not lanes:
        return []
    lines = ["", "--- your other open lanes ---"]
    for item in lanes:
        title = item.get("title") or "(untitled)"
        flag = "  <- idle; park it if that work is done" if item.get("stale") else ""
        lines.append(
            f"  {item['lane']}  idle {_format_idle(item.get('idle_hours') or 0)}  "
            f"{str(item['session_id'])[:8]}..  {title}{flag}"
        )
    lines.append("  park a finished lane: agentloom-session park --lane <name>")
    return lines


def _provenance_device(provenance: Any) -> Optional[str]:
    """The device a checkpoint's provenance names, as shown to a person: ``laptop-a``, or
    ``laptop-a (token revoked)``; ``None`` when the origin is unknown."""
    if not isinstance(provenance, dict):
        return None
    source = str(provenance.get("source") or "").strip()
    if not source or source == "unknown":
        return None
    if source.lower().startswith("device:"):
        source = source[len("device:"):].strip() or source
    return f"{source} (token revoked)" if provenance.get("revoked") else source


def render_resume_pack(
    pack: Optional[ResumePack], current_host: Optional[str] = None
) -> str:
    """Render a resume pack as plain text.

    Output is deliberately format-neutral so any agent, in any host, can read it
    straight out of a terminal without parsing a proprietary structure.

    ``current_host`` enables the host-switch notice. It is omitted by callers
    that only want the raw pack.
    """
    if pack is None:
        return "No previous session found for this identity. Starting fresh."

    session = pack.session
    lines = [
        *render_host_switch_banner(detect_host_switch(pack, current_host)),
        "=== AgentLoom session resume ===",
        f"agent:     {session.agent_id}",
        f"operator:  {session.operator_id}",
        f"workspace: {session.workspace_key}",
        f"lane:      {session.lane}",
        f"session:   {session.session_id} ({session.status})",
    ]
    if session.title:
        lines.append(f"title:     {session.title}")
    lines.append(f"updated:   {session.updated_at}")
    newer = newer_computer(session.lane, session.updated_at, pack.other_lanes)
    if newer:
        lines.append(f"newer:     you worked on another computer after this, {_format_idle(newer.get('idle_hours') or 0)} ago. To "
                     f"continue that: agentloom-session resume --lane {newer['lane']}")
    for host in pack.live_hosts:
        where = " / ".join(x for x in (host.get("host"), host.get("ide")) if x)
        lines.append(f"also here: {where} (last seen {host.get('last_seen_at')})")

    cp = pack.checkpoint
    if not cp:
        lines += ["", "No checkpoint recorded yet."]
    else:
        lines += ["", f"--- last checkpoint ({cp['created_at']}) ---"]
        origin = " / ".join(x for x in (cp.get("host_hint"), cp.get("ide_hint")) if x)
        device = _provenance_device(cp.get("provenance"))
        if device:
            # The device named by the writing token is reliable; the host and IDE hints are
            # whatever the client reported and drift between networks.
            lines.append(f"recorded on: {device}" + (f"  (reported as {origin})" if origin else ""))
        elif origin:
            lines.append(f"recorded on: {origin}")
        if is_auto_checkpoint(cp):
            lines.append("written by:  automation (working tree and citation only)")
        if cp.get("vcs_branch") or cp.get("vcs_head"):
            head = (cp.get("vcs_head") or "")[:12]
            lines.append(f"vcs:         {cp.get('vcs_branch') or '?'} @ {head or '?'}")
            handoff = (cp.get("payload") or {}).get("file_handoff") or {}
            state = handoff.get("state", "unknown")
            lines.append(f"file handoff: {state}" + (f" (reported {handoff['reported_at']})"
                                                       if handoff.get("reported_at") else ""))
            if current_host and cp.get("host_hint") and cp["host_hint"] != current_host and state != "published":
                lines.append("Check the other device for work that has not been pushed.")
        if cp.get("open_plan_path"):
            lines.append(f"open plan:   {cp['open_plan_path']}")
        if cp.get("next_action"):
            # An automatic checkpoint inherits this field rather than authoring
            # it. Saying so is the whole safety property: a reader must never
            # mistake a carried-forward instruction for one a person left them
            # after the work that followed it.
            carried = " (carried forward, not re-authored)" if is_auto_checkpoint(cp) else ""
            lines += ["", f"NEXT ACTION:{carried}", f"  {cp['next_action']}"]
        decisions = cp.get("decisions") or []
        if decisions:
            lines += ["", "decisions:"]
            lines += [f"  - {item}" for item in decisions]
        if cp.get("vcs_status_summary"):
            lines += ["", "working tree at checkpoint:", *(
                f"  {line}" for line in str(cp["vcs_status_summary"]).splitlines()
            )]
        citations = cp.get("transcript_citations") or []
        if citations:
            lines += ["", "transcript citations:"]
            lines += [f"  - {item}" for item in citations]

    lines += render_other_lanes(pack.other_lanes)

    return "\n".join(lines)

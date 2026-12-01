"""Copy working-session memory from one store to another (e.g. the local SQLite file to MySQL).

The local SQLite store is where a single user starts. Moving to a shared MySQL
database (directly, or behind a session service run by someone else) must not
cost the history, so this copies sessions, checkpoints, host activity and
workspace aliases with their ids and timestamps intact: after the move,
``resume`` on the new store continues where the old one left off.

Rules
-----
* **Additive and re-runnable.** Rows whose key already exists in the target are
  left alone; running it twice copies nothing the second time.
* **Never displaces live work.** If the target already has an open session for
  the same identity and lane, the incoming one is imported as ``parked`` and
  reported, because only one session per identity and lane may be open.
* **Links are restored last.** Sessions reference checkpoints (the fork point)
  and other sessions (the parent), and checkpoints reference sessions, so
  sessions go in unlinked, then checkpoints, then the links. ``updated_at`` is
  pinned while linking so MySQL's ON UPDATE does not date the rows to today.

A session service has no endpoint for importing history; whoever runs the
service points this command at the service's MySQL database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from agentloom_runtime.db import connect, get_database_settings, migrate
from agentloom_runtime.db.adapter import DatabaseSettings, settings_from_url

SESSION_COLUMNS = (
    "session_id", "agent_id", "operator_id", "workspace_key", "lane", "parent_session_id",
    "fork_checkpoint_id", "fork_reason", "status", "title", "workspace_path_hint",
    "host_hint", "ide_hint", "created_at", "updated_at", "last_checkpoint_at",
)
CHECKPOINT_COLUMNS = (
    "checkpoint_id", "session_id", "schema_version", "created_at", "host_hint", "ide_hint",
    "vcs_head", "vcs_branch", "vcs_status_summary", "open_plan_path", "next_action",
    "decisions_json", "transcript_citations_json", "payload_json",
)
HOST_COLUMNS = ("session_id", "host", "ide", "first_seen_at", "last_seen_at")
ALIAS_COLUMNS = ("alias_key", "canonical_key", "note", "created_at")


@dataclass
class MigrationReport:
    source: str
    target: str
    dry_run: bool
    sessions: int = 0
    checkpoints: int = 0
    hosts: int = 0
    aliases: int = 0
    skipped_existing: int = 0
    imported_as_parked: list[str] = field(default_factory=list)
    schema: list[tuple[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def describe(settings: DatabaseSettings) -> str:
    if settings.driver == "sqlite":
        return f"sqlite:///{settings.path}"
    return f"mysql://{settings.host}:{settings.port}/{settings.database}"


def _same_store(a: DatabaseSettings, b: DatabaseSettings) -> bool:
    if a.driver != b.driver:
        return False
    if a.driver == "sqlite":
        from pathlib import Path

        return Path(a.path or "").resolve() == Path(b.path or "").resolve()
    return (a.host, a.port, a.database) == (b.host, b.port, b.database)


def _rows(conn: Any, table: str, columns: tuple[str, ...], order: str) -> list[dict[str, Any]]:
    cols = ", ".join(columns)
    return [dict(zip(columns, tuple(r))) for r in conn.execute(f"SELECT {cols} FROM {table} ORDER BY {order}").fetchall()]


def _keys(conn: Any, table: str, columns: tuple[str, ...]) -> set[tuple]:
    from agentloom_runtime.db import dialect

    if not dialect.table_exists(conn, table):
        return set()  # a dry run against a target that has no schema yet
    cols = ", ".join(columns)
    return {tuple(r) for r in conn.execute(f"SELECT {cols} FROM {table}").fetchall()}


def _insert(conn: Any, table: str, row: dict[str, Any]) -> None:
    cols = list(row)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        [row[c] for c in cols],
    )


def migrate_store(
    target_url: str,
    *,
    dry_run: bool = False,
    apply_schema: bool = True,
    source: Optional[DatabaseSettings] = None,
) -> MigrationReport:
    """Copy working-session memory from the configured store (or ``source``) to ``target_url``."""
    src_settings = source or get_database_settings()
    dst_settings = settings_from_url(target_url)
    if _same_store(src_settings, dst_settings):
        raise ValueError("the target is the store this instance already uses")
    report = MigrationReport(describe(src_settings), describe(dst_settings), dry_run)

    src = connect(settings=src_settings)
    dst = connect(settings=dst_settings)
    try:
        if apply_schema and not dry_run:
            report.schema = migrate.apply_migrations(group="session", conn=dst)

        sessions = _rows(src, "agent_sessions", SESSION_COLUMNS, "created_at, session_id")
        checkpoints = _rows(src, "session_checkpoints", CHECKPOINT_COLUMNS, "created_at, checkpoint_id")
        hosts = _rows(src, "session_hosts", HOST_COLUMNS, "session_id, host")
        aliases = _rows(src, "workspace_aliases", ALIAS_COLUMNS, "created_at, alias_key")

        have_sessions = {k[0] for k in _keys(dst, "agent_sessions", ("session_id",))}
        have_checkpoints = {k[0] for k in _keys(dst, "session_checkpoints", ("checkpoint_id",))}
        have_hosts = _keys(dst, "session_hosts", ("session_id", "host"))
        have_aliases = {k[0] for k in _keys(dst, "workspace_aliases", ("alias_key",))}

        new_sessions = [s for s in sessions if s["session_id"] not in have_sessions]
        new_checkpoints = [c for c in checkpoints if c["checkpoint_id"] not in have_checkpoints]
        new_hosts = [h for h in hosts if (h["session_id"], h["host"]) not in have_hosts]
        new_aliases = [a for a in aliases if a["alias_key"] not in have_aliases]
        report.skipped_existing = (
            len(sessions) - len(new_sessions) + len(checkpoints) - len(new_checkpoints)
            + len(hosts) - len(new_hosts) + len(aliases) - len(new_aliases)
        )

        from agentloom_runtime.db import dialect

        target_has_sessions = dialect.table_exists(dst, "agent_sessions")
        links: list[tuple[str, Optional[str], Optional[str]]] = []
        for s in new_sessions:
            row = dict(s, parent_session_id=None, fork_checkpoint_id=None)
            if s["status"] == "open" and target_has_sessions:
                taken = dst.execute(
                    "SELECT session_id FROM agent_sessions WHERE agent_id = ? AND operator_id = ? "
                    "AND workspace_key = ? AND lane = ? AND status = 'open' LIMIT 1",
                    [s["agent_id"], s["operator_id"], s["workspace_key"], s["lane"]],
                ).fetchone()
                if taken:
                    row["status"] = "parked"
                    report.imported_as_parked.append(s["session_id"])
            if not dry_run:
                _insert(dst, "agent_sessions", row)
            if s["parent_session_id"] or s["fork_checkpoint_id"]:
                links.append((s["session_id"], s["parent_session_id"], s["fork_checkpoint_id"]))
        report.sessions = len(new_sessions)

        if not dry_run:
            for c in new_checkpoints:
                _insert(dst, "session_checkpoints", c)
            # Restore the links now that every referenced row exists; keep
            # updated_at as it was (MySQL would otherwise stamp it with today).
            for session_id, parent, fork in links:
                dst.execute(
                    "UPDATE agent_sessions SET parent_session_id = ?, fork_checkpoint_id = ?, "
                    "updated_at = updated_at WHERE session_id = ?",
                    [parent, fork, session_id],
                )
            for h in new_hosts:
                _insert(dst, "session_hosts", h)
            for a in new_aliases:
                _insert(dst, "workspace_aliases", a)
            dst.commit()
        report.checkpoints = len(new_checkpoints)
        report.hosts = len(new_hosts)
        report.aliases = len(new_aliases)
        return report
    except Exception:
        dst.rollback()
        raise
    finally:
        src.close()
        dst.close()


def render(report: MigrationReport) -> str:
    verb = "would copy" if report.dry_run else "copied"
    lines = [
        f"from: {report.source}",
        f"to:   {report.target}",
        f"{verb}: {report.sessions} session(s), {report.checkpoints} checkpoint(s), "
        f"{report.hosts} host record(s), {report.aliases} alias(es); "
        f"{report.skipped_existing} already present",
    ]
    for session_id in report.imported_as_parked:
        lines.append(
            f"note: {session_id} was open here, but its lane is already open in the target; "
            "imported as parked"
        )
    if not report.dry_run:
        lines.append(
            "next: point this instance at the target (DATABASE_URL or AGENTLOOM_DB_*, and remove "
            "AGENTLOOM_DB_DRIVER=sqlite), then run `agentloom-session doctor` and `resume`."
        )
    return "\n".join(lines)

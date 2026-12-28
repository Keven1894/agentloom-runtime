"""What to say when a lane is empty but the same agent already worked in this repository.

With one lane per computer a new computer starts empty, and "no previous session" would hide the work it
was set up to continue. The same happens when nobody set the operator and it falls back to the computer's
login name, which differs between computers. And whoever worked alone before joining a session service has
that work in a file on this computer, which the service does not know. Nothing is written: the newest lane
is read with ``peek``, the file read-only.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

from agentloom_runtime.db import get_database_settings
from agentloom_runtime.session.identity import folder_workspace_key

SHOWN = 5


def render_empty_lane(store: Any, agent_id: str, operator_id: str, workspace_key: str, *, guessed: bool = False,
                      named: bool = False, folder: Optional[Path] = None) -> str:
    """Where else the work may be, or ``""``. ``named``: somebody asked for this very lane by name, so what this
    computer did before it had a service is not meant. ``folder``: where the workspace was detected, if it was."""
    parts = [render_elsewhere(store, agent_id, operator_id, workspace_key, guessed=guessed),
             render_misread(store, agent_id, workspace_key, folder) if folder else ""]
    if store.mode == "remote" and not named:
        parts.append(render_before(agent_id, workspace_key, folder))
    return "\n\n".join(filter(None, parts))


def render_before(agent_id: str, workspace_key: str, folder: Optional[Path] = None) -> str:
    """The last checkpoint in this computer's own file, from before its sessions went to a service, or ``""``.
    ``folder`` may have worked under its own name before it had a Git remote."""
    keys = (workspace_key, folder_workspace_key(folder) if folder else workspace_key)
    try:
        settings = get_database_settings()
        file = Path(settings.path or "")
        if settings.driver != "sqlite" or not file.is_file():
            return ""
        with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT c.created_at, c.next_action, c.open_plan_path, c.decisions_json FROM session_checkpoints c "
                "JOIN agent_sessions s ON s.session_id = c.session_id WHERE s.agent_id = ? AND s.workspace_key IN (?, ?) "
                "AND s.status IN ('open', 'parked') ORDER BY c.created_at DESC LIMIT 1",
                [agent_id, *keys]).fetchone()
        decisions = json.loads(row[3]) if row and row[3] else []
    except (RuntimeError, ValueError, OSError, sqlite3.Error):
        return ""  # an older file, or none: there is nothing this could add
    if row is None:
        return ""
    lines = ["Before this computer was registered with the service, work stopped here (only this computer knows it):",
             f"  saved:   {str(row[0])[:16].replace(' ', 'T')}",
             f"  next:    {row[1] or '(no next action was written)'}"]
    lines += [f"  plan:    {row[2]}"] if row[2] else []
    lines += [f"  decided: {item}" for item in decisions or ()]
    return "\n".join(lines + ["What still holds goes into the first checkpoint:  agentloom-session checkpoint --next \"...\""])


def render_misread(store: Any, agent_id: str, workspace_key: str, folder: Path) -> str:
    """Work that 0.12 saved under a misread name of this folder, with the command that brings it here, or ``""``."""
    if workspace_key.isascii() or workspace_key != folder_workspace_key(folder):
        return ""
    old = folder_workspace_key(folder, misread=True)
    if old == workspace_key or not store.search_sessions(agent_id=agent_id, workspace_key=old, limit=1):
        return ""
    return ("Earlier work in this folder was saved under a misread name. To bring it here:\n"
            f"  agentloom-session alias --add \"{old}\" --to \"{workspace_key}\" --migrate")


def render_elsewhere(store: Any, agent_id: str, operator_id: str, workspace_key: str, *, guessed: bool = False) -> str:
    """The operator's other lanes in this repository, newest first, or ``""`` when there are none.

    ``guessed``: ``operator_id`` is only the login name of this computer. Then, and only then, lanes saved
    under another operator are looked for too; an operator somebody chose may be another person.
    """
    for operator in (operator_id, None) if guessed else (operator_id,):
        found: dict[tuple[str, str], Any] = {}
        for s in store.search_sessions(agent_id=agent_id, operator_id=operator, workspace_key=workspace_key, limit=50):
            if s.status in ("open", "parked"):
                found.setdefault((s.operator_id, s.lane), s)
        if found:
            break
    else:
        return ""
    (owner, lane), newest = next(iter(found.items()))
    pack = store.resume(agent_id, owner, workspace_key, lane=lane, peek=True)
    checkpoint = (pack.checkpoint if pack else None) or {}
    if owner == operator_id:
        lines, flags = ["Nothing in this lane yet, but you have worked in this repository before. Most recent:"], f"--lane {lane}"
    else:
        lines = [f"Nothing in this lane yet. {agent_id} has worked in this repository for operator {owner!r}; here the operator is "
                 f"the\ncomputer's login name, {operator_id!r}. Most recent:"]
        flags = f"--lane {lane} --operator {owner}"
    lines += [f"  lane:    {lane}  (updated {str(newest.updated_at)[:16]})",
              f"  next:    {checkpoint.get('next_action') or '(no next action was written)'}"]
    others = [name for who, name in found if who == owner and name != lane]
    if others:
        more = len(others) - SHOWN
        lines.append("  others:  " + ", ".join(others[:SHOWN]) + (f" and {more} more" if more > 0 else ""))
    if owner != operator_id:
        lines.append(f"Is that you? Set AGENTLOOM_OPERATOR_ID={owner} in .env, on every computer, and it is one name.")
    lines += [f"To continue it here:  agentloom-session resume {flags}",
              f"                      and pass {flags} to the later commands too",
              "To start fresh:       work as usual; the next checkpoint opens this lane"]
    return "\n".join(lines)

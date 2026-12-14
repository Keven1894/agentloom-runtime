"""Session modes and the pinned workspace: what a session may do, and which workspace it is.

``AGENTLOOM_SESSION_MODE`` decides what the session surfaces (CLI and MCP) may do:

* ``active`` (default): read and write session memory as usual.
* ``incognito``: read only. Nothing is recorded: no checkpoint, archive, index, activity
  (``resume`` is forced to ``peek``), local spool head, or external query embedding
  (search is lexical). Infrastructure request logs are outside this promise.
* ``dormant``: the session layer is off. Commands and tools return without loading the
  store or sending a request.

An unknown value fails closed to ``dormant``.

``AGENTLOOM_WORKSPACE`` pins the workspace key. Without it the key is derived from the
current directory's git remote, so a session started inside a project repository would key
itself to that project instead of the instance. A router that binds an instance to project
directories sets it to the instance repository's key.
"""

from __future__ import annotations

import os
from typing import Optional

MODE_ENV = "AGENTLOOM_SESSION_MODE"
WORKSPACE_ENV = "AGENTLOOM_WORKSPACE"
MODES = ("active", "incognito", "dormant")


def session_mode() -> str:
    raw = (os.environ.get(MODE_ENV) or "active").strip().lower()
    return raw if raw in MODES else "dormant"


def mode_problem() -> Optional[str]:
    """A note when the configured mode is not one we know (and was treated as dormant)."""
    raw = os.environ.get(MODE_ENV)
    if raw and raw.strip().lower() not in MODES:
        return f"{MODE_ENV}={raw!r} is not one of {', '.join(MODES)}; treated as dormant"
    return None


def can_read() -> bool:
    return session_mode() in ("active", "incognito")


def can_write() -> bool:
    return session_mode() == "active"


def pinned_workspace() -> Optional[str]:
    value = (os.environ.get(WORKSPACE_ENV) or "").strip()
    return value or None


def refusal(action: str) -> str:
    mode = session_mode()
    why = mode_problem() or f"{MODE_ENV}={mode}"
    if mode == "dormant":
        return f"session memory is dormant ({why}): {action} skipped, no request sent"
    return f"session memory is {mode} ({why}): {action} would record something, so it was not run"

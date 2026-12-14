"""Session participation modes (active / incognito / dormant) and pinned workspace.

Modes govern what a running CLI command or MCP session server may read or record:

- ``active`` (default): normal reading and writing.
- ``incognito``: read-only without recording assistant memory. Resume peeks without
  updating machine activity or local spool heads; search stays lexical-only so query
  text is never sent to an external embedding provider; write commands are refused.
- ``dormant``: no session memory requests at all. The MCP server stays up so the host
  IDE does not report an error, advertises an empty tool list, and refuses calls.

Two independent controls compose monotonically (only ever making the mode stricter):

1. ``AGENTLOOM_SESSION_MODE`` in the process environment (``active`` | ``incognito`` |
   ``dormant``). An unknown value fails closed to ``dormant``.
2. A machine-wide JSON switch file at ``~/.agentloom/session-switch.json`` (overridable
   via ``AGENTLOOM_SWITCH_FILE``), containing ``{"mode": "incognito" | "dormant",
   "until": <epoch seconds or null>}``. Read on every check so a running MCP server
   follows changes on its next request. An expired switch is ignored; an unreadable or
   malformed file fails closed to ``dormant``.

``AGENTLOOM_WORKSPACE`` pins the session workspace key so a session launched from a
project directory stays attached to the instance workspace rather than opening a
separate session keyed to the project repository.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

MODE_ENV = "AGENTLOOM_SESSION_MODE"
WORKSPACE_ENV = "AGENTLOOM_WORKSPACE"
SWITCH_ENV = "AGENTLOOM_SWITCH_FILE"
MODES = ("active", "incognito", "dormant")


def switch_path() -> Path:
    return Path(os.environ.get(SWITCH_ENV) or Path.home() / ".agentloom" / "session-switch.json").expanduser()


def switch_state(now: Optional[float] = None) -> Optional[dict]:
    """Return the active switch file payload, or None. Malformed files fail closed."""
    path = switch_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {"mode": "dormant", "until": None, "problem": f"{path} is unreadable"}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        mode = data["mode"]
        until = data.get("until")
        if mode not in MODES or (until is not None and (isinstance(until, bool) or not isinstance(until, (int, float)))):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        return {"mode": "dormant", "until": None, "problem": f"{path} is malformed"}
    if until is not None and (time.time() if now is None else now) >= until:
        return None
    return {"mode": mode, "until": until}


def _env_mode() -> str:
    raw = (os.environ.get(MODE_ENV) or "active").strip().lower()
    return raw if raw in MODES else "dormant"


def session_mode() -> str:
    mode = _env_mode()
    switch = switch_state()
    if switch:
        mode = max(mode, switch["mode"], key=MODES.index)
    return mode


def mode_problem() -> Optional[str]:
    """Describe an unrecognized environment mode (treated as dormant)."""
    raw = os.environ.get(MODE_ENV)
    if raw and raw.strip().lower() not in MODES:
        return f"{MODE_ENV}={raw!r} is not one of {', '.join(MODES)}; treated as dormant"
    return None


def mode_source() -> str:
    """Human-readable explanation of why the current mode is active."""
    switch = switch_state()
    env = _env_mode()
    if switch and MODES.index(switch["mode"]) >= MODES.index(env) and switch["mode"] != "active":
        if switch.get("problem"):
            return f"switch file: {switch['problem']}; treated as dormant (remove or fix the switch file)"
        until = switch.get("until")
        when = ("until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(until))) if until else "until cleared"
        return f"session switch ({switch['mode']}), {when}"
    return mode_problem() or f"{MODE_ENV}={env}"


def notice() -> Optional[str]:
    """One-line banner shown by CLI and MCP surfaces while the session is restricted."""
    mode = session_mode()
    if mode == "active":
        return None
    return f"[session memory {mode}: {mode_source()}]"


def can_read() -> bool:
    return session_mode() in ("active", "incognito")


def can_write() -> bool:
    return session_mode() == "active"


def pinned_workspace() -> Optional[str]:
    value = (os.environ.get(WORKSPACE_ENV) or "").strip()
    return value or None


def refusal(action: str) -> str:
    mode = session_mode()
    why = mode_source()
    if mode == "dormant":
        return f"session memory is dormant ({why}): {action} skipped, no request sent"
    return f"session memory is {mode} ({why}): {action} would record something, so it was not run"

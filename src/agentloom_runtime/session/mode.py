"""Session modes and the pinned workspace: what a session may do, and which workspace it is.

``AGENTLOOM_SESSION_MODE`` decides what the session surfaces (CLI and MCP) may do:

* ``active`` (default): read and write session memory as usual.
* ``incognito``: read only. Nothing is recorded: no checkpoint, archive, index, activity
  (``resume`` is forced to ``peek``), local spool head, or external query embedding
  (search is lexical). Infrastructure request logs are outside this promise.
* ``dormant``: the session layer is off. Commands and tools return without loading the
  store or sending a request.

An unknown value fails closed to ``dormant``.

A machine-wide switch can make every session on this computer more restrictive without
touching IDE configs or restarting anything: ``loom sleep`` / ``loom incognito`` write
``~/.agentloom/session-switch.json`` (``AGENTLOOM_SWITCH_FILE`` overrides the path) and
``loom wake`` removes it. The file holds ``{"mode": "incognito" | "dormant", "until": <epoch
seconds or null>}``. It is read on every check, so a running MCP server follows it at its next
request. The switch can only restrict: the effective mode is the stricter of the environment
and the switch. An expired switch is ignored; an unreadable or malformed one counts as
``dormant``.

``AGENTLOOM_WORKSPACE`` pins the workspace key. Without it the key is derived from the
current directory's git remote, so a session started inside a project repository would key
itself to that project instead of the instance. A router that binds an instance to project
directories sets it to the instance repository's key.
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
    """The machine-wide switch in force, or None. Malformed means dormant (fail closed)."""
    path = switch_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {"mode": "dormant", "until": None, "problem": f"{path} is unreadable"}
    try:
        data = json.loads(raw)
        mode = data["mode"]
        until = data.get("until")
        if mode not in MODES or (until is not None and not isinstance(until, (int, float))):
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


def mode_source() -> str:
    """Why the session is in its current mode, for messages."""
    switch = switch_state()
    env = _env_mode()
    if switch and MODES.index(switch["mode"]) >= MODES.index(env) and switch["mode"] != "active":
        if switch.get("problem"):
            return f"switch file: {switch['problem']}; treated as dormant (run `loom wake`)"
        until = switch.get("until")
        when = ("until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(until))) if until else "until `loom wake`"
        return f"`loom {'sleep' if switch['mode'] == 'dormant' else 'incognito'}` switch, {when}"
    return mode_problem() or f"{MODE_ENV}={env}"


def notice() -> Optional[str]:
    """A one-line banner for surfaces to show while the session is not active."""
    mode = session_mode()
    if mode == "active":
        return None
    return f"[session memory {mode}: {mode_source()}]"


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
    why = mode_source()
    if mode == "dormant":
        return f"session memory is dormant ({why}): {action} skipped, no request sent"
    return f"session memory is {mode} ({why}): {action} would record something, so it was not run"

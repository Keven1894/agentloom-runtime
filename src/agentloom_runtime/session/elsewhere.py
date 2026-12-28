"""What to say when a lane is empty but the same agent already worked in this repository.

With one lane per computer a new computer starts empty, and "no previous session" would hide the work it
was set up to continue. The same happens when the operator is not set and falls back to the computer's user
name, which differs between computers. Nothing is written: the newest lane is read with ``peek``.
"""

from __future__ import annotations

from typing import Any

SHOWN = 5


def render_elsewhere(store: Any, agent_id: str, operator_id: str, workspace_key: str) -> str:
    """The agent's other lanes in this repository, newest first, or ``""`` when there are none.

    Lanes of the same operator are looked for first; those of another one are shown with its name.
    """
    for operator in (operator_id, None):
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
    lines = ["Nothing in this lane yet, but you have worked in this repository before. Most recent:",
             f"  lane:    {lane}  (updated {str(newest.updated_at)[:16]})",
             f"  next:    {checkpoint.get('next_action') or '(no next action was written)'}"]
    others = [name for who, name in found if who == owner and name != lane]
    if others:
        more = len(others) - SHOWN
        lines.append("  others:  " + ", ".join(others[:SHOWN]) + (f" and {more} more" if more > 0 else ""))
    if owner != operator_id:
        lines.append(f"It was saved by operator {owner!r}; here the operator is {operator_id!r}. To have one name on every "
                     f"computer,\nset AGENTLOOM_OPERATOR_ID={owner} in .env")
    flags = f"--lane {lane}" + (f" --operator {owner}" if owner != operator_id else "")
    lines += [f"To continue it here:  agentloom-session resume {flags}",
              f"                      and pass {flags} to the later commands too",
              "To start fresh:       work as usual; the next checkpoint opens this lane"]
    return "\n".join(lines)

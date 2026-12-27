"""What to say when a lane is empty but the same person already worked in this repository.

With one lane per computer a new computer starts empty, and "no previous session" would hide the work it
was set up to continue. Nothing is written: the newest lane is read with ``peek``.
"""

from __future__ import annotations

from typing import Any

SHOWN = 5


def render_elsewhere(store: Any, agent_id: str, operator_id: str, workspace_key: str) -> str:
    """The person's other lanes in this repository, newest first, or ``""`` when there are none."""
    found: dict[str, Any] = {}
    for s in store.search_sessions(agent_id=agent_id, operator_id=operator_id, workspace_key=workspace_key, limit=50):
        if s.status in ("open", "parked"):
            found.setdefault(s.lane, s)
    if not found:
        return ""
    lanes = list(found)
    pack = store.resume(agent_id, operator_id, workspace_key, lane=lanes[0], peek=True)
    checkpoint = (pack.checkpoint if pack else None) or {}
    lines = ["Nothing in this lane yet, but you have worked in this repository before. Most recent:",
             f"  lane:    {lanes[0]}  (updated {str(found[lanes[0]].updated_at)[:16]})",
             f"  next:    {checkpoint.get('next_action') or '(no next action was written)'}"]
    if lanes[1:]:
        more = len(lanes) - 1 - SHOWN
        lines.append("  others:  " + ", ".join(lanes[1:SHOWN + 1]) + (f" and {more} more" if more > 0 else ""))
    lines += [f"To continue it here:  agentloom-session resume --lane {lanes[0]}",
              f"                      and pass --lane {lanes[0]} to the later commands too",
              "To start fresh:       work as usual; the next checkpoint opens this lane"]
    return "\n".join(lines)

"""What to say when a lane is empty but the same agent already worked in this repository.

With one lane per computer a new computer starts empty, and "no previous session" would hide the work it
was set up to continue. The same happens when nobody set the operator and it falls back to the computer's
login name, which differs between computers. Nothing is written: the newest lane is read with ``peek``.
"""

from __future__ import annotations

from typing import Any

SHOWN = 5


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

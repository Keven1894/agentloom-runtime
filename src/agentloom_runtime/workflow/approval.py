"""A named person's yes, tied to exactly the content they saw. Without it nothing leaves."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agentloom_runtime.workflow.runlog import Run, now


class ApprovalMissing(RuntimeError):
    """Nobody approved this, or the content changed after they did."""


def request_approval(run: Run, action: str, content: str, summary: str) -> Path:
    """Write what the person is asked to approve. ``content`` is the fingerprint of what would go out."""
    run.write("summary.md", summary)
    run.log("approval_requested", action=action, content=content)
    return run.write("approval-request.json", json.dumps({"action": action, "content": content}, indent=2) + "\n")


def approve(run: Run, by: str) -> dict[str, Any]:
    """Record the person's yes. An agent runs this only after that person said so about this summary."""
    if not by.strip():
        raise ApprovalMissing("name the person who approved")
    path = run.dir / "approval-request.json"
    if not path.is_file():
        raise ApprovalMissing(f"run {run.id} is not waiting for an approval")
    record = {**json.loads(path.read_text(encoding="utf-8")), "by": by.strip(),
              "at": now().isoformat(timespec="seconds")}
    run.write("approval.json", json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    run.log("approved", **record)
    return record


def require_approval(run: Run, action: str, content: str) -> dict[str, Any]:
    path = run.dir / "approval.json"
    if not path.is_file():
        raise ApprovalMissing(f"nobody has approved {action} for run {run.id}")
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("action") != action or record.get("content") != content:
        raise ApprovalMissing(f"what was approved in run {run.id} is not what would go out now")
    return record

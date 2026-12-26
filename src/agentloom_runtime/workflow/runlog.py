"""The record of every run, and the money limit that is checked before each call.

Everything lives in ``.agentloom/runs/`` of the instance, which ignores itself in git: a run holds the full text the
models received.

* ``<run>/events.jsonl``: append-only; a request is written before it is sent, so nothing reaches a model unrecorded.
* ``replies/<digest>.json``: a finished reply by the hash of its exact request. The same request is answered from here,
  so a run that stopped at the limit continues without paying again for what it already has.
* ``ledger.jsonl``: what each call cost. A call is entered at its worst possible price first and corrected after; if the
  program dies in between, the worst price stands.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

RUNS_DIR = ".agentloom/runs"


class BudgetExceeded(RuntimeError):
    """The next call could pass a money limit, so it was not made."""


def now() -> datetime:
    return datetime.now(timezone.utc)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _append(path: Path, row: Mapping[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _rows(path: Path) -> Iterator[dict[str, Any]]:
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                yield json.loads(line)


def runs_dir(root: Path | str) -> Path:
    path = Path(root) / RUNS_DIR
    path.mkdir(parents=True, exist_ok=True)
    ignore = path / ".gitignore"
    if not ignore.is_file():
        ignore.write_text("*\n", encoding="utf-8")
    return path


class Ledger:
    """Spending of this instance on this computer."""

    def __init__(self, root: Path | str):
        self.path = runs_dir(root) / "ledger.jsonl"

    def reserve(self, run: str, call: str, worst_usd: float) -> None:
        _append(self.path, {"kind": "call", "run": run, "call": call, "usd": round(worst_usd, 6), "settled": False,
                            "at": now().isoformat(timespec="seconds")})

    def settle(self, run: str, call: str, usd: float) -> None:
        _append(self.path, {"kind": "call", "run": run, "call": call, "usd": round(usd, 6), "settled": True,
                            "at": now().isoformat(timespec="seconds")})

    def close_run(self, run: str, **summary: Any) -> None:
        _append(self.path, {"kind": "run", "run": run, "at": now().isoformat(timespec="seconds"), **summary})

    def calls(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for row in _rows(self.path):
            if row["kind"] == "call":  # the settled row replaces the reservation
                out[row["call"]] = row
        return out

    def spent(self, *, run: Optional[str] = None, month: Optional[str] = None) -> float:
        return sum(r["usd"] for r in self.calls().values()
                   if (run is None or r["run"] == run) and (month is None or r["at"].startswith(month)))

    def runs(self, workflow: Optional[str] = None, subject: Optional[str] = None) -> list[dict[str, Any]]:
        return [r for r in _rows(self.path) if r["kind"] == "run"
                and (workflow is None or r.get("workflow") == workflow)
                and (subject is None or r.get("subject") == subject)]

    def not_getting_cheaper(self, workflow: str, subject: str, times: int = 3) -> bool:
        """The last ``times`` runs of the same work each cost something, and no less than the run before them."""
        costs = [r["usd"] for r in self.runs(workflow, subject)][-(times + 1):]
        return len(costs) == times + 1 and all(b > 0 and b >= a for a, b in zip(costs, costs[1:]))


class Run:
    """One execution of a workflow."""

    def __init__(self, root: Path | str, workflow: str, subject: str, *, run_id: Optional[str] = None):
        self.root, self.workflow, self.subject = Path(root), workflow, subject
        slug = re.sub(r"[^A-Za-z0-9]+", "-", subject).strip("-").lower()[:40]
        self.id = run_id or f"{workflow}-{slug}-{now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
        self.dir = runs_dir(root) / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(root)
        self.steps = self.steps_without_model = self.model_calls = 0
        if run_id is None:
            self.log("run_start", workflow=workflow, subject=subject)

    @property
    def spent(self) -> float:
        return self.ledger.spent(run=self.id)

    def log(self, event: str, **data: Any) -> None:
        _append(self.dir / "events.jsonl", {"at": now().isoformat(timespec="milliseconds"), "event": event, **data})

    def events(self, event: Optional[str] = None) -> list[dict[str, Any]]:
        return [e for e in _rows(self.dir / "events.jsonl") if event is None or e["event"] == event]

    def step(self, name: str, *, used_model: bool, **data: Any) -> None:
        self.steps += 1
        self.steps_without_model += not used_model
        self.log("step", name=name, used_model=used_model, **data)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def finish(self, outcome: str, **data: Any) -> dict[str, Any]:
        summary = {"workflow": self.workflow, "subject": self.subject, "outcome": outcome, "usd": round(self.spent, 4),
                   "model_calls": self.model_calls, "steps": self.steps,
                   "steps_without_model": self.steps_without_model, **data}
        self.log("run_end", **summary)
        self.ledger.close_run(self.id, **summary)
        return summary

    # --- replies already paid for --------------------------------------------------------------

    def _reply_path(self, key: str) -> Path:
        folder = runs_dir(self.root) / "replies"
        folder.mkdir(exist_ok=True)
        return folder / f"{key}.json"

    def saved_reply(self, key: str) -> Optional[dict[str, Any]]:
        path = self._reply_path(key)
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def save_reply(self, key: str, value: Mapping[str, Any]) -> None:
        self._reply_path(key).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

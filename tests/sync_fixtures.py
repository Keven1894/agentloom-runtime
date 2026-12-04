"""Deterministic corpora for the Tier 2/3 syncer tests.

``tests/fixtures/sync_golden.json`` was produced by running the reference deployment's *own* collectors
(``Scripts/plan_memory/plan_memory_common.py`` and ``Scripts/message_embeddings/message_embedding_common.py``)
on exactly these corpora. The tests assert that the runtime's collectors give the same chunk ids and the same
content hashes, so a change that drifts from the original fails here.

Regenerate (only when the corpus is changed on purpose) with the reference deployment's Python:
``python tests/make_sync_golden.py <reference-deployment-root>``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# About 1,700 characters: two sections fit under the 4,000-character chunk target and a third does not,
# so the packing rule (and any change to the target) shows in how the long plan splits.
SECTION = ("This section records one step of the work, with enough text that several of them "
           "exceed the chunk target. " * 9).strip()
# One section of about 14,000 characters, which has to be split rather than packed (hard maximum 6,000).
HUGE_SECTION = ("A single very long section with no heading inside it, only prose that keeps going. " * 175).strip()


def _long_plan() -> str:
    parts = ["# Long plan that needs several chunks", "",
             "**Date:** 2026-11-02", "**Status:** In progress, " + "with a status sentence that runs well past the "
             "column width of one hundred and twenty eight characters so that it has to be clamped " * 1,
             "**Owner:** builder", "**Tags:** alpha, Beta", "Task ID: task-17", "", "Intro paragraph.", ""]
    for n in range(1, 6):
        parts += [f"## Step {n}", "", SECTION, ""]
    return "\n".join(parts) + "\n"


PLANS = {
    "docs/plan/todo/2026-11-01-short-plan.md": (
        "# Short plan\n\n**Date:** 2026-11-01\n**Status:** Draft\n**Owner:** builder\n"
        "**Project ID:** project-demo\nMessage ID: MSG-1234\n\nOne paragraph that fits in a chunk.\n"),
    "docs/plan/todo/2026-11-02-long-plan.md": _long_plan(),
    "docs/plan/todo/2026-11-03-one-huge-section.md": (
        "# One huge section\n\n**Status:** Open\n\n## Everything\n\n" + HUGE_SECTION + "\n"),
    "docs/plan/completed/2026-10-01-old-plan.md": (
        "# Old plan\n\n**Status:** Complete\ndurable_knowledge: true\n**Promoted To:** docs/guides/x.md\n\n"
        "Done long ago.\n"),
    "docs/plan/completed/2026-10-05-replaced-plan.md": (
        "# Replaced plan\n\n**Status:** Superseded\nSuperseded by: ../todo/2026-11-01-short-plan.md\n\nOld approach.\n"),
    "docs/plan/learning/notes.md": "# Learning notes\n\nWhat we learned.\n",
    "docs/plan/checkpoints/cp-1.md": "# Checkpoint one\n\nState at checkpoint.\n",
    "docs/plan/root-level-plan.md": "# Root level\n\nNo lifecycle folder.\n",
    # excluded:
    "docs/plan/README.md": "# Readme is not a plan\n",
    "docs/plan/plan_registry.md": "# generated\n",
}


def build_plan_tree(root: Path) -> None:
    for rel, text in PLANS.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


MESSAGES = [
    ("MSG-1", "alice", "bob", "Deploy plan", "Please review the deploy plan.", "request", "high", "open",
     {"project_id": "p1", "task_id": "t1", "summary": "ship it", "ignored": {"nested": 1}}, "t1", "p1", None),
    ("MSG-2", "bob", None, "", "Body only, no title.", "notification", "low", "open", "not json", None, None, None),
    ("MSG-3", "carol", "alice", "Empty message", "", "general", "medium", "open", None, None, None, None),
    ("MSG-4", "dave", "erin", "", "", "general", "medium", "open", None, None, None, None),  # no title, no body: skipped
]
# (reply id, message id, author, note, auto_generated)
REPLIES = [
    (1, "MSG-1", "bob", "Looks fine. " * 10, 0),
    (2, "MSG-1", "bob", "ok", 0),                      # too short for a human reply
    (3, "MSG-1", "bot", "Acknowledged. " * 12, 1),     # automatic, 168 chars < 240
    (4, "MSG-1", "bot", "Acknowledged in detail. " * 12, 1),  # automatic, long enough
    (5, "MSG-3", "alice", "Thanks " * 20, 0),
]


def build_message_db(conn: Any) -> None:
    conn.execute("""CREATE TABLE messages (id TEXT PRIMARY KEY, reporter TEXT, recipient TEXT, title TEXT,
        description TEXT, category TEXT, severity TEXT, status TEXT, context TEXT, task_id TEXT, project_id TEXT,
        package_id TEXT, created_at TEXT, updated_at TEXT)""")
    conn.execute("""CREATE TABLE message_replies (id INTEGER PRIMARY KEY, message_id TEXT, author TEXT, note TEXT,
        created_at TEXT, auto_generated INTEGER DEFAULT 0)""")
    for i, (mid, rep, rec, title, desc, cat, sev, status, ctx, task, proj, pkg) in enumerate(MESSAGES):
        conn.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, rep, rec, title, desc, cat, sev, status, json.dumps(ctx) if isinstance(ctx, dict) else ctx,
             task, proj, pkg, f"2026-11-0{i + 1}T10:00:00", f"2026-11-0{i + 1}T10:00:00"))
    for i, (rid, mid, author, note, auto) in enumerate(REPLIES):
        conn.execute("INSERT INTO message_replies VALUES (?,?,?,?,?,?)",
                     (rid, mid, author, note, f"2026-11-0{i + 1}T11:00:00", auto))
    conn.commit()

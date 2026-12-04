"""Produce tests/fixtures/sync_golden.json with the reference deployment's own collectors.

    <reference deployment python> tests/make_sync_golden.py <reference deployment root>

Run it with the reference deployment's interpreter. It imports that deployment's plan-memory and
message-embedding helpers, points them at the corpora in ``sync_fixtures``, and writes what they produce.
It does not touch any database of that deployment: the messages corpus is an in-memory SQLite database.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sync_fixtures  # noqa: E402


def main() -> int:
    ref = Path(sys.argv[1]).resolve()
    scripts = ref / "Scripts"
    sys.path[:0] = [str(scripts / "plan_memory"), str(scripts / "message_embeddings"), str(scripts)]
    os.environ["AGENTLOOM_DB_DRIVER"] = "sqlite"

    tmp = Path(tempfile.mkdtemp(prefix="sync-golden-"))
    sync_fixtures.build_plan_tree(tmp)

    import plan_memory_common as pmc

    pmc.REPO_ROOT = tmp
    pmc.PLAN_ROOT = tmp / "docs" / "plan"
    plans = [{"id": c.id, "path": c.path, "lifecycle": c.lifecycle, "title": c.title, "status": c.status,
              "owner": c.owner, "project_id": c.project_id, "task_id": c.task_id, "message_id": c.message_id,
              "tags": c.tags, "superseded_by": c.superseded_by, "durable_knowledge": c.durable_knowledge,
              "promoted_to": c.promoted_to, "date": c.date, "chunk_index": c.chunk_index,
              "chunk_total": c.chunk_total, "content_hash": c.content_hash}
             for c in pmc.collect_plan_chunks()]
    documents = [{"id": d.id, "chunk_total": d.chunk_total, "content_hash": d.content_hash}
                 for d in pmc.collect_plan_documents()]

    import message_embedding_common as mec

    class Row(sqlite3.Row):
        pass

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    sync_fixtures.build_message_db(conn)
    messages = [m.report_row() for m in mec.collect_message_chunks(conn)]
    only = [m.report_row() for m in mec.collect_message_chunks(conn, "MSG-1")]

    out = HERE / "fixtures" / "sync_golden.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"plans": plans, "documents": documents, "messages": messages,
                               "messages_msg1": only}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{len(plans)} plan chunks, {len(documents)} documents, {len(messages)} message chunks -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

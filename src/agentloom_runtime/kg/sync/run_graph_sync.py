#!/usr/bin/env python3
"""Run kg graph sync pipeline (JSON nodes + stubs + structural edges + backlink)."""

from __future__ import annotations

import json
import os
import sys

from agentloom_runtime.db import connect, is_mysql
from agentloom_runtime.kg.sync.graph_sync import run_graph_sync
from agentloom_runtime.kg.sync.rebuild import describe_db_target


def main() -> int:
    print(f"target: {describe_db_target()}")
    conn = connect()
    try:
        summary = run_graph_sync(conn, is_mysql=is_mysql(), dry_run=False)
        conn.commit()
    finally:
        conn.close()
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

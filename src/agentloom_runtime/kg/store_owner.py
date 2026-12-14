"""Which instance owns a store's ``knowledge_embeddings``.

``kg.sync.rebuild`` makes the table match one instance's files: every row it did not emit is
deleted. Pointed at another instance's database, it would delete that instance's knowledge. The
owner marker prevents that: the first committed rebuild records its instance, and every later
rebuild (and ``--reset``) refuses when the marker names a different one.

Partners never write ``knowledge_embeddings``; their knowledge goes to the team table through
``kg.team`` (one slice per instance).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from agentloom_runtime.db import dialect as sql_dialect

MARKER_TABLE = "kg_store_owner"
KNOWLEDGE_TABLE = "knowledge_embeddings"


class StoreOwnedByAnotherInstance(RuntimeError):
    """The store's marker names another instance (or this instance has no id to compare)."""


def guard_legacy_catalog(conn: Any, *, lock: bool = False) -> None:
    """Fence the unpartitioned legacy catalogs once a version has been activated."""
    if not sql_dialect.table_exists(conn, "owner_release_state"):
        return
    backend = sql_dialect.of(conn)
    if lock and backend == sql_dialect.SQLITE:
        # Start a write transaction without touching any rows. Activation
        # cannot move the pointer between this check and the legacy write.
        conn.execute("UPDATE owner_release_state SET generation = generation WHERE 1 = 0")
    suffix = " FOR UPDATE" if lock and backend == sql_dialect.MYSQL else ""
    rows = conn.execute("SELECT generation FROM owner_release_state" + suffix).fetchall()
    if any(row["generation"] > 0 for row in rows):
        raise StoreOwnedByAnotherInstance("The published catalog owns this store. Use the release publisher.")


@dataclass(frozen=True)
class OwnerCheck:
    marker: Optional[str]      # the instance recorded in the store, if any
    instance: Optional[str]    # this instance
    ok: bool
    reason: str = ""


def ensure_marker_table(conn: Any) -> None:
    if sql_dialect.of(conn) == sql_dialect.SQLITE:
        conn.execute(
            f"""CREATE TABLE IF NOT EXISTS {MARKER_TABLE} (
                  table_name  TEXT NOT NULL PRIMARY KEY,
                  instance_id TEXT NOT NULL,
                  claimed_at  TEXT NOT NULL
                )"""
        )
    else:
        conn.execute(
            f"""CREATE TABLE IF NOT EXISTS `{MARKER_TABLE}` (
                  `table_name`  VARCHAR(64)  NOT NULL,
                  `instance_id` VARCHAR(64)  NOT NULL,
                  `claimed_at`  DATETIME(3)  NOT NULL,
                  PRIMARY KEY (`table_name`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci"""
        )
    conn.commit()


def read_marker(conn: Any, table: str = KNOWLEDGE_TABLE) -> Optional[str]:
    """The instance recorded for ``table``; ``None`` if unclaimed or the marker table does not exist yet."""
    if not sql_dialect.table_exists(conn, MARKER_TABLE):
        return None
    row = conn.execute(f"SELECT instance_id FROM {MARKER_TABLE} WHERE table_name = ?", [table]).fetchone()
    return row["instance_id"] if row else None


def check_owner(conn: Any, instance: Optional[str], table: str = KNOWLEDGE_TABLE) -> OwnerCheck:
    """May ``instance`` rebuild ``table``? Reads only."""
    marker = read_marker(conn, table)
    if marker is None:
        return OwnerCheck(None, instance, True)
    if instance is None:
        return OwnerCheck(marker, None, False,
                          f"{table} belongs to instance {marker!r}, and this instance has no id to compare "
                          "(no .agentloom/instance.json with instance.id, and AGENTLOOM_INSTANCE_ID is unset)")
    if marker != instance:
        return OwnerCheck(marker, instance, False,
                          f"{table} belongs to instance {marker!r}; this is {instance!r}. Rebuilding would delete "
                          f"{marker!r}'s rows. A partner instance syncs to the team store instead (agentloom kg sync).")
    return OwnerCheck(marker, instance, True)


def claim(conn: Any, instance: str, table: str = KNOWLEDGE_TABLE) -> OwnerCheck:
    """Record ``instance`` as the owner if the table is unclaimed; refuse if another instance holds it."""
    ensure_marker_table(conn)
    check = check_owner(conn, instance, table)
    if not check.ok:
        raise StoreOwnedByAnotherInstance(check.reason)
    if check.marker is None:
        conn.execute(f"INSERT INTO {MARKER_TABLE} (table_name, instance_id, claimed_at) VALUES (?, ?, ?)",
                     [table, instance, datetime.now().isoformat(sep=" ", timespec="milliseconds")])
        conn.commit()
        return OwnerCheck(instance, instance, True)
    return check


__all__ = ["MARKER_TABLE", "KNOWLEDGE_TABLE", "OwnerCheck", "StoreOwnedByAnotherInstance", "check_owner",
           "claim", "ensure_marker_table", "read_marker"]

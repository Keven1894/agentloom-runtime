"""SQL that differs between MySQL and SQLite, in one place.

Callers pass the connection's dialect (``dialect.of(conn)``) and splice the
returned fragment into their statement. Only numbers produced by the runtime are
ever interpolated (minutes, hours); values go through ``?`` placeholders.

Timestamps: MySQL ``DATETIME(3)`` holds session-local time, and Python writes
naive local datetimes. The SQLite store keeps the same convention (local time,
``YYYY-MM-DD HH:MM:SS.fff`` text), so ordering and window arithmetic behave the
same. A SQLite store is single-host by construction, so its one clock is the
"server clock" the liveness and staleness rules ask for.
"""

from __future__ import annotations

import random
import time
from typing import Any, Callable, Mapping, Sequence, TypeVar

MYSQL = "mysql"
SQLITE = "sqlite"

_SQLITE_NOW = "strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')"


def of(conn: Any) -> str:
    """The connection's dialect. Objects without one (test fakes) count as MySQL."""
    return getattr(conn, "dialect", MYSQL)


def now(d: str) -> str:
    return "NOW(3)" if d == MYSQL else _SQLITE_NOW


def minutes_ago(d: str, minutes: int) -> str:
    m = int(minutes)
    if d == MYSQL:
        return f"(NOW(3) - INTERVAL {m} MINUTE)"
    return f"strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime', '-{m} minutes')"


def greatest(d: str, *exprs: str) -> str:
    """Largest argument; NULL if any argument is NULL (both dialects)."""
    return ("GREATEST(" if d == MYSQL else "max(") + ", ".join(exprs) + ")"


def _since(d: str, expr: str, unit: str, per_day: int) -> str:
    if d == MYSQL:
        return f"TIMESTAMPDIFF({unit}, {expr}, NOW(3))"
    # Truncates toward zero, as TIMESTAMPDIFF does.
    return f"CAST((julianday({_SQLITE_NOW}) - julianday({expr})) * {per_day} AS INTEGER)"


def hours_since(d: str, expr: str) -> str:
    return _since(d, expr, "HOUR", 24)


def minutes_since(d: str, expr: str) -> str:
    return _since(d, expr, "MINUTE", 1440)


def upsert(d: str, conflict: Sequence[str], assignments: Mapping[str, str]) -> str:
    """The tail of an INSERT that updates on a key collision.

    ``assignments`` map a column to an expression; use :func:`incoming` for the
    value the INSERT tried to write.
    """
    sets = ", ".join(f"{col} = {expr}" for col, expr in assignments.items())
    if d == MYSQL:
        return f"ON DUPLICATE KEY UPDATE {sets}"
    return f"ON CONFLICT ({', '.join(conflict)}) DO UPDATE SET {sets}"


def incoming(d: str, column: str) -> str:
    return f"VALUES({column})" if d == MYSQL else f"excluded.{column}"


def table_exists(conn: Any, table: str) -> bool:
    if of(conn) == MYSQL:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = ?",
            [table],
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'table' AND name = ?",
            [table],
        ).fetchone()
    return bool(row and int(row["n"]))


T = TypeVar("T")


def out_of_order(exc: BaseException) -> bool:
    """The database is stopped, starting, full or has no connection left; the request itself may be fine.

    These are the names that PEP 249 gives to what is "not necessarily under the control of the programmer".
    """
    return type(exc).__name__ in ("OperationalError", "InterfaceError", "InternalError")


def retry_deadlock(run: Callable[[], T], tries: int = 6) -> T:
    """Run a whole transaction again when MySQL ended it to break a deadlock (error 1213).

    MySQL rolls the victim back and expects the caller to repeat it. ``run`` must open, commit and roll back
    its own transaction, and have no effect outside it.
    """
    for left in range(tries - 1, -1, -1):
        try:
            return run()
        except Exception as exc:
            if not left or not exc.args or exc.args[0] != 1213:
                raise
            time.sleep(random.uniform(0.01, 0.05) * (tries - left))
    raise AssertionError("unreachable")

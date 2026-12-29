"""Database adapter for AgentLoom runtime code: MySQL (PyMySQL) or a local SQLite file.

MySQL is the shared, multi-host store. SQLite is the zero-config single-user store
(``AGENTLOOM_DB_DRIVER=sqlite``, default file ``<instance root>/.agentloom/local.db``);
it covers working-session memory (sessions, checkpoints, lanes, decisions). The
transcript archive, the session service and its tokens need MySQL.

Both adapters expose the same small surface (``execute`` / ``fetchone`` /
``fetchall`` / ``rowcount`` / ``commit`` / ``rollback`` / ``close``), take ``?``
placeholders, return :class:`HybridRow` rows, and name their SQL dialect in
``conn.dialect``. Dialect-specific SQL lives in :mod:`agentloom_runtime.db.dialect`.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence
from urllib.parse import parse_qs, unquote, urlparse

from agentloom_runtime.config import load_env


@dataclass(frozen=True)
class DatabaseSettings:
    driver: str
    host: Optional[str] = None
    port: int = 3306
    database: Optional[str] = None
    user: Optional[str] = None
    password: Optional[str] = None
    charset: str = "utf8mb4"
    path: Optional[str] = None  # SQLite file


def _default_sqlite_path() -> Path:
    from agentloom_runtime.kg.paths import get_repo_root

    return get_repo_root() / ".agentloom" / "local.db"


def _sqlite_path(raw: Optional[str]) -> str:
    """Resolve a SQLite path; relative paths are taken from the instance root."""
    if not raw:
        return str(_default_sqlite_path())
    path = Path(raw)
    if not path.is_absolute():
        from agentloom_runtime.kg.paths import get_repo_root

        path = get_repo_root() / path
    return str(path)


def get_database_settings() -> DatabaseSettings:
    """Read database settings from environment variables.

    MySQL: ``DATABASE_URL=mysql://…`` or ``AGENTLOOM_DB_HOST/PORT/NAME/USER/PASSWORD``.
    SQLite: ``DATABASE_URL=sqlite:///path`` or ``AGENTLOOM_DB_DRIVER=sqlite`` with an
    optional ``AGENTLOOM_DB_PATH``.
    """
    load_env()
    database_url = os.environ.get("DATABASE_URL") or os.environ.get("AGENTLOOM_DATABASE_URL")
    if database_url:
        return settings_from_url(database_url)

    driver = os.environ.get("AGENTLOOM_DB_DRIVER", "mysql").lower()
    if driver == "sqlite":
        return DatabaseSettings(driver="sqlite", path=_sqlite_path(os.environ.get("AGENTLOOM_DB_PATH")))
    if driver != "mysql":
        raise RuntimeError(f"Unsupported AGENTLOOM_DB_DRIVER {driver!r}; use mysql or sqlite")
    return _mysql_settings_from_env()


def settings_from_url(database_url: str) -> DatabaseSettings:
    """Settings for a ``mysql://`` or ``sqlite:///`` URL (also used for a second store)."""
    parsed = urlparse(database_url)
    scheme = parsed.scheme.lower()
    if scheme in {"mysql", "mysql+pymysql"}:
        query = parse_qs(parsed.query)
        return DatabaseSettings(
            driver="mysql",
            host=parsed.hostname,
            port=parsed.port or 3306,
            database=parsed.path.lstrip("/") or None,
            user=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
            charset=(query.get("charset") or ["utf8mb4"])[0],
        )
    if scheme == "sqlite":
        # sqlite:///relative.db, sqlite:////abs/path.db, sqlite:///C:/abs/path.db
        rest = database_url.split("://", 1)[1]
        rest = rest[1:] if rest.startswith("/") else rest
        return DatabaseSettings(driver="sqlite", path=_sqlite_path(unquote(rest) or None))
    raise RuntimeError(f"Unsupported database URL scheme {scheme!r}; use mysql:// or sqlite:///")


def _mysql_settings_from_env() -> DatabaseSettings:
    return DatabaseSettings(
        driver="mysql",
        host=os.environ.get("AGENTLOOM_DB_HOST"),
        port=int(os.environ.get("AGENTLOOM_DB_PORT", "3306")),
        database=os.environ.get("AGENTLOOM_DB_NAME"),
        user=os.environ.get("AGENTLOOM_DB_USER"),
        password=os.environ.get("AGENTLOOM_DB_PASSWORD"),
        charset=os.environ.get("AGENTLOOM_DB_CHARSET", "utf8mb4"),
    )


class HybridRow(dict):
    """A result row addressable by column name, position, or slice.

    Iteration yields **values**, matching ``sqlite3.Row`` and the DB-API rather
    than ``dict``. Inheriting dict's key iteration would make the most ordinary
    line in database code::

        for schema, table in cursor.fetchall():

    bind the column *names* to those variables — no exception, just wrong data
    that looks right until something downstream tries to do arithmetic on it.

    Key-based membership is preserved, so ``"col" in row`` still asks whether
    the column exists. Use ``row.values()`` or ``in tuple(row)`` to test values.
    """

    def __init__(self, columns: Sequence[str], values: Sequence[Any]):
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, (int, slice)):
            return self._values[key]
        return super().__getitem__(key)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __contains__(self, key: Any) -> bool:
        # Deliberately still key-based: `"column" in row` is the useful question.
        return dict.__contains__(self, key)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self):  # noqa: D102 - dict protocol, kept for ``dict(row)`` / ``**row``
        return dict.keys(self)


def _translate_placeholders(sql: str) -> str:
    """Translate sqlite-style '?' placeholders to PyMySQL '%s'."""
    parts = [part.replace("%", "%%") for part in sql.split("?")]
    return "%s".join(parts)


class _EmptyCursor:
    rowcount = 0
    lastrowid = None

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list:
        return []


class MySQLCursorAdapter:
    def __init__(self, cursor: Any):
        self._cursor = cursor
        self._columns: list[str] = []

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> Any:
        return self._cursor.lastrowid

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> Any:
        self._cursor.execute(_translate_placeholders(sql), params)
        self._columns = [col[0] for col in self._cursor.description or []]
        return self

    def executemany(self, sql: str, params_list: Iterable[Sequence[Any]]) -> Any:
        self._cursor.executemany(_translate_placeholders(sql), params_list)
        self._columns = [col[0] for col in self._cursor.description or []]
        return self

    def fetchone(self) -> Optional[HybridRow]:
        row = self._cursor.fetchone()
        if row is None:
            return None
        return HybridRow(self._columns, row)

    def fetchall(self) -> list[HybridRow]:
        return [HybridRow(self._columns, row) for row in self._cursor.fetchall()]


class MySQLConnectionAdapter:
    dialect = "mysql"

    def __init__(self, raw_connection: Any):
        self._conn = raw_connection
        self.row_factory = None

    def cursor(self) -> MySQLCursorAdapter:
        return MySQLCursorAdapter(self._conn.cursor())

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> Any:
        lowered = sql.strip().lower()
        if lowered.startswith("pragma "):
            return _EmptyCursor()
        cursor = self.cursor()
        cursor.execute(sql, params)
        return cursor

    def executemany(self, sql: str, params_list: Iterable[Sequence[Any]]) -> Any:
        cursor = self.cursor()
        cursor.executemany(sql, params_list)
        return cursor

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        if self._conn.open:  # else the server has ended it, and the error that says so is on its way to the caller
            self._conn.rollback()

    def close(self) -> None:
        if self._conn.open:
            self._conn.close()

    def __enter__(self) -> "MySQLConnectionAdapter":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# --- SQLite -------------------------------------------------------------------

#: Declared type of every timestamp column in the SQLite schema. A name of our own,
#: so the converter below never touches another SQLite user in the same process;
#: it contains "TEXT", so SQLite gives the column TEXT affinity.
SQLITE_DATETIME_TYPE = "AL_DATETIME_TEXT"

#: Local time with milliseconds: what MySQL ``DATETIME(3)`` holds and what the
#: dialect's ``now()`` writes, so text comparison orders correctly.
SQLITE_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


def _parse_sqlite_datetime(raw: bytes) -> datetime:
    return datetime.fromisoformat(raw.decode("utf-8"))


sqlite3.register_converter(SQLITE_DATETIME_TYPE, _parse_sqlite_datetime)


def _sqlite_param(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone().replace(tzinfo=None)
        return value.strftime(SQLITE_DATETIME_FORMAT)[:-3]
    return value


class SQLiteCursorAdapter:
    def __init__(self, cursor: sqlite3.Cursor):
        self._cursor = cursor
        self._columns: list[str] = []

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> Any:
        return self._cursor.lastrowid

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> Any:
        self._cursor.execute(sql, [_sqlite_param(v) for v in (params or [])])
        self._columns = [col[0] for col in self._cursor.description or []]
        return self

    def executemany(self, sql: str, params_list: Iterable[Sequence[Any]]) -> Any:
        self._cursor.executemany(sql, ([_sqlite_param(v) for v in row] for row in params_list))
        self._columns = [col[0] for col in self._cursor.description or []]
        return self

    def fetchone(self) -> Optional[HybridRow]:
        row = self._cursor.fetchone()
        return None if row is None else HybridRow(self._columns, row)

    def fetchall(self) -> list[HybridRow]:
        return [HybridRow(self._columns, row) for row in self._cursor.fetchall()]


class SQLiteConnectionAdapter:
    dialect = "sqlite"

    def __init__(self, raw_connection: sqlite3.Connection):
        self._conn = raw_connection
        self.row_factory = None

    def cursor(self) -> SQLiteCursorAdapter:
        return SQLiteCursorAdapter(self._conn.cursor())

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> Any:
        cursor = self.cursor()
        cursor.execute(sql, params)
        return cursor

    def executemany(self, sql: str, params_list: Iterable[Sequence[Any]]) -> Any:
        cursor = self.cursor()
        cursor.executemany(sql, params_list)
        return cursor

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SQLiteConnectionAdapter":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _connect_sqlite(settings: DatabaseSettings, timeout: float) -> SQLiteConnectionAdapter:
    path = Path(settings.path or _default_sqlite_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.name == ".agentloom":
        ignore = path.parent / ".gitignore"
        if not ignore.exists():
            # The local store holds session history; it is never meant for git.
            ignore.write_text(f"{path.name}\n{path.name}-*\n", encoding="utf-8")
    raw = sqlite3.connect(
        str(path),
        timeout=timeout,
        detect_types=sqlite3.PARSE_DECLTYPES,
        check_same_thread=False,
    )
    raw.execute("PRAGMA foreign_keys = ON")
    raw.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    raw.execute("PRAGMA journal_mode = WAL")
    return SQLiteConnectionAdapter(raw)


def connect(
    timeout: float = 30.0,
    check_same_thread: bool = False,
    settings: Optional[DatabaseSettings] = None,
) -> Any:
    """Open a connection (MySQL or SQLite) using AgentLoom runtime configuration."""
    del check_same_thread  # kept for call-site compatibility
    settings = settings or get_database_settings()
    if settings.driver == "sqlite":
        return _connect_sqlite(settings, timeout)
    if settings.driver != "mysql":
        raise RuntimeError(f"Unsupported database driver: {settings.driver}")

    try:
        import pymysql
    except ImportError as exc:
        raise RuntimeError(
            "PyMySQL is required. Install agentloom-runtime and configure DATABASE_URL "
            "or AGENTLOOM_DB_* variables."
        ) from exc
    if not all([settings.host, settings.database, settings.user]):
        raise RuntimeError(
            "MySQL configuration requires AGENTLOOM_DB_HOST, AGENTLOOM_DB_NAME, "
            "and AGENTLOOM_DB_USER, or a DATABASE_URL."
        )
    prod_name = os.environ.get("AGENTLOOM_DB_PROD_NAME", "").strip()
    if os.environ.get("AGENTLOOM_PYTEST") == "1" and prod_name and settings.database == prod_name:
        raise RuntimeError(
            f"pytest must not use production database '{prod_name}'. "
            "Set AGENTLOOM_TEST_DB_NAME to a dedicated test database."
        )
    raw = pymysql.connect(
        host=settings.host,
        port=settings.port,
        user=settings.user,
        password=settings.password or "",
        database=settings.database,
        charset=settings.charset,
        autocommit=False,
        connect_timeout=int(timeout),
    )
    return MySQLConnectionAdapter(raw)


def is_mysql() -> bool:
    return get_database_settings().driver == "mysql"


def is_sqlite() -> bool:
    return get_database_settings().driver == "sqlite"

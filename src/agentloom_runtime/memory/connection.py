"""Which database the memory indexes read: the runtime's, unless the host says otherwise.

Every index, the sync watermark and the query-embedding cache open connections
through ``connect()`` here. By default that is ``agentloom_runtime.db.connect``
(configured by ``AGENTLOOM_DB_*`` / ``DATABASE_URL``). A host whose stores live
in its own database, configured its own way, registers its connection factory
once at start-up::

    from agentloom_runtime.memory.connection import set_connection_factory
    set_connection_factory(my_app.storage.connect)

The factory must return a connection with ``execute(sql, params)`` returning a
cursor with ``fetchone``/``fetchall`` over mapping rows, plus ``commit`` and
``close`` (the runtime's adapters and the reference deployment's both do).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

_factory: Optional[Callable[[], Any]] = None


def set_connection_factory(factory: Optional[Callable[[], Any]]) -> None:
    """Use ``factory`` for every memory index; ``None`` restores the runtime's own ``connect``."""
    global _factory
    _factory = factory


def would_create_store() -> bool:
    """True when connecting now would create a local SQLite file that does not exist yet.

    Optional reads (the sync watermark, the query-embedding cache) skip
    themselves in that case instead of creating an empty store as a side effect.
    """
    if _factory is not None:
        return False
    try:
        from pathlib import Path

        from agentloom_runtime.db import get_database_settings

        settings = get_database_settings()
    except Exception:  # noqa: BLE001 - unknown configuration: do not connect for an optional read
        return True
    return settings.driver == "sqlite" and not Path(settings.path or "").is_file()


def connect() -> Any:
    if _factory is not None:
        return _factory()
    from agentloom_runtime.db import connect as runtime_connect

    return runtime_connect()

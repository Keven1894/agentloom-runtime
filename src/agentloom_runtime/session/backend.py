"""Pick the session store at call time: the local database, or a session service.

Callers import ``store`` from here instead of from
:mod:`agentloom_runtime.session.store` and keep writing ``store.resume(...)``.

* ``AGENTLOOM_SESSION_URL`` unset (the default): every attribute comes from the
  local store module. Behavior is exactly what it was.
* ``AGENTLOOM_SESSION_URL`` set: operations in
  :data:`agentloom_runtime.session.codec.OPERATIONS` go to the service with
  ``AGENTLOOM_SESSION_TOKEN``. Pure helpers (rendering, host-switch detection),
  classes and constants still come from the local module. Any other store
  function is refused with a message, because it would need the database.

The decision is made on every attribute access, after ``load_env`` has run, so
a repository ``.env`` can switch a machine to remote mode.
"""

from __future__ import annotations

from typing import Any, Optional

from agentloom_runtime.session import codec
from agentloom_runtime.session import store as _local
from agentloom_runtime.session.remote import TOKEN_ENV, URL_ENV, RemoteStore, remote_configured

#: Store functions that never touch the database and so run locally in remote mode.
LOCAL_PURE = frozenset(
    {
        "as_naive_datetime",
        "detect_host_switch",
        "is_auto_checkpoint",
        "next_archive_title",
        "normalize_presentation",
        "normalize_transcript_title",
        "render_host_switch_banner",
        "render_other_lanes",
        "render_resume_pack",
    }
)


class RemoteUnsupported(RuntimeError):
    """A store function that needs direct database access was called in remote mode."""


class _StoreProxy:
    def __init__(self) -> None:
        self._remote: Optional[RemoteStore] = None
        self._remote_key: Optional[tuple[str, str]] = None

    def remote(self) -> RemoteStore:
        import os

        key = (os.environ.get(URL_ENV, ""), os.environ.get(TOKEN_ENV, ""))
        if self._remote is None or self._remote_key != key:
            self._remote = RemoteStore.from_env()
            self._remote_key = key
        return self._remote

    @property
    def mode(self) -> str:
        return "remote" if remote_configured() else "local"

    def __getattr__(self, name: str) -> Any:
        if not remote_configured():
            return getattr(_local, name)
        if name in codec.OPERATIONS:
            return getattr(self.remote(), name)
        attr = getattr(_local, name)
        if name in LOCAL_PURE or isinstance(attr, type) or not callable(attr):
            return attr
        raise RemoteUnsupported(
            f"'{name}' needs direct database access and is not available through the "
            f"session service. Unset {URL_ENV} to use a local database connection."
        )


store = _StoreProxy()

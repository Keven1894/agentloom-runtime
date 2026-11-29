"""Remote session store: the client side of the session service.

:class:`RemoteStore` exposes the same functions as
:mod:`agentloom_runtime.session.store`, so the CLI and MCP tools work unchanged.
Each call is forwarded to the service with the caller's personal token.

Session memory is advisory to the agent's work. When the service cannot be
reached the client raises :class:`RemoteUnavailable`; the CLI then warns and
carries on, and a checkpoint is written to a local spool (:class:`Spool`) to be
replayed later. Authentication errors are not offline errors: they raise
:class:`RemoteAuthError` and are never spooled.
"""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from agentloom_runtime.session import codec
from agentloom_runtime.session.codec import RemoteAuthError, RemoteUnavailable

URL_ENV = "AGENTLOOM_SESSION_URL"
TOKEN_ENV = "AGENTLOOM_SESSION_TOKEN"
TIMEOUT_ENV = "AGENTLOOM_SESSION_TIMEOUT"
SPOOL_ENV = "AGENTLOOM_SESSION_SPOOL"
DEFAULT_TIMEOUT = 15.0


def remote_configured() -> bool:
    return bool(os.environ.get(URL_ENV, "").strip())


class RemoteStore:
    """Forward ``store.<op>(**kwargs)`` calls to a session service."""

    def __init__(self, url: str, token: Optional[str], timeout: float = DEFAULT_TIMEOUT):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "RemoteStore":
        url = os.environ.get(URL_ENV, "").strip()
        if not url:
            raise RuntimeError(f"{URL_ENV} is not set")
        token = os.environ.get(TOKEN_ENV, "").strip() or None
        try:
            timeout = float(os.environ.get(TIMEOUT_ENV) or DEFAULT_TIMEOUT)
        except ValueError:
            timeout = DEFAULT_TIMEOUT
        return cls(url, token, timeout)

    # -- transport ---------------------------------------------------------

    def health(self) -> dict[str, Any]:
        req = urllib.request.Request(f"{self.url}/v1/health", method="GET")
        return self._send(req)

    def call(self, op: str, **kwargs: Any) -> Any:
        if op not in codec.OPERATIONS:
            raise AttributeError(f"session operation {op!r} is not available over the service")
        if not self.token:
            raise RemoteAuthError(401, "missing_token", f"set {TOKEN_ENV} to your personal session token")
        body = json.dumps({"op": op, "args": codec.encode_args(kwargs)}, ensure_ascii=False, default=str)
        req = urllib.request.Request(
            f"{self.url}/v1/call",
            data=body.encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
        )
        payload = self._send(req)
        return codec.decode_result(op, payload.get("result"))

    def _send(self, req: urllib.request.Request) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                payload = {}
            raise codec.decode_error(exc.code, payload.get("error") or {}) from None
        except (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError) as exc:
            raise RemoteUnavailable(f"session service unreachable at {self.url}: {exc}") from None

    # -- store-shaped surface -----------------------------------------------

    def __getattr__(self, name: str) -> Any:
        if name in codec.OPERATIONS:
            return lambda *args, **kwargs: self._positional(name, args, kwargs)
        raise AttributeError(name)

    def _positional(self, op: str, args: tuple, kwargs: dict[str, Any]) -> Any:
        """Accept the positional calls the CLI makes (e.g. ``resume(a, o, w)``)."""
        if args:
            names = _POSITIONAL.get(op)
            if names is None or len(args) > len(names):
                raise TypeError(f"{op} does not accept {len(args)} positional arguments remotely")
            kwargs = {**dict(zip(names, args)), **kwargs}
        return self.call(op, **kwargs)


#: Positional parameter names, in store order, for operations the CLI or MCP
#: call positionally. Keyword calls need no entry.
_POSITIONAL: dict[str, tuple[str, ...]] = {
    "open_session": ("agent_id", "operator_id", "workspace_key", "title", "host"),
    "resume": ("agent_id", "operator_id", "workspace_key"),
    "checkpoint": ("session_id",),
    "list_checkpoints": ("session_id", "limit"),
    "hours_since_last_checkpoint": ("session_id",),
    "list_decisions": ("session_id", "limit", "include_lineage"),
    "set_session_title": ("session_id", "title"),
    "park_session": ("session_id",),
    "close_session": ("session_id",),
    "get_session_lineage": ("session_id",),
    "get_session": ("session_id",),
    "live_hosts": ("session_id", "exclude_host", "within_minutes"),
    "resolve_workspace_key": ("workspace_key",),
    "get_workspace_session_tree": ("workspace_key",),
    "add_workspace_alias": ("alias_key", "canonical_key", "note", "migrate_existing"),
    "store_transcript": ("doc",),
    "get_transcript_record": ("transcript_id",),
    "search_archive": ("query",),
    "index_workspace": ("workspace_key",),
}


# --------------------------------------------------------------------------
# offline spool
# --------------------------------------------------------------------------


def default_spool_dir() -> Path:
    override = os.environ.get(SPOOL_ENV, "").strip()
    return Path(override) if override else Path.home() / ".agentloom" / "session-spool"


class Spool:
    """Checkpoints written while the service was unreachable.

    An entry records the *identity and lane*, not a session id, because the
    session id itself can only be resolved by the service. Replay resolves
    the session first, then writes the checkpoint.
    """

    def __init__(self, directory: Optional[Path] = None):
        self.directory = directory or default_spool_dir()

    def add(self, entry: dict[str, Any]) -> Path:
        """Spool ``{"identity": {...}, "checkpoint": {store.checkpoint kwargs}}``."""
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = dict(entry)
        payload["checkpoint"] = codec.encode_args(dict(entry.get("checkpoint") or {}))
        payload.setdefault("spooled_at", datetime.now().isoformat())
        path = self.directory / f"{datetime.now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def entries(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        return sorted(self.directory.glob("*.json"))

    def flush(self, remote: RemoteStore) -> list[dict[str, Any]]:
        """Replay spooled checkpoints, oldest first. Stops at the first offline error."""
        results = []
        for path in self.entries():
            entry = json.loads(path.read_text(encoding="utf-8"))
            ident = entry["identity"]
            # Spooled offline, so the workspace alias was never resolved.
            workspace_key = remote.resolve_workspace_key(ident["workspace_key"])
            lane = ident.get("lane", "default")
            pack = remote.resume(ident["agent_id"], ident["operator_id"], workspace_key, lane=lane, peek=True)
            if pack is None:
                session, _ = remote.open_session(
                    ident["agent_id"], ident["operator_id"], workspace_key, lane=lane
                )
                session_id = session.session_id
            else:
                session_id = pack.session.session_id
            checkpoint_id = remote.checkpoint(session_id, **codec.decode_args(entry["checkpoint"]))
            path.unlink()
            results.append({"spooled_at": entry.get("spooled_at"), "session_id": session_id, "checkpoint_id": checkpoint_id})
        return results

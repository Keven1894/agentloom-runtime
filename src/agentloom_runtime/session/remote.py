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
import hashlib
import os
import socket
import tempfile
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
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
        """Accept positional calls exactly as the local store does."""
        if args:
            names = positional_names(op)
            if len(args) > len(names):
                raise TypeError(f"{op} takes at most {len(names)} positional arguments")
            kwargs = {**dict(zip(names, args)), **kwargs}
        return self.call(op, **kwargs)


def positional_names(op: str) -> tuple[str, ...]:
    """Positional parameter names of the local store function, in order.

    Read from the real signature rather than kept in a table, so the remote
    client cannot drift from the store it stands in for.
    """
    import inspect

    from agentloom_runtime.session import store as local

    params = inspect.signature(getattr(local, op)).parameters.values()
    return tuple(
        p.name for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    )


# --------------------------------------------------------------------------
# offline spool
# --------------------------------------------------------------------------


def default_spool_dir() -> Path:
    override = os.environ.get(SPOOL_ENV, "").strip()
    return Path(override) if override else Path.home() / ".agentloom" / "session-spool"


class Spool:
    """Checkpoints written while the service was unreachable.

    Entries retain the identity, lane, event ID, original time and predecessor.
    A known session ID is pinned before sending, so a lost acknowledgement
    cannot replay into a different session. Unknown predecessors are guarded
    too: they become history when the server already has progress.
    """

    def __init__(self, directory: Optional[Path] = None):
        self.directory = directory or default_spool_dir()

    @staticmethod
    def _write(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".pending-", delete=False) as tmp:
            temporary = Path(tmp.name)
            try:
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _head_path(self, identity: dict[str, Any]) -> Path:
        identity = dict(identity, lane=identity.get("lane", "default"))
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).casefold().encode()).hexdigest()
        return self.directory / "heads" / f"{key}.json"

    def remember(self, identity: dict[str, Any], session_id: str, checkpoint_id: Optional[str],
                 lane: Optional[str] = None) -> None:
        """Record the head this machine last saw for an identity and lane.

        With an omitted lane (``identity["lane"] is None``) the service chose the
        lane; ``lane`` records which one, so a checkpoint spooled offline later is
        frozen to that lane instead of being resolved again at replay.
        """
        head: dict[str, Any] = {"session_id": session_id, "checkpoint_id": checkpoint_id}
        if lane:
            head["lane"] = lane
        self._write(self._head_path(identity), head)

    def remember_resolved(self, identity: dict[str, Any], session: Any, checkpoint_id: Optional[str],
                          omitted: bool) -> None:
        """Remember the session's own lane, and the omitted-lane alias that led to it."""
        self.remember(dict(identity, lane=session.lane), session.session_id, checkpoint_id)
        if omitted:
            self.remember(dict(identity, lane=None), session.session_id, checkpoint_id, lane=session.lane)

    def observed(self, identity: dict[str, Any]) -> dict[str, Any]:
        path = self._head_path(identity)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def add(self, entry: dict[str, Any]) -> Path:
        """Spool ``{"identity": {...}, "checkpoint": {store.checkpoint kwargs}}``."""
        payload = dict(entry)
        cp = dict(entry.get("checkpoint") or {})
        observed = self.observed(entry["identity"])
        # Consecutive offline writes form a chain. Two concurrent writers that
        # saw the same predecessor remain a visible fork, rather than guessing.
        if "expected_checkpoint_id" not in cp:
            pending = [json.loads(p.read_text(encoding="utf-8")) for p in self.entries()]
            same_lane = [p for p in pending if p["identity"] == entry["identity"]]
            predecessor = same_lane[-1]["checkpoint"].get("event_id") if same_lane else observed.get("checkpoint_id")
            cp["expected_checkpoint_id"] = predecessor
        cp.setdefault("check_previous", True)
        cp.setdefault("event_id", str(uuid.uuid4()))
        cp.setdefault("occurred_at", datetime.now(timezone.utc).isoformat())
        payload.setdefault("session_id", observed.get("session_id"))
        payload["checkpoint"] = codec.encode_args(cp)
        payload.setdefault("spooled_at", cp["occurred_at"])
        path = self.directory / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}-{cp['event_id']}.json"
        self._write(path, payload)
        return path

    def entries(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        pending = [(p, json.loads(p.read_text(encoding="utf-8")))
                   for p in sorted(self.directory.glob("*.json"))]
        result = []
        # Follow causal order even if a laptop's clock moved backwards.
        while pending:
            ids = {e["checkpoint"].get("event_id") for _, e in pending} - {None}
            ready = [(p, e) for p, e in pending if e["checkpoint"].get("expected_checkpoint_id") not in ids]
            if not ready:
                raise ValueError("checkpoint spool contains a predecessor cycle")
            ready_paths = {p for p, _ in ready}
            result.extend(p for p, _ in ready)
            pending = [(p, e) for p, e in pending if p not in ready_paths]
        return result

    def flush(self, remote: RemoteStore) -> list[dict[str, Any]]:
        """Replay spooled checkpoints, oldest first. Stops at the first offline error."""
        results = []
        for path in self.entries():
            entry = json.loads(path.read_text(encoding="utf-8"))
            ident = entry["identity"]
            # Upgrade pre-protocol entries once, before making any request.
            # An unknown predecessor is deliberately not replaced by today's head.
            cp = entry["checkpoint"]
            cp.setdefault("event_id", str(uuid.uuid5(uuid.NAMESPACE_URL, path.name)))
            cp.setdefault("occurred_at", entry.get("spooled_at") or datetime.now(timezone.utc).isoformat())
            if datetime.fromisoformat(cp["occurred_at"].replace("Z", "+00:00")).tzinfo is None:
                cp["occurred_at"] = datetime.fromisoformat(cp["occurred_at"]).astimezone(timezone.utc).isoformat()
            cp.setdefault("expected_checkpoint_id", None)
            cp["check_previous"] = True
            self._write(path, entry)
            # Spooled offline, so the workspace alias was never resolved.
            workspace_key = remote.resolve_workspace_key(ident["workspace_key"])
            lane = ident.get("lane", "default")
            pack = remote.resume(ident["agent_id"], ident["operator_id"], workspace_key, lane=lane, peek=True)
            if entry.get("session_id"):
                session_id = entry["session_id"]
            elif pack is None:
                session, _ = remote.open_session(
                    ident["agent_id"], ident["operator_id"], workspace_key, lane=lane
                )
                session_id = session.session_id
            else:
                session_id = pack.session.session_id
            # Persist the resolved target too, so a retry cannot drift into a
            # replacement session opened while the acknowledgement was lost.
            entry["session_id"] = session_id
            self._write(path, entry)
            checkpoint_id = remote.checkpoint(session_id, **codec.decode_args(cp))
            receipt = remote.get_checkpoint(session_id, checkpoint_id)
            event = ((receipt or {}).get("payload") or {}).get("checkpoint_event", {})
            if event.get("event_id") != cp["event_id"]:
                raise RuntimeError("checkpoint receipt missing; entry retained for a compatible service")
            current = remote.resume(ident["agent_id"], ident["operator_id"], workspace_key, lane=lane, peek=True)
            if current:
                self.remember_resolved(ident, current.session, (current.checkpoint or {}).get("checkpoint_id"),
                                       omitted=lane is None)
            path.unlink(missing_ok=True)
            results.append({"spooled_at": entry.get("spooled_at"), "session_id": session_id,
                            "checkpoint_id": checkpoint_id,
                            "status": "history_conflict" if event.get("historical") else "saved",
                            "observed_checkpoint_id": event.get("observed_checkpoint_id")})
        return results

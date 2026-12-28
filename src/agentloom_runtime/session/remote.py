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

import hashlib
import http.client
import json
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
from agentloom_runtime.session.codec import CheckpointCompatibilityError, RemoteAuthError, RemoteError, RemoteUnavailable

URL_ENV = "AGENTLOOM_SESSION_URL"
TOKEN_ENV = "AGENTLOOM_SESSION_TOKEN"
TIMEOUT_ENV = "AGENTLOOM_SESSION_TIMEOUT"
SPOOL_ENV = "AGENTLOOM_SESSION_SPOOL"
DEFAULT_TIMEOUT = 15.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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
        if not url.lower().startswith(("https://", "http://")):
            raise RemoteError(0, "bad_address", f"{URL_ENV} must start with https://, not {url!r}")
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

    @property
    def destination(self) -> str:
        # Store only a fingerprint. Rotating the token leaves the destination intact.
        return hashlib.sha256(self.url.encode()).hexdigest()

    def require_checkpoint_events(self, agent_id: str) -> dict[str, Any]:
        try:
            result = self.call("checkpoint_capabilities", agent_id=agent_id)
        except RemoteError as exc:
            if exc.code != "unknown_operation":
                raise
            raise CheckpointCompatibilityError(
                "The service does not advertise guarded checkpoints. Upgrade it, or use "
                "--legacy-checkpoint for a deliberately unguarded online write."
            ) from exc
        if (not isinstance(result, dict) or result.get("protocol") != 2
                or any(result.get(key) is not True for key in ("service", "enabled", "storage"))):
            raise CheckpointCompatibilityError("Guarded checkpoint support or storage readiness is unverified.")
        if result.get("agent_id") != agent_id:
            raise CheckpointCompatibilityError("The authenticated agent does not match the checkpoint identity.")
        return result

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
            try:
                answer = urllib.request.build_opener(_NoRedirect()).open(req, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                answer = exc  # an answer all the same
            with answer:
                status, body = answer.code, answer.read()
        except (http.client.InvalidURL, ValueError):  # nothing was sent; the reason may quote the token
            raise RemoteError(0, "bad_settings", f"{URL_ENV} or {TOKEN_ENV} is mistyped: "
                                                 "it cannot be an address or a token") from None
        except (OSError, http.client.HTTPException) as exc:
            raise RemoteUnavailable(f"session service unreachable at {self.url}: {exc}") from None
        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError:  # a web page
            payload = None
        payload = payload if isinstance(payload, dict) else {}
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        if status >= 500:  # a web server in front of a stopped service, or a service without its database
            raise RemoteUnavailable(f"session service unreachable at {self.url}: {error.get('message') or f'HTTP {status}'}")
        if status >= 300:
            raise codec.decode_error(status, error or {
                "code": f"http_{status}", "message": f"{self.url} does not answer like a session service"})
        if payload.get("ok") is not True:  # another site, or what stands in for this one while it is away
            raise RemoteUnavailable(f"{self.url} answers, but not like a session service")
        return payload

    # -- store-shaped surface -----------------------------------------------

    def __getattr__(self, name: str) -> Any:
        if name in codec.OPERATIONS and name not in codec.SERVICE_ONLY:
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


def checkpoint_event(predecessor: Optional[str]) -> dict[str, Any]:
    return {"event_id": str(uuid.uuid4()), "occurred_at": datetime.now(timezone.utc).isoformat(),
            "check_previous": True, "expected_checkpoint_id": predecessor}


def checkpoint_receipt(row: Optional[dict[str, Any]], event_id: str) -> dict[str, Any]:
    event = ((row or {}).get("payload") or {}).get("checkpoint_event", {})
    if event.get("event_id") != event_id or type(event.get("historical")) is not bool:
        raise CheckpointCompatibilityError("The service did not confirm the stored checkpoint event.")
    return event


class Spool:
    """A local journal bound to its original service, session and observed head."""

    def __init__(self, directory: Optional[Path] = None):
        self.directory = directory or default_spool_dir()

    @staticmethod
    def _write(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".pending-", delete=False) as output:
                temp = Path(output.name)
                json.dump(payload, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
            # Replace only after the file is closed: Windows refuses to rename an open file (WinError 32).
            os.replace(temp, path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def _head_path(self, destination: str, identity: dict[str, Any]) -> Path:
        key = hashlib.sha256(json.dumps([destination, identity], sort_keys=True).encode()).hexdigest()
        return self.directory / "heads" / f"{key}.json"

    def remember(self, destination: str, identity: dict[str, Any], session: Any,
                 checkpoint_id: Optional[str]) -> None:
        self._write(self._head_path(destination, identity), {
            "session_id": session.session_id, "checkpoint_id": checkpoint_id,
            "workspace_key": session.workspace_key, "lane": session.lane,
        })

    def observed(self, destination: str, identity: dict[str, Any]) -> dict[str, Any]:
        try:
            return json.loads(self._head_path(destination, identity).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def add(self, entry: dict[str, Any]) -> Path:
        payload = dict(entry, checkpoint=codec.encode_args(entry["checkpoint"]))
        now = datetime.now(timezone.utc)
        payload.setdefault("spooled_at", now.isoformat())
        path = self.directory / f"{now:%Y%m%dT%H%M%S%f}-{uuid.uuid4().hex}.json"
        self._write(path, payload)
        return path

    def entries(self) -> list[Path]:
        return sorted(self.directory.glob("*.json"))

    def deliver(self, path: Path, remote: RemoteStore) -> dict[str, Any]:
        entry = json.loads(path.read_text(encoding="utf-8"))
        args = entry["checkpoint"]
        target = entry.get("target") or {}
        identity = entry["identity"]
        if (not entry.get("destination") or not target.get("session_id") or not args.get("event_id")
                or args.get("check_previous") is not True or "expected_checkpoint_id" not in args):
            return {"spooled": str(path), "status": "needs_review",
                    "reason": "No verified original session or predecessor. Review the entry before reauthoring."}
        if entry["destination"] != remote.destination:
            return {"spooled": str(path), "status": "needs_review",
                    "reason": "The configured session service differs from the original destination."}
        remote.require_checkpoint_events(identity["agent_id"])
        session_id = target["session_id"]
        session = remote.get_session(session_id)
        expected = (identity["agent_id"], identity["operator_id"], target["workspace_key"], target["lane"])
        actual = (session.agent_id, session.operator_id, session.workspace_key, session.lane) if session else None
        if actual != expected:
            return {"spooled": str(path), "status": "needs_review",
                    "reason": "The original session or its identity changed."}

        checkpoint_id = remote.checkpoint(session_id, **codec.decode_args(args))
        if checkpoint_id != args["event_id"]:
            raise CheckpointCompatibilityError("The service returned an unexpected checkpoint ID.")
        event = checkpoint_receipt(remote.get_checkpoint(session_id, checkpoint_id), checkpoint_id)
        observed = self.observed(remote.destination, identity)
        if not event["historical"] and (
            not observed or (observed.get("session_id") == session_id
                             and observed.get("checkpoint_id") == args["expected_checkpoint_id"])
        ):
            self.remember(remote.destination, identity, session, checkpoint_id)
        path.unlink(missing_ok=True)
        return {"spooled_at": entry["spooled_at"], "session_id": session_id, "checkpoint_id": checkpoint_id,
                "status": "history_conflict" if event["historical"] else "saved",
                "observed_checkpoint_id": event.get("observed_checkpoint_id")}

    def flush(self, remote: RemoteStore) -> list[dict[str, Any]]:
        """Preserve entries that lack an observation, and stop on service or authority errors."""
        pending = [(path, json.loads(path.read_text(encoding="utf-8"))["checkpoint"])
                   for path in self.entries()]
        ordered = []
        while pending:
            ids = {body.get("event_id") for _, body in pending} - {None}
            ready = [(path, body) for path, body in pending if body.get("expected_checkpoint_id") not in ids]
            if not ready:
                raise CheckpointCompatibilityError("The spool contains a cycle of checkpoint predecessors.")
            paths = {path for path, _ in ready}
            ordered.extend(path for path, _ in ready)
            pending = [(path, body) for path, body in pending if path not in paths]
        return [self.deliver(path, remote) for path in ordered]

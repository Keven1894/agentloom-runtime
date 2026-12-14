"""Wire format shared by the session service and its remote client.

The CLI talks to the store as ``store.<operation>(**kwargs)``. In remote mode
the same call is sent as ``{"op": name, "args": {...}}`` and the result comes
back as JSON. This module is the single place that knows how each operation's
arguments and results cross that boundary, so the client and the service cannot
drift apart.

Only operations listed in :data:`OPERATIONS` can be called remotely. Anything
else is refused by both sides, which keeps the remote surface explicit.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from agentloom_runtime.session.identity import HostContext
from agentloom_runtime.session.index import ArchiveHit
from agentloom_runtime.session.store import (
    LanesUnavailableError,
    ResumePack,
    SessionInUseError,
    SessionOpenError,
    SessionRecord,
    TranscriptRecord,
)
from agentloom_runtime.session.transcript import TranscriptDocument

# --------------------------------------------------------------------------
# result kinds
# --------------------------------------------------------------------------


def _session(value: Optional[dict[str, Any]]) -> Optional[SessionRecord]:
    return SessionRecord(**value) if value else None


def _pack(value: Optional[dict[str, Any]]) -> Optional[ResumePack]:
    if not value:
        return None
    return ResumePack(
        session=SessionRecord(**value["session"]),
        checkpoint=value.get("checkpoint"),
        live_hosts=list(value.get("live_hosts") or []),
        other_lanes=list(value.get("other_lanes") or []),
    )


def _transcript_record(value: Optional[dict[str, Any]]) -> Optional[TranscriptRecord]:
    return TranscriptRecord(**value) if value else None


def _archive_hit(value: dict[str, Any]) -> ArchiveHit:
    data = dict(value)
    data.pop("seq", None)  # derived property, not a field
    return ArchiveHit(**data)


# kind -> (encode on the service, decode on the client)
_RESULT_KINDS: dict[str, tuple[Callable[[Any], Any], Callable[[Any], Any]]] = {
    "plain": (lambda v: v, lambda v: v),
    "session_opt": (
        lambda v: v.to_dict() if v is not None else None,
        _session,
    ),
    "session_list": (
        lambda v: [s.to_dict() for s in v],
        lambda v: [SessionRecord(**s) for s in v],
    ),
    "session_pair": (
        lambda v: [v[0].to_dict(), bool(v[1])],
        lambda v: (SessionRecord(**v[0]), bool(v[1])),
    ),
    "pack_opt": (
        lambda v: v.to_dict() if v is not None else None,
        _pack,
    ),
    "pair": (lambda v: [v[0], v[1]], lambda v: (v[0], v[1])),
    "transcript_record_opt": (
        lambda v: v.to_dict() if v is not None else None,
        _transcript_record,
    ),
    "transcript_record_list": (
        lambda v: [r.to_dict() for r in v],
        lambda v: [TranscriptRecord(**r) for r in v],
    ),
    "transcript_doc_opt": (
        lambda v: v.to_dict() if v is not None else None,
        lambda v: TranscriptDocument.from_dict(v) if v else None,
    ),
    "archive_hits": (
        lambda v: [h.to_dict() | {"content": h.content} for h in v],
        lambda v: [_archive_hit(h) for h in v],
    ),
}

# --------------------------------------------------------------------------
# the remote surface
# --------------------------------------------------------------------------

#: operation -> result kind. The service decides who may call each one.
OPERATIONS: dict[str, str] = {
    # identity-bearing
    "open_session": "session_pair",
    "resume": "pack_opt",
    "search_sessions": "session_list",
    # one session
    "get_session": "session_opt",
    "checkpoint": "plain",
    "checkpoint_capabilities": "plain",
    "get_checkpoint": "plain",
    "list_checkpoints": "plain",
    "hours_since_last_checkpoint": "plain",
    "list_decisions": "plain",
    "set_session_title": "session_opt",
    "park_session": "plain",
    "close_session": "plain",
    "get_session_lineage": "plain",
    "live_hosts": "plain",
    # workspace
    "resolve_workspace_key": "plain",
    "list_workspace_aliases": "plain",
    "add_workspace_alias": "plain",
    "get_workspace_session_tree": "plain",
    # transcripts and archive
    "store_transcript": "pair",
    "archive_transcript": "plain",
    "get_transcript_search_state": "plain",
    "count_transcripts": "plain",
    "list_transcripts": "transcript_record_list",
    "get_transcript_record": "transcript_record_opt",
    "load_transcript": "transcript_doc_opt",
    "search_archive": "archive_hits",
    # maintenance
    "index_pending_transcripts": "plain",
    "index_workspace": "plain",
    "compact_embeddings": "plain",
    "backfill_content_cjk": "plain",
}
SERVICE_ONLY = frozenset({"checkpoint_capabilities"})


def encode_args(args: dict[str, Any]) -> dict[str, Any]:
    """Client side: make call arguments JSON-safe."""
    out: dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, HostContext):
            out[key] = {"__host__": {
                "host_hint": value.host_hint,
                "ide_hint": value.ide_hint,
                "workspace_path_hint": value.workspace_path_hint,
            }}
        elif isinstance(value, TranscriptDocument):
            out[key] = {"__transcript__": value.to_dict()}
        elif callable(value):
            # Functions cannot cross the wire; the service uses its own.
            continue
        else:
            out[key] = value
    return out


def decode_args(args: dict[str, Any]) -> dict[str, Any]:
    """Service side: rebuild typed arguments."""
    out: dict[str, Any] = {}
    for key, value in (args or {}).items():
        if isinstance(value, dict) and "__host__" in value:
            out[key] = HostContext(**value["__host__"])
        elif isinstance(value, dict) and "__transcript__" in value:
            out[key] = TranscriptDocument.from_dict(value["__transcript__"])
        else:
            out[key] = value
    return out


def encode_result(op: str, value: Any) -> Any:
    return _RESULT_KINDS[OPERATIONS[op]][0](value)


def decode_result(op: str, value: Any) -> Any:
    return _RESULT_KINDS[OPERATIONS[op]][1](value)


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class RemoteError(RuntimeError):
    """The service answered with an error the client has no richer type for."""

    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(f"{code}: {message}" if message and message != code else code)


class RemoteAuthError(RemoteError):
    """401 or 403: the token is missing, invalid, expired, revoked, or out of scope."""


class RemoteUnavailable(RuntimeError):
    """The service could not be reached. Session memory is advisory, so callers
    should warn and carry on (or spool a checkpoint), never block the work."""


class CheckpointCompatibilityError(RuntimeError):
    """A guarded write or replay cannot establish compatible behavior."""


def encode_error(exc: BaseException) -> dict[str, Any]:
    """Service side: carry store errors the CLI already knows how to explain."""
    payload: dict[str, Any] = {"code": type(exc).__name__, "message": str(exc)}
    if isinstance(exc, SessionInUseError):
        payload["session_id"] = exc.session_id
        payload["hosts"] = exc.hosts
    return payload


def decode_error(status: int, payload: dict[str, Any]) -> BaseException:
    """Client side: re-raise as the same exception type the local store raises."""
    code = str(payload.get("code") or "error")
    message = str(payload.get("message") or "")
    if code == "SessionInUseError":
        return SessionInUseError(str(payload.get("session_id")), list(payload.get("hosts") or []))
    if code == "LanesUnavailableError":
        return LanesUnavailableError(message)
    if code == "SessionOpenError":
        return SessionOpenError(message)
    if code == "ValueError":
        return ValueError(message)
    if status in (401, 403):
        return RemoteAuthError(status, code, message)
    return RemoteError(status, code, message)

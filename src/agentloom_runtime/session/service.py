"""Session service: remote access to session memory without database credentials.

Remote clients send ``{"op": ..., "args": {...}}`` with a personal token. The
service is the only process that holds database credentials. For every call:

1. **Authenticate**: the token resolves to a :class:`Principal`. The agent is
   taken from the token, never from the request.
2. **Authorize**: the operation's policy (:data:`POLICY`) decides what the
   principal may touch. Agents act only on their own sessions; admin acts on
   any session and may run maintenance. With ``private_sessions`` admin runs
   maintenance only and otherwise acts as its own agent.
3. **Execute** through the ordinary store functions.
4. **Audit** the call.

Failure direction follows recoverability. Authentication and authorization fail
closed (401/403). The audit trail is a record, not a gate.

Run with ``agentloom-session-service``. It binds to 127.0.0.1 by default; put a
TLS-terminating reverse proxy in front of it before exposing it on a network.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from typing import Any, Callable, Collection, Optional

from agentloom_runtime.db.dialect import out_of_order
from agentloom_runtime.session import codec
from agentloom_runtime.session.identity import DEFAULT_LANE, device_lane_name
from agentloom_runtime.session.tokens import (
    AuditSink,
    Principal,
    TokenStore,
    verify,
)

SERVICE_VERSION = "2"
MAX_BODY_BYTES = 32 * 1024 * 1024  # a redacted transcript can be large

# --------------------------------------------------------------------------
# policy
# --------------------------------------------------------------------------

#: How each remote operation is authorized for a non-admin agent.
#:
#: identity  - the agent is forced to the token's agent
#: session   - argument ``session_id`` must name one of the agent's sessions
#: workspace - read-only workspace lookups; results filtered to the agent
#: upload    - write a transcript as the token's agent, into its own session
#: archive   - read the archive filtered to the token's agent
#: archive_record - one transcript record; must belong to the token's agent
#: admin     - maintenance; admin only
POLICY: dict[str, str] = {
    "open_session": "identity",
    "resume": "identity",
    "search_sessions": "identity",
    "get_session": "session",
    "checkpoint": "session",
    "checkpoint_capabilities": "identity",
    "get_checkpoint": "session",
    "list_checkpoints": "session",
    "hours_since_last_checkpoint": "session",
    "list_decisions": "session",
    "set_session_title": "session",
    "park_session": "session",
    "close_session": "session",
    "get_session_lineage": "session",
    "live_hosts": "session",
    "resolve_workspace_key": "workspace",
    "list_workspace_aliases": "workspace",
    "get_workspace_session_tree": "workspace",
    "store_transcript": "upload",
    "archive_transcript": "upload",
    "get_transcript_search_state": "archive_record",
    "count_transcripts": "archive",
    "list_transcripts": "archive",
    "get_transcript_record": "archive_record",
    "load_transcript": "archive",
    "search_archive": "archive",
    "add_workspace_alias": "admin",
    "index_workspace": "admin",
    "index_pending_transcripts": "admin",
    "compact_embeddings": "admin",
    "backfill_content_cjk": "admin",
}

assert set(POLICY) == set(codec.OPERATIONS), "every remote operation needs a policy"

#: Operations whose rows carry the id of the token that wrote them (``source_token_id``). The service
#: fills it from the authenticated principal; a value a client sends is dropped for every operation.
STAMPED_OPERATIONS = frozenset({"checkpoint", "store_transcript", "archive_transcript"})


class Denied(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        self.status = status
        self.code = code
        super().__init__(message or code)


class SessionService:
    """Authentication, authorization, execution and audit, independent of HTTP."""

    def __init__(
        self,
        tokens: TokenStore,
        audit: AuditSink,
        store: Optional[ModuleType] = None,
        embed_query: Optional[Callable[..., Optional[list[float]]]] = None,
        *,
        guarded_agents: Collection[str] = frozenset(),
        device_lane_agents: Collection[str] = frozenset(),
        device_resolver: Optional[Callable[[Principal], Optional[str]]] = None,
        private_sessions: bool = False,
    ):
        if store is None:
            from agentloom_runtime.session import store as default_store

            store = default_store
        self.tokens = tokens
        self.audit = audit
        self.store = store
        self._embed_query = embed_query
        self.guarded_agents = frozenset(agent.casefold() for agent in guarded_agents)
        self.device_lane_agents = frozenset(agent.casefold() for agent in device_lane_agents)
        self._device_resolver = device_resolver
        self.private_sessions = private_sessions

    def _guarded(self, agent: str) -> bool:
        return "*" in self.guarded_agents or agent.casefold() in self.guarded_agents

    def _uses_device_lanes(self, agent: str) -> bool:
        return "*" in self.device_lane_agents or agent.casefold() in self.device_lane_agents

    def _resolve_device_id(self, principal: Principal) -> Optional[str]:
        raw = self._device_resolver(principal) if self._device_resolver is not None else principal.device_id
        if not raw:
            return None
        try:
            return device_lane_name(raw)[len("dev/"):]
        except ValueError:
            return None

    def _resolve_default_lane(self, principal: Principal, agent_id: str) -> str:
        if not self._uses_device_lanes(agent_id):
            return DEFAULT_LANE
        device_id = self._resolve_device_id(principal)
        if not device_id:
            raise Denied(
                HTTPStatus.BAD_REQUEST,
                "device_identity_required",
                "This agent uses device default lanes and requires a verified device identity when lane is omitted. "
                "Pass an explicit lane or use a device-bound token.",
            )
        return device_lane_name(device_id)

    def _checkpoint_capabilities(self, agent_id: str, principal: Optional[Principal] = None) -> dict[str, Any]:
        try:
            ready = self.store.checkpoint_storage_ready() is True
        except Exception as exc:  # The capability endpoint must not disclose database connection details.
            if out_of_order(exc):
                raise
            ready = False
        uses_device = self._uses_device_lanes(agent_id)
        out: dict[str, Any] = {
            "agent_id": agent_id,
            "service": True,
            "storage": ready,
            "enabled": True,
            "required": self._guarded(agent_id),
            "protocol": 2,
            "default_lane_policy": "device" if uses_device else "shared",
        }
        # Only report a concrete default lane for the caller's own agent; never disclose
        # another agent's device mapping to a partner or cross-agent admin query.
        if principal is not None and principal.agent_id.casefold() == agent_id.casefold():
            if uses_device:
                did = self._resolve_device_id(principal)
                out["device_resolved"] = did is not None
                out["default_lane"] = device_lane_name(did) if did else None
            else:
                out["default_lane"] = DEFAULT_LANE
        return out

    def embed(self, query: str, model: Optional[str]) -> Optional[list[float]]:
        """Query embedding on the service, so clients need no embedding key.

        Advisory: any failure returns None and the search runs lexically.
        """
        try:
            if self._embed_query is None:
                from agentloom_runtime.memory.embedding_provider import embed_query

                self._embed_query = embed_query
            return self._embed_query(query, model=model)
        except Exception as exc:  # noqa: BLE001
            print(f"warning: service-side query embedding failed: {exc}", file=sys.stderr)
            return None

    # -- entry point -------------------------------------------------------

    def handle(self, token: Optional[str], op: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        started = time.perf_counter()
        principal: Optional[Principal] = None
        session_id = (args or {}).get("session_id")
        detail = ""
        try:
            principal, reason = verify(self.tokens, token or "")
            if principal is None:
                raise Denied(HTTPStatus.UNAUTHORIZED, "invalid_token", reason)
            if op not in POLICY:
                raise Denied(HTTPStatus.BAD_REQUEST, "unknown_operation", op)
            call_args = codec.decode_args(args or {})
            call_args.pop("source_token_id", None)  # provenance is the server's to decide, never the client's
            if op in STAMPED_OPERATIONS:
                call_args["source_token_id"] = principal.token_id
            fn = self._authorize(principal, op, call_args)
            if op == "checkpoint":
                # Strict policy belongs to the target session, even for an admin caller.
                owner = self._owner(session_id) if self._acts_for_any(principal, op) else principal.agent_id
                if owner and self._guarded(owner) and (
                    call_args.get("check_previous") is not True or not call_args.get("event_id")
                    or not call_args.get("occurred_at") or "expected_checkpoint_id" not in call_args
                ):
                    raise Denied(HTTPStatus.BAD_REQUEST, "checkpoint_protocol_required",
                                 "This agent requires an event ID, original time and observed predecessor.")
            value = fn(**call_args)
            value = self._filter(principal, op, value)
            body = {"ok": True, "result": codec.encode_result(op, value)}
            status = HTTPStatus.OK
        except Denied as exc:
            # A rejected token gets no reason (expired? revoked? unknown?), so a
            # caller cannot probe the token table. The audit trail keeps it.
            message = "" if exc.status == HTTPStatus.UNAUTHORIZED else str(exc)
            status, body = exc.status, {"ok": False, "error": {"code": exc.code, "message": message}}
            detail = f"{exc.code}:{exc}"
        except TypeError as exc:
            status, body = HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "bad_arguments", "message": str(exc)}}
            detail = "bad_arguments"
        except Exception as exc:  # noqa: BLE001 - store errors travel to the client typed
            if out_of_order(exc):  # the caller keeps its checkpoint and tries again; the reason is for who runs this
                # Nothing of the request: nobody may have checked the token yet.
                print(f"error: the database is out of order: {exc}", file=sys.stderr, flush=True)
                status, body = HTTPStatus.SERVICE_UNAVAILABLE, {
                    "ok": False, "error": {"code": "unavailable", "message": "the service cannot use its database"}}
            else:
                status, body = HTTPStatus.CONFLICT, {"ok": False, "error": codec.encode_error(exc)}
            detail = type(exc).__name__
        self.audit.record(
            {
                "token_id": principal.token_id if principal else None,
                "agent_id": principal.agent_id if principal else None,
                "op": op,
                "status": int(status),
                "session_id": session_id,
                "detail": detail,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
        )
        return int(status), body

    # -- authorization -----------------------------------------------------

    def _acts_for_any(self, principal: Principal, op: str) -> bool:
        """Admin, unless sessions are private: then only for maintenance, which returns no conversation."""
        return principal.is_admin and (not self.private_sessions or POLICY[op] == "admin")

    def _owner(self, session_id: Optional[str]) -> Optional[str]:
        if not session_id:
            return None
        record = self.store.get_session(session_id)
        return record.agent_id if record else None

    def _require_own_session(self, principal: Principal, session_id: Optional[str]) -> None:
        if not session_id:
            raise Denied(HTTPStatus.BAD_REQUEST, "missing_session_id")
        owner = self._owner(session_id)
        # An unknown id and someone else's id get the same answer, so the
        # service does not confirm that another agent's session exists.
        if owner is None or owner != principal.agent_id:
            raise Denied(HTTPStatus.FORBIDDEN, "not_your_session")

    def _authorize(self, principal: Principal, op: str, args: dict[str, Any]) -> Callable[..., Any]:
        if op == "checkpoint_capabilities":
            if not self._acts_for_any(principal, op) or not args.get("agent_id"):
                args["agent_id"] = principal.agent_id
            args["principal"] = principal
            return self._checkpoint_capabilities
        fn = getattr(self.store, op)
        if op == "search_archive":
            # Transport-only flag: the client skipped local embedding.
            if args.pop("server_embed", False) and not args.get("query_vec"):
                args["query_vec"] = self.embed(str(args.get("query") or ""), args.get("model"))
        if op in ("open_session", "resume"):
            target_agent = (args.get("agent_id") if self._acts_for_any(principal, op) and args.get("agent_id")
                            else principal.agent_id)
            lane_val = args.get("lane")
            if lane_val is None or (isinstance(lane_val, str) and not lane_val.strip()):
                args["lane"] = self._resolve_default_lane(principal, target_agent)
        if self._acts_for_any(principal, op):
            return fn
        kind = POLICY[op]
        if kind == "identity":
            args["agent_id"] = principal.agent_id
            for key in ("parent_session_id",):
                if args.get(key):
                    self._require_own_session(principal, args[key])
            return fn
        if kind == "session":
            self._require_own_session(principal, args.get("session_id"))
            return fn
        if kind == "workspace":
            return fn
        if kind == "upload":
            args["agent_id"] = principal.agent_id
            if args.get("session_id"):
                self._require_own_session(principal, args["session_id"])
            return fn
        if kind == "archive":
            args["agent_id"] = principal.agent_id
            return fn
        if kind == "archive_record":
            record = self.store.get_transcript_record(args.get("transcript_id"))
            if record is None or record.agent_id != principal.agent_id:
                raise Denied(HTTPStatus.FORBIDDEN, "not_your_transcript")
            return fn
        raise Denied(HTTPStatus.FORBIDDEN, "admin_only", op)

    def _filter(self, principal: Principal, op: str, value: Any) -> Any:
        """Trim results that can mention other agents' sessions."""
        if self._acts_for_any(principal, op):
            return value
        if op == "get_workspace_session_tree":
            return _prune_tree(value, principal.agent_id)
        if op == "get_session_lineage" and isinstance(value, dict):
            value = dict(value)
            value["children"] = [c for c in value.get("children") or [] if c.get("agent_id") == principal.agent_id]
            value["ancestors"] = [a for a in value.get("ancestors") or [] if a.get("agent_id") == principal.agent_id]
        return value


def _prune_tree(nodes: Any, agent_id: str) -> Any:
    if not isinstance(nodes, list):
        return nodes
    kept = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        session = node.get("session") if isinstance(node.get("session"), dict) else node
        if session.get("agent_id") != agent_id:
            continue
        node = dict(node)
        if isinstance(node.get("children"), list):
            node["children"] = _prune_tree(node["children"], agent_id)
        kept.append(node)
    return kept


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def make_handler(service: SessionService) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"agentloom-session-service/{SERVICE_VERSION}"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            return

        def _send(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/v1/health":
                self._send(200, {"ok": True, "service": "agentloom-session", "version": SERVICE_VERSION})
            else:
                self._send(404, {"ok": False, "error": {"code": "not_found"}})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != "/v1/call":
                self._send(404, {"ok": False, "error": {"code": "not_found"}})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send(413 if length > MAX_BODY_BYTES else 400, {"ok": False, "error": {"code": "bad_body"}})
                return
            try:
                request = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send(400, {"ok": False, "error": {"code": "bad_json"}})
                return
            auth = self.headers.get("Authorization") or ""
            token = auth[7:].strip() if auth.lower().startswith("bearer ") else None
            status, body = service.handle(token, str(request.get("op") or ""), request.get("args") or {})
            self._send(status, body)

    return Handler


def serve(service: SessionService, host: str = "127.0.0.1", port: int = 8791) -> ThreadingHTTPServer:
    """Create (but do not start) the HTTP server."""
    return ThreadingHTTPServer((host, port), make_handler(service))


def main(argv: Optional[list[str]] = None) -> int:
    from agentloom_runtime.config import load_env
    from agentloom_runtime.session.tokens import DbAuditSink, DbTokenStore

    parser = argparse.ArgumentParser(prog="agentloom-session-service", description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8791)
    parser.add_argument("--guarded-agent", action="append", default=[],
                        help="require guarded checkpoints for this agent (repeatable, '*' for all)")
    parser.add_argument("--device-lane-agent", action="append", default=[],
                        help="resolve an omitted lane to the device's own lane, dev/<device-id>, for this agent "
                             "(repeatable, '*' for all)")
    parser.add_argument("--private-sessions", action="store_true",
                        help="an admin token runs maintenance but cannot read or change another agent's sessions")
    args = parser.parse_args(argv)
    load_env()
    from agentloom_runtime.db import get_database_settings

    if get_database_settings().driver != "mysql":
        print("agentloom-session-service needs MySQL: it serves many hosts, and the local "
              "SQLite store is single-user. Set AGENTLOOM_DB_* (or DATABASE_URL=mysql://...).",
              file=sys.stderr)
        return 2
    service = SessionService(DbTokenStore(), DbAuditSink(), guarded_agents=frozenset(args.guarded_agent),
                             device_lane_agents=frozenset(args.device_lane_agent),
                             private_sessions=args.private_sessions)
    server = serve(service, args.host, args.port)
    print(f"agentloom-session-service listening on http://{args.host}:{args.port}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

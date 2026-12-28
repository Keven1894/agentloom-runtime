"""MCP over HTTP with authenticated callers: the service shell (G4).

``ToolService`` answers JSON-RPC 2.0 MCP calls (``initialize``, ``ping``,
``tools/list``, ``tools/call``) for a set of ``Tool``s under a ``ServicePolicy``:

1. the token comes from ``Authorization: Bearer <token>``, or, if
   ``argument_token`` is set, from that tool argument (for clients that already
   send a token as an argument); the argument is removed before the tool runs;
2. ``auth.authenticate`` turns it into a ``Principal`` (no token: anonymous);
3. a token that does not verify gets HTTP 401 in enforce mode, with no reason. In
   observe mode the call continues as anonymous and the refusal is audited;
4. ``ServicePolicy.authorize`` decides; a refusal is an MCP tool error
   (``isError``), which the calling model can read;
5. the tool runs as ``handler(arguments, principal)``.

``serve`` binds an HTTP server (``GET /health`` unauthenticated, ``POST /mcp``); the
``agentloom-server`` console script serves the tools a module exports. Bind it to
127.0.0.1 and put TLS in front, as for the session service: a bearer token must
not cross a network in clear text.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import traceback
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterable, Optional

from agentloom_runtime.service.auth import ANONYMOUS, Principal, TokenStore, authenticate
from agentloom_runtime.service.policy import Decision, ServicePolicy, Tool

PROTOCOL_VERSION = "2025-06-18"
#: The address the current HTTP request came from, for tools that limit anonymous callers; "" outside a request.
CLIENT_ADDRESS: ContextVar[str] = ContextVar("agentloom_client_address", default="")
MAX_BODY = 4 * 1024 * 1024
MAX_BODY_KNOWN_CALLER = 32 * 1024 * 1024  # ``kg/sync`` sends everything an instance knows in one request


class Unauthorized(Exception):
    """An invalid token in enforce mode: HTTP 401, no reason given."""


class ToolService:
    def __init__(self, tools: Iterable[Tool], policy: ServicePolicy, store: Optional[TokenStore],
                 *, name: str = "agentloom-server", version: str = "0", argument_token: Optional[str] = "agent_token",
                 allow_legacy: bool = True):
        self.tools = {t.name: t for t in tools}
        self.policy, self.store = policy, store
        self.name, self.version = name, version
        self.argument_token, self.allow_legacy = argument_token, allow_legacy

    # -- identity ---------------------------------------------------------------------------

    def principal(self, bearer: Optional[str], arguments: dict, tool_name: str) -> Principal:
        token = bearer
        if self.argument_token and self.argument_token in arguments:
            presented = arguments.pop(self.argument_token)
            token = token or presented
        if not token:
            return ANONYMOUS
        if self.store is None:
            principal, reason = None, "no token store"
        else:
            principal, reason = authenticate(self.store, token, self.policy.audience, allow_legacy=self.allow_legacy)
        if principal is not None:
            return principal
        refused = Decision(False, self.policy.mode == "observe", "invalid_token", f"token refused: {reason}")
        self.policy.record(ANONYMOUS, tool_name, None, refused)
        if self.policy.mode == "enforce":
            raise Unauthorized()
        return ANONYMOUS

    def max_body(self, length: int, bearer: Optional[str]) -> int:
        """How large a request may be. A large one is read only from a caller with a valid token in the header."""
        if length <= MAX_BODY or not bearer or self.store is None:
            return MAX_BODY
        principal, _ = authenticate(self.store, bearer, self.policy.audience, allow_legacy=self.allow_legacy)
        return MAX_BODY if principal is None else MAX_BODY_KNOWN_CALLER

    # -- MCP ----------------------------------------------------------------------------------

    def tools_list(self) -> dict:
        out = []
        for tool in self.tools.values():
            out.append({
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema or {"type": "object"},
                "annotations": {"readOnlyHint": tool.effect == "read", "openWorldHint": tool.effect == "external"},
            })
        return {"tools": out}

    def call_tool(self, params: dict, bearer: Optional[str]) -> dict:
        name = params.get("name")
        arguments = dict(params.get("arguments") or {})
        tool = self.tools.get(name)
        if tool is None:
            raise _RpcError(-32602, f"unknown tool {name!r}")
        principal = self.principal(bearer, arguments, name)
        decision = self.policy.authorize(principal, tool)
        if not decision.allowed:
            return _tool_error(f"PermissionDenied ({decision.code}): {decision.reason}")
        try:
            result = tool.handler(arguments, principal)
        except Exception as exc:  # noqa: BLE001 - a tool failure is a tool error, not a server error
            return _tool_error(f"{type(exc).__name__}: {exc}")
        return {"content": [{"type": "text", "text": json.dumps(result, default=str, ensure_ascii=False)}],
                "isError": False}

    def handle(self, request: dict, bearer: Optional[str]) -> Optional[dict]:
        """One JSON-RPC request. Returns the response, or None for a notification."""
        rid = request.get("id")
        method = request.get("method")
        try:
            if method == "initialize":
                result = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                          "serverInfo": {"name": self.name, "version": self.version}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = self.tools_list()
            elif method == "tools/call":
                result = self.call_tool(request.get("params") or {}, bearer)
            elif rid is None:
                return None
            else:
                raise _RpcError(-32601, f"method not found: {method}")
        except _RpcError as exc:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": exc.code, "message": exc.message}}
        if rid is None:
            return None
        return {"jsonrpc": "2.0", "id": rid, "result": result}


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _tool_error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


# --- HTTP --------------------------------------------------------------------------------------


def client_address(peer: str, forwarded: Optional[str]) -> str:
    """The caller's address. The last ``X-Forwarded-For`` entry is believed only from a proxy on this machine:
    it is the one that proxy added; a caller can write the earlier ones itself."""
    if peer in ("127.0.0.1", "::1") and forwarded:
        return forwarded.split(",")[-1].strip()
    return peer


def make_handler(service: ToolService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "agentloom-server"

        def log_message(self, fmt, *args):  # keep tokens and bodies out of the console log
            return

        def _send(self, status: int, payload: Optional[dict], headers: Optional[dict] = None) -> None:
            body = json.dumps(payload).encode("utf-8") if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path.rstrip("/") == "/health":
                self._send(200, {"ok": True, "service": service.name, "mode": service.policy.mode})
            else:
                self._send(404, {"ok": False})

        def do_POST(self):  # noqa: N802
            if self.path.rstrip("/") != "/mcp":
                self._send(404, {"ok": False})
                return
            length = int(self.headers.get("Content-Length") or 0)
            auth = self.headers.get("Authorization") or ""
            bearer = auth[7:].strip() if auth[:7].lower() == "bearer " else None
            if length <= 0 or length > service.max_body(length, bearer):
                self._send(413 if length > 0 else 400, {"jsonrpc": "2.0", "id": None,
                                                        "error": {"code": -32600, "message": "bad body"}})
                return
            try:
                request = json.loads(self.rfile.read(length).decode("utf-8"))
            except ValueError:
                self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                return
            CLIENT_ADDRESS.set(client_address(self.client_address[0], self.headers.get("X-Forwarded-For")))
            try:
                response = service.handle(request, bearer)
            except Unauthorized:
                self._send(401, {"jsonrpc": "2.0", "id": request.get("id"),
                                 "error": {"code": -32001, "message": "unauthorized"}},
                           {"WWW-Authenticate": 'Bearer realm="agentloom"'})
                return
            except Exception:  # noqa: BLE001
                traceback.print_exc(file=sys.stderr)
                self._send(500, {"jsonrpc": "2.0", "id": request.get("id"),
                                 "error": {"code": -32603, "message": "internal error"}})
                return
            if response is None:
                self._send(202, None)
            else:
                self._send(200, response)

    return Handler


def serve(service: ToolService, host: str = "127.0.0.1", port: int = 8790) -> ThreadingHTTPServer:
    """Create (not start) the HTTP server; call ``serve_forever()`` on the result."""
    return ThreadingHTTPServer((host, port), make_handler(service))


def _load_tools(spec: str) -> list[Tool]:
    module_name, _, attr = spec.partition(":")
    value = getattr(importlib.import_module(module_name), attr or "TOOLS")
    tools = value() if callable(value) else value
    return list(tools)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="agentloom-server", description=__doc__.split("\n\n")[0])
    ap.add_argument("--tools", required=True, help="module:attribute holding a list of Tool (or a function returning one)")
    ap.add_argument("--audience", required=True, help="the name tokens must be issued for")
    ap.add_argument("--mode", choices=("observe", "enforce"), default="observe")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--name", default="agentloom-server")
    args = ap.parse_args(argv)

    from agentloom_runtime.service.auth import DbAuditSink, DbTokenStore

    service = ToolService(_load_tools(args.tools),
                          ServicePolicy(mode=args.mode, audit=DbAuditSink(), audience=args.audience),
                          DbTokenStore(), name=args.name)
    server = serve(service, args.host, args.port)
    print(f"{args.name}: {len(service.tools)} tools, audience {args.audience!r}, mode {args.mode}, "
          f"http://{args.host}:{args.port}/mcp", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""A service shell for agents: authenticated callers, tool effects, policy, MCP over HTTP (G4).

* ``auth`` - caller tokens (hashed, with caller class, audience and scopes),
  ``authenticate``, ``rotate``, token and audit stores;
* ``policy`` - ``Tool`` with its effect (``read`` / ``write`` / ``external``),
  ``CallerRule`` per caller class, ``ServicePolicy`` with observe and enforce modes
  and the master/follower effect gate, ``caller_for`` (a retrieval ``Caller``);
* ``mcp_http`` - ``ToolService`` and ``serve``: MCP JSON-RPC over HTTP, and the
  ``agentloom-server`` console script.

A host that keeps its own web framework uses ``auth`` and ``policy`` at its tool
dispatch, and does not need ``mcp_http``.
"""

from agentloom_runtime.service.auth import (
    ANONYMOUS,
    CLASS_ANONYMOUS,
    SCOPE_ADMIN,
    AuditSink,
    DbAuditSink,
    DbTokenStore,
    MemoryAuditSink,
    MemoryTokenStore,
    Principal,
    ServiceToken,
    TokenStore,
    authenticate,
    check_identity,
    rotate,
)
from agentloom_runtime.service.policy import (
    DEFAULT_RULES,
    EFFECTS,
    CallerRule,
    Decision,
    ServicePolicy,
    Tool,
    caller_for,
)

_LAZY = ("ToolService", "Unauthorized", "serve")  # from mcp_http, loaded on first use (see kg.sync)


def __getattr__(name: str):
    if name in _LAZY:
        from agentloom_runtime.service import mcp_http

        return getattr(mcp_http, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ANONYMOUS", "CLASS_ANONYMOUS", "SCOPE_ADMIN", "AuditSink", "DbAuditSink", "DbTokenStore", "MemoryAuditSink",
    "MemoryTokenStore", "Principal", "ServiceToken", "TokenStore", "authenticate", "check_identity", "rotate",
    "ToolService", "Unauthorized", "serve",
    "DEFAULT_RULES", "EFFECTS", "CallerRule", "Decision", "ServicePolicy", "Tool", "caller_for",
]

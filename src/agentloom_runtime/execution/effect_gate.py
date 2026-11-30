"""Effect gating: gate effects, not processes.

Running an agent on several machines is useful (a local dashboard, read-only
inspection, search while developing) and harmless as long as only one copy can
*act*. Work started by a person scales with machines; work started by a clock or
an inbound registration duplicates with them, and some duplicates (a sent email)
cannot be undone. So the constraint is not "only one process may run" but "only
the registered host may produce outbound effects".

This module provides the mechanism. A deployment supplies the coordinates: how
to read its registry, which tools have effects, and what to do when the process
turns out to be a follower.

Resolution order (``RoleResolver.role``):

1. ``force_env`` set to ``follower`` forces follower. There is deliberately no way
   to force master: a master claim comes from the registry, or two hosts could
   each be told they are master.
2. Compare the registry's endpoint for this agent with this host's addresses and
   bind port. Match means master.
3. Anything unresolvable (registry unreachable, no row, no endpoint claimed)
   resolves to follower. An authority fails closed: an outage degrades this
   process to read-only instead of silently authorising a second actor.

The role is resolved once and cached. Re-resolving per call would let a network
partition flip a running process into master mid-flight, which is the split-brain
the registry exists to prevent. Changing the master is a deliberate human
handover, never something a process does to itself.
"""

from __future__ import annotations

import functools
import logging
import os
import socket
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional, TypeVar

logger = logging.getLogger("agentloom_runtime.execution.effect_gate")

MASTER = "master"
FOLLOWER = "follower"

# (host, port) the registry names as this agent's home; (None, None) when nothing is claimed.
Endpoint = tuple[Optional[str], Optional[int]]
Registry = Callable[[str], Endpoint]

F = TypeVar("F", bound=Callable[..., Any])


@dataclass(frozen=True)
class RoleInfo:
    role: str
    reason: str
    registry_host: Optional[str] = None
    registry_port: Optional[int] = None
    local_port: Optional[int] = None

    @property
    def is_master(self) -> bool:
        return self.role == MASTER

    @property
    def is_follower(self) -> bool:
        return self.role == FOLLOWER

    def as_dict(self) -> dict:
        return {
            "role": self.role,
            "reason": self.reason,
            "registry_endpoint": (f"{self.registry_host}:{self.registry_port}"
                                  if self.registry_host else None),
            "local_port": self.local_port,
        }


def local_addresses(extra_env: Optional[str] = None) -> set[str]:
    """Every address this host could legitimately be registered under.

    Multi-interface hosts and containers often register an address other than the
    default route, so the comparison uses the whole set.
    """
    addrs: set[str] = {"127.0.0.1", "localhost", "::1"}
    hostname = socket.gethostname()
    addrs.add(hostname)
    for candidate in (hostname, f"{hostname}.local"):
        try:
            for info in socket.getaddrinfo(candidate, None):
                addrs.add(str(info[4][0]))
        except OSError:
            pass
    # The address of the default route. A UDP "connect" only selects a route;
    # nothing is sent. 192.0.2.1 is a documentation address (RFC 5737).
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 1))
            addrs.add(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass
    if extra_env:
        explicit = (os.environ.get(extra_env) or "").strip()
        if explicit:
            addrs.add(explicit)
    return {a for a in addrs if a}


class RoleResolver:
    """Resolve, once, whether this process is the master of record for an agent.

    Args:
        agent_name: the agent identity to look up in the registry.
        registry: ``agent_name -> (host, port)``; may raise if unreachable.
        bind_port: the port this process serves on (``None`` if it serves none).
        force_env: environment variable that may force ``follower`` (never master).
        host_env: environment variable naming an extra local address to accept.
        addresses: override for ``local_addresses`` (tests, containers).
        on_follower: called once with the reason when the process resolves to
            follower, for example to switch off a notification library.
    """

    def __init__(
        self,
        agent_name: str,
        registry: Registry,
        *,
        bind_port: Optional[int] = None,
        force_env: str = "AGENTLOOM_RUNTIME_ROLE",
        host_env: Optional[str] = "AGENTLOOM_HOST_IP",
        addresses: Optional[Callable[[], Iterable[str]]] = None,
        on_follower: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.agent_name = agent_name
        self._registry = registry
        self._bind_port = bind_port
        self._force_env = force_env
        self._host_env = host_env
        self._addresses = addresses
        self._on_follower = on_follower
        self._cached: Optional[RoleInfo] = None

    def role(self) -> RoleInfo:
        if self._cached is None:
            self._cached = self._resolve()
            log = logger.info if self._cached.is_master else logger.warning
            log("[ROLE] %s runs as %s: %s", self.agent_name, self._cached.role.upper(), self._cached.reason)
            if self._cached.is_follower and self._on_follower is not None:
                self._on_follower(self._cached.reason)
        return self._cached

    def is_master(self) -> bool:
        return self.role().is_master

    def is_follower(self) -> bool:
        return self.role().is_follower

    def _resolve(self) -> RoleInfo:
        port = self._bind_port
        forced = (os.environ.get(self._force_env) or "").strip().lower()
        if forced == FOLLOWER:
            return RoleInfo(FOLLOWER, f"forced by {self._force_env}", local_port=port)
        if forced == MASTER:
            logger.warning("[ROLE] %s=master ignored: master is claimed in the registry, "
                           "not by configuration", self._force_env)
        try:
            reg_host, reg_port = self._registry(self.agent_name)
        except Exception as exc:  # any registry failure fails closed
            return RoleInfo(FOLLOWER, f"registry unreachable ({type(exc).__name__}), failing closed",
                            local_port=port)
        if not reg_host:
            return RoleInfo(FOLLOWER, f"no master claimed for agent '{self.agent_name}'; "
                                      "claim it in the registry before starting as master", local_port=port)
        here = set(self._addresses() if self._addresses else local_addresses(self._host_env))
        host_matches = reg_host in here
        port_matches = reg_port is None or reg_port == port
        if host_matches and port_matches:
            return RoleInfo(MASTER, "registry endpoint matches this host", reg_host, reg_port, port)
        if host_matches:
            reason = f"host matches but registry port {reg_port} != bind port {port}"
        else:
            reason = f"registry names another host ({reg_host})"
        return RoleInfo(FOLLOWER, reason, reg_host, reg_port, port)


class FollowerEffectBlocked(RuntimeError):
    """Raised when a follower attempts an outbound effect."""


class EffectGate:
    """Refuse outbound effects on a follower, before any handler runs.

    Two layers, both needed:

    * the **policy layer**: ``check_tool`` at the tool-dispatch boundary gives the
      caller one clear, non-retryable refusal instead of a handler that writes
      some rows and then fails to send;
    * the **transport layer**: ``gated`` / ``block_if_follower`` on the code that
      actually sends (mail, outbound agent calls, auto-replies, scheduled jobs),
      which holds even for internal paths that never crossed the dispatch boundary.

    Args:
        resolver: the process's ``RoleResolver``.
        denied_tools: tool names that have outbound effects (the deployment's list).
    """

    def __init__(self, resolver: RoleResolver, denied_tools: Iterable[str] = ()) -> None:
        self.resolver = resolver
        self.denied_tools = frozenset(denied_tools)

    def describe_block(self, effect: str) -> str:
        info = self.resolver.role()
        where = (f"{info.registry_host}:{info.registry_port}" if info.registry_host
                 else "no host currently claimed")
        return (f"{effect} is disabled on this instance: it is running as a FOLLOWER "
                f"({info.reason}). The master of record is {where}. Perform this action "
                f"there, or hand over the registry claim first.")

    def check_tool(self, tool_name: str) -> Optional[str]:
        """Refusal message if a follower may not run this tool, else ``None``."""
        if tool_name in self.denied_tools and self.resolver.is_follower():
            return self.describe_block(f"Tool '{tool_name}'")
        return None

    def refuse_if_follower(self, effect: str) -> Optional[str]:
        """Non-raising check for call sites whose contract is to return a falsy value."""
        if self.resolver.is_follower():
            message = self.describe_block(effect)
            logger.warning("[ROLE] Blocked: %s", message)
            return message
        return None

    def block_if_follower(self, effect: str) -> None:
        message = self.refuse_if_follower(effect)
        if message:
            raise FollowerEffectBlocked(message)

    def gated(self, effect: str) -> Callable[[F], F]:
        """Decorator: the wrapped function never runs on a follower."""
        def decorate(fn: F) -> F:
            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                self.block_if_follower(effect)
                return fn(*args, **kwargs)
            return wrapper  # type: ignore[return-value]
        return decorate

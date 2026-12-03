"""What a caller may do: tool effects, caller-class rules, observe and enforce (G4).

Every tool declares its **effect**:

* ``read`` - returns data and changes nothing;
* ``write`` - changes the service's own state;
* ``external`` - acts outside the service (sends mail, calls another agent, publishes).

and whether it serves **per-person** data (one person's messages or tasks), and
which **scopes** it needs.

A ``CallerRule`` per caller class says which effects the class may use, whether it
may reach per-person tools, and optionally which tools at all. ``ServicePolicy``
decides each call in this order and records every decision in the audit:

1. the class has a rule (unknown classes are refused);
2. the class's tool allowlist, if it has one;
3. the tool's effect is allowed for the class;
4. per-person tools need a class allowed to reach them;
5. the tool's scopes (``admin`` holds every scope);
6. the effect gate: on a follower instance, ``write`` and ``external`` tools are
   refused (``execution.EffectGate``).

**Observe mode** records a policy refusal as ``would_deny`` and lets the call run,
so a deployment can see who would be refused before it refuses anyone. The effect
gate (step 6) is enforced in both modes: observing must never loosen a protection
that already holds.

Per-person tools still scope their data to ``Principal.agent`` themselves; the
policy decides whether the caller may call them at all. ``caller_for`` turns a
principal into a retrieval ``Caller`` so that stores marked ``scoped`` and
``partitioned`` in the catalog do that scoping.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from agentloom_runtime.service.auth import SCOPE_ADMIN, AuditSink, Principal

EFFECTS = ("read", "write", "external")
MODES = ("observe", "enforce")


@dataclass(frozen=True)
class Tool:
    """One tool a service offers. ``handler(arguments, principal)`` returns a JSON-able value."""

    name: str
    handler: Callable[[dict, Principal], Any]
    effect: str
    per_person: bool = False
    scopes: frozenset = field(default_factory=frozenset)
    description: str = ""
    input_schema: Optional[dict] = None

    def __post_init__(self) -> None:
        if self.effect not in EFFECTS:
            raise ValueError(f"tool {self.name!r}: effect must be one of {EFFECTS}, not {self.effect!r}")
        object.__setattr__(self, "scopes", frozenset(self.scopes))


@dataclass(frozen=True)
class CallerRule:
    effects: frozenset = frozenset({"read"})
    per_person: bool = False
    tools: Optional[frozenset] = None  # an allowlist, or None for every tool

    def __post_init__(self) -> None:
        unknown = set(self.effects) - set(EFFECTS)
        if unknown:
            raise ValueError(f"unknown effects {sorted(unknown)}")
        object.__setattr__(self, "effects", frozenset(self.effects))
        if self.tools is not None:
            object.__setattr__(self, "tools", frozenset(self.tools))


#: A sensible default: people and agents with tokens act, other apps and anonymous callers read.
DEFAULT_RULES: Mapping[str, CallerRule] = {
    "operator": CallerRule(effects=frozenset(EFFECTS), per_person=True),
    "worker": CallerRule(effects=frozenset(EFFECTS), per_person=True),
    "service": CallerRule(effects=frozenset({"read"})),
    "anonymous": CallerRule(effects=frozenset({"read"})),
}


@dataclass(frozen=True)
class Decision:
    allowed: bool
    would_deny: bool
    code: str  # ok | unknown_class | tool_not_allowed | effect | per_person | scope | follower
    reason: str

    @property
    def label(self) -> str:
        return "would_deny" if self.would_deny else ("allow" if self.allowed else "deny")


OK = Decision(True, False, "ok", "")


class ServicePolicy:
    def __init__(self, rules: Mapping[str, CallerRule] = DEFAULT_RULES, *, mode: str = "observe",
                 gate: Any = None, audit: Optional[AuditSink] = None, audience: Optional[str] = None):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.rules = dict(rules)
        self.mode = mode
        self.gate = gate
        self.audit = audit
        self.audience = audience

    def _policy_refusal(self, principal: Principal, tool: Tool) -> Optional[tuple[str, str]]:
        rule = self.rules.get(principal.caller_class)
        if rule is None:
            return "unknown_class", f"caller class {principal.caller_class!r} has no rule"
        if rule.tools is not None and tool.name not in rule.tools:
            return "tool_not_allowed", f"{principal.caller_class} callers may not use {tool.name}"
        if tool.effect not in rule.effects:
            return "effect", f"{principal.caller_class} callers may not use {tool.effect} tools"
        if tool.per_person and not rule.per_person:
            return "per_person", f"{tool.name} serves per-person data; {principal.caller_class} callers have none"
        missing = sorted(s for s in tool.scopes if not principal.has(s))
        if missing:
            return "scope", f"{tool.name} needs scope {', '.join(missing)}"
        return None

    def decide(self, principal: Principal, tool: Tool) -> Decision:
        if tool.effect in ("write", "external") and self.gate is not None:
            refusal = self.gate.refuse_if_follower(tool.name)
            if refusal:
                return Decision(False, False, "follower", refusal)
        refused = self._policy_refusal(principal, tool)
        if refused is None:
            return OK
        code, reason = refused
        if self.mode == "observe":
            return Decision(True, True, code, reason)
        return Decision(False, False, code, reason)

    def authorize(self, principal: Principal, tool: Tool, *, detail: Optional[str] = None) -> Decision:
        """Decide and record the decision."""
        decision = self.decide(principal, tool)
        self.record(principal, tool.name, tool.effect, decision, detail=detail)
        return decision

    def record(self, principal: Principal, tool_name: str, effect: Optional[str], decision: Decision,
               *, detail: Optional[str] = None) -> None:
        if self.audit is None:
            return
        reason = decision.reason if not detail else f"{decision.reason} [{detail}]".strip()
        self.audit.record({"audience": self.audience, "token_id": principal.token_id, "agent": principal.agent,
                           "caller_class": principal.caller_class, "tool": tool_name, "effect": effect,
                           "decision": decision.label, "reason": reason or None, "mode": self.mode})


def caller_for(principal: Principal, partitions: Optional[Mapping[str, Any]] = None):
    """The retrieval ``Caller`` for a principal: its class, itself as the viewer, the class's partition.

    ``partitions`` maps a caller class to a ``retrieval.Partition``; a class without
    one gets the catalog's default for that class.
    """
    from agentloom_runtime.retrieval import Caller

    partition = (partitions or {}).get(principal.caller_class)
    return Caller(caller_class=principal.caller_class, viewer=principal.agent, partition=partition,
                  label=principal.agent or principal.caller_class)


__all__ = ["EFFECTS", "MODES", "SCOPE_ADMIN", "Tool", "CallerRule", "DEFAULT_RULES", "Decision", "ServicePolicy",
           "caller_for"]

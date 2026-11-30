"""Execution boundaries: mechanisms that keep a running agent's effects inside their limits.

Effect gating (this package's first mechanism): any number of running copies of an
agent may serve reads; exactly one, the master of record, may produce outbound
effects. See ``effect_gate`` and AgentLoom ``docs/builder/execution/effect-gating.md``.
"""

from agentloom_runtime.execution.effect_gate import (
    FOLLOWER,
    MASTER,
    EffectGate,
    FollowerEffectBlocked,
    RoleInfo,
    RoleResolver,
)

__all__ = ["FOLLOWER", "MASTER", "EffectGate", "FollowerEffectBlocked", "RoleInfo", "RoleResolver"]

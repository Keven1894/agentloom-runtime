"""Effect gating: role resolution fails closed, is cached once, and gates refuse before handlers run."""

from __future__ import annotations

import pytest

from agentloom_runtime.execution import (
    FOLLOWER,
    MASTER,
    EffectGate,
    FollowerEffectBlocked,
    RoleResolver,
)

HERE = {"127.0.0.1", "host-a"}


def resolver(endpoint=("host-a", 8765), *, bind_port=8765, raises=None, calls=None, on_follower=None):
    def registry(name):
        if calls is not None:
            calls.append(name)
        if raises:
            raise raises
        return endpoint
    return RoleResolver("example-agent", registry, bind_port=bind_port,
                        addresses=lambda: HERE, on_follower=on_follower)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AGENTLOOM_RUNTIME_ROLE", raising=False)


def test_registry_names_this_host_and_port_means_master():
    info = resolver().role()
    assert info.role == MASTER and info.is_master


def test_registry_names_another_host_means_follower():
    info = resolver(("host-b", 8765)).role()
    assert info.role == FOLLOWER and "another host (host-b)" in info.reason


def test_port_mismatch_means_follower():
    info = resolver(("host-a", 9000)).role()
    assert info.is_follower and "port 9000" in info.reason


def test_registry_without_port_matches_on_host():
    assert resolver(("host-a", None)).role().is_master


def test_unreachable_registry_fails_closed():
    info = resolver(raises=ConnectionError("down")).role()
    assert info.is_follower and "failing closed" in info.reason


def test_no_claim_means_follower():
    info = resolver((None, None)).role()
    assert info.is_follower and "no master claimed" in info.reason


def test_follower_can_be_forced_but_master_cannot(monkeypatch):
    monkeypatch.setenv("AGENTLOOM_RUNTIME_ROLE", "follower")
    assert resolver().role().is_follower
    monkeypatch.setenv("AGENTLOOM_RUNTIME_ROLE", "master")
    assert resolver(("host-b", 8765)).role().is_follower


def test_role_is_resolved_once():
    calls: list[str] = []
    r = resolver(calls=calls)
    r.role(); r.role(); r.is_master(); r.is_follower()
    assert calls == ["example-agent"]


def test_on_follower_called_once_with_reason():
    seen: list[str] = []
    r = resolver(("host-b", 8765), on_follower=seen.append)
    r.role(); r.role()
    assert len(seen) == 1 and "host-b" in seen[0]


def test_check_tool_refuses_only_denied_tools_on_a_follower():
    follower = EffectGate(resolver(("host-b", 8765)), denied_tools={"messages/send"})
    assert "FOLLOWER" in follower.check_tool("messages/send")
    assert "host-b:8765" in follower.check_tool("messages/send")
    assert follower.check_tool("kg/search") is None
    master = EffectGate(resolver(), denied_tools={"messages/send"})
    assert master.check_tool("messages/send") is None


def test_gated_handler_never_runs_on_a_follower():
    ran: list[str] = []
    gate = EffectGate(resolver(("host-b", 8765)))

    @gate.gated("Sending the weekly digest")
    def send_digest():
        ran.append("sent")

    with pytest.raises(FollowerEffectBlocked) as exc:
        send_digest()
    assert ran == [] and "Sending the weekly digest is disabled" in str(exc.value)


def test_gated_handler_runs_on_the_master():
    gate = EffectGate(resolver())

    @gate.gated("Sending")
    def send():
        return "sent"

    assert send() == "sent"


def test_refuse_if_follower_returns_message_without_raising():
    assert EffectGate(resolver(("host-b", 8765))).refuse_if_follower("Auto-reply")
    assert EffectGate(resolver()).refuse_if_follower("Auto-reply") is None


def test_unclaimed_registry_message_says_so():
    msg = EffectGate(resolver((None, None))).describe_block("Dispatch")
    assert "no host currently claimed" in msg

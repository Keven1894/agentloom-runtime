"""agentloom_runtime.service (G4): caller tokens, policy, and MCP over HTTP, on a sample service.

The sample service keeps per-person notes (read and write), a public knowledge base
(read) and a "send mail" tool (external). G4's exit test: an unscoped caller is
refused, and a side effect is gated; each check is also shown to be needed.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta

import pytest

from agentloom_runtime.db.adapter import connect, settings_from_url
from agentloom_runtime.db.migrate import apply_migrations
from agentloom_runtime.retrieval import Partition
from agentloom_runtime.service import (
    ANONYMOUS,
    CallerRule,
    DbAuditSink,
    DbTokenStore,
    MemoryAuditSink,
    MemoryTokenStore,
    Principal,
    ServicePolicy,
    Tool,
    ToolService,
    Unauthorized,
    authenticate,
    caller_for,
    check_identity,
    rotate,
    serve,
)
from agentloom_runtime.service.policy import DEFAULT_RULES

AUD = "sample"


# --- the sample service ----------------------------------------------------------------------


class Sample:
    def __init__(self):
        self.notes = {"alice": ["alice's note"], "bob": ["bob's secret"]}
        self.mail = []

    def tools(self):
        def list_notes(args, who):
            # Like many real handlers: no agent means "everyone's". The policy must keep
            # callers without an agent away from it.
            if who.agent is None:
                return [n for notes in self.notes.values() for n in notes]
            return list(self.notes.get(who.agent, []))

        def add_note(args, who):
            self.notes.setdefault(who.agent or "?", []).append(args["text"])
            return {"ok": True}

        def send_mail(args, who):
            self.mail.append(args["to"])
            return {"sent": True}

        return [
            Tool("notes/list", list_notes, "read", per_person=True),
            Tool("notes/add", add_note, "write", per_person=True),
            Tool("kb/search", lambda a, w: ["public fact"], "read"),
            Tool("mail/send", send_mail, "external"),
            Tool("admin/purge", lambda a, w: "purged", "write", scopes={"admin"}),
        ]


class FakeGate:
    """execution.EffectGate's refuse_if_follower, with the role fixed."""

    def __init__(self, follower: bool):
        self.follower = follower

    def refuse_if_follower(self, effect):
        return f"{effect} runs only on the master" if self.follower else None


def make(mode="enforce", follower=False, rules=DEFAULT_RULES):
    sample, store, audit = Sample(), MemoryTokenStore(), MemoryAuditSink()
    policy = ServicePolicy(rules, mode=mode, gate=FakeGate(follower), audit=audit, audience=AUD)
    return sample, store, audit, ToolService(sample.tools(), policy, store)


def call(service, tool, arguments=None, bearer=None):
    return service.call_tool({"name": tool, "arguments": dict(arguments or {})}, bearer)


def text(result):
    return result["content"][0]["text"]


# --- tokens ------------------------------------------------------------------------------------


def test_issue_authenticate_and_the_refusal_reasons():
    clock = {"now": datetime(2026, 12, 3, 9, 0)}
    store = MemoryTokenStore(clock=lambda: clock["now"])
    token, row = store.issue("alice", "worker", AUD, scopes={"tasks:write"}, expires_days=7)
    assert token.startswith("als_") and row.secret_sha256 not in token  # only the hash is kept
    principal, reason = authenticate(store, token, AUD)
    assert reason == "ok" and principal == Principal("alice", "worker", frozenset({"tasks:write"}), AUD, row.token_id)
    assert store.get(row.token_id).last_used_at == clock["now"]
    assert authenticate(store, token, "other-service") == (None, "wrong_audience")
    assert authenticate(store, token[:-1] + ("0" if token[-1] != "0" else "1"), AUD) == (None, "bad_secret")
    assert authenticate(store, "als_nope_x", AUD) == (None, "unknown_token")
    assert authenticate(store, "als_broken", AUD) == (None, "malformed")
    assert authenticate(store, None, AUD) == (ANONYMOUS, "anonymous")
    clock["now"] += timedelta(days=8)
    assert authenticate(store, token, AUD) == (None, "expired")


def test_legacy_tokens_are_found_by_hash_and_keep_working():
    store = MemoryTokenStore()
    row = store.import_legacy("bob", "worker", AUD, "envita-bob-0123abcd")
    assert row.secret_sha256 != "envita-bob-0123abcd"
    assert store.import_legacy("bob", "worker", AUD, "envita-bob-0123abcd") == row  # idempotent
    principal, reason = authenticate(store, "envita-bob-0123abcd", AUD)
    assert reason == "ok" and principal.agent == "bob"
    assert authenticate(store, "envita-bob-0123abcd", AUD, allow_legacy=False) == (None, "malformed")
    with pytest.raises(ValueError):
        store.import_legacy("bob", "worker", AUD, "als_abc_def")


def test_rotate_issues_before_it_revokes():
    store = MemoryTokenStore()
    old, row = store.issue("alice", "worker", AUD, scopes={"x"})
    new, new_row = rotate(store, row.token_id)
    assert authenticate(store, old, AUD) == (None, "revoked")
    principal, _ = authenticate(store, new, AUD)
    assert (principal.agent, principal.caller_class, principal.scopes) == ("alice", "worker", frozenset({"x"}))
    assert store.revoke(row.token_id) is False  # already revoked


def test_names_are_validated():
    store = MemoryTokenStore()
    for bad in ({"scopes": {"Admin!"}}, {"caller_class": "Worker"}, {"audience": "has space"}):
        kwargs = {"agent": "a", "caller_class": "worker", "audience": AUD, **bad}
        with pytest.raises(ValueError):
            store.issue(**kwargs)


def test_check_identity():
    alice = Principal("alice", "worker")
    assert check_identity(alice, "Alice") is None and check_identity(alice, None) is None
    assert "not 'bob'" in check_identity(alice, "bob")
    assert check_identity(Principal("envita", "operator", frozenset({"admin"})), "bob") is None


def test_db_stores_on_sqlite(tmp_path):
    url = f"sqlite:///{(tmp_path / 'svc.db').as_posix()}"
    factory = lambda: connect(settings=settings_from_url(url))  # noqa: E731
    conn = factory()
    try:
        actions = apply_migrations(group="service", conn=conn)
    finally:
        conn.close()
    assert ("0002_service_auth.sql", "applied") in actions
    store, audit = DbTokenStore(factory), DbAuditSink(factory)
    token, row = store.issue("alice", "worker", AUD, scopes={"b", "a"}, expires_days=1)
    principal, reason = authenticate(store, token, AUD)
    assert reason == "ok" and principal.scopes == frozenset({"a", "b"})
    assert isinstance(store.get(row.token_id).expires_at, datetime)
    store.import_legacy("bob", "worker", AUD, "envita-bob-legacy")
    assert authenticate(store, "envita-bob-legacy", AUD)[0].agent == "bob"
    new, _ = rotate(store, row.token_id)
    assert authenticate(store, token, AUD) == (None, "revoked") and authenticate(store, new, AUD)[1] == "ok"
    assert {r.agent for r in store.list(audience=AUD)} == {"alice", "bob"}
    audit.record({"audience": AUD, "agent": "alice", "caller_class": "worker", "tool": "notes/list",
                  "effect": "read", "decision": "allow", "mode": "enforce"})
    conn = factory()
    try:
        rows = conn.execute("SELECT agent, decision, mode FROM service_audit").fetchall()
    finally:
        conn.close()
    assert [(r["agent"], r["decision"], r["mode"]) for r in rows] == [("alice", "allow", "enforce")]
    with pytest.raises(ValueError):
        DbTokenStore(factory, table="tokens; DROP TABLE x")


# --- policy ------------------------------------------------------------------------------------


def test_policy_matrix_in_enforce_mode():
    sample, store, audit, svc = make("enforce")
    alice, _ = store.issue("alice", "worker", AUD)
    app, _ = store.issue("data-chat", "service", AUD)
    assert json.loads(text(call(svc, "notes/list", bearer=alice))) == ["alice's note"]
    assert call(svc, "notes/add", {"text": "hi"}, alice)["isError"] is False
    assert call(svc, "kb/search")["isError"] is False  # anonymous may read public data
    for tool, args in (("notes/list", {}), ("notes/add", {"text": "x"}), ("mail/send", {"to": "x@y"})):
        refused = call(svc, tool, args)  # anonymous
        assert refused["isError"] and "PermissionDenied" in text(refused)
    assert "per_person" in text(call(svc, "notes/list", bearer=app))
    assert "effect" in text(call(svc, "mail/send", {"to": "x@y"}, app))
    assert "scope" in text(call(svc, "admin/purge", bearer=alice))
    boss, _ = store.issue("envita", "operator", AUD, scopes={"admin"})
    assert call(svc, "admin/purge", bearer=boss)["isError"] is False
    assert sample.mail == [] and "bob's secret" not in json.dumps(sample.notes["alice"])
    decisions = {(e["caller_class"], e["tool"], e["decision"]) for e in audit.entries}
    assert ("anonymous", "notes/list", "deny") in decisions and ("worker", "notes/list", "allow") in decisions


def test_unknown_class_and_allowlist():
    rules = {**DEFAULT_RULES, "service": CallerRule(effects={"read"}, tools={"kb/search"})}
    _, store, _, svc = make("enforce", rules=rules)
    app, _ = store.issue("data-chat", "service", AUD)
    stranger, _ = store.issue("x", "visitor", AUD)
    assert call(svc, "kb/search", bearer=app)["isError"] is False
    assert "tool_not_allowed" in text(call(svc, "notes/list", bearer=app))
    assert "unknown_class" in text(call(svc, "kb/search", bearer=stranger))


def test_observe_mode_records_would_deny_and_runs_the_call():
    sample, _, audit, svc = make("observe")
    out = call(svc, "notes/add", {"text": "anon"})
    assert out["isError"] is False and "anon" in sample.notes["?"]
    assert audit.entries[-1]["decision"] == "would_deny" and audit.entries[-1]["mode"] == "observe"


@pytest.mark.parametrize("mode", ["observe", "enforce"])
def test_the_effect_gate_holds_in_both_modes(mode):
    """G4 exit, part 2: a side effect is gated on a follower; reads still run."""
    sample, store, audit, svc = make(mode, follower=True)
    alice, _ = store.issue("alice", "worker", AUD)
    refused = call(svc, "mail/send", {"to": "x@y"}, alice)
    assert refused["isError"] and "follower" in text(refused) and sample.mail == []
    assert call(svc, "notes/add", {"text": "x"}, alice)["isError"]
    assert call(svc, "notes/list", bearer=alice)["isError"] is False
    assert audit.entries[0]["decision"] == "deny"


def test_the_effect_gate_is_needed():
    """Instrument check: with no gate, the same call sends mail."""
    sample, store, _, svc = make("enforce", follower=True)
    svc.policy.gate = None
    alice, _ = store.issue("alice", "worker", AUD)
    assert call(svc, "mail/send", {"to": "x@y"}, alice)["isError"] is False and sample.mail == ["x@y"]


# --- the leak test (G4 exit, part 1; the U0 exit test in miniature) ----------------------------


def leaked(svc, store) -> list[str]:
    """Everything of bob's that a caller other than bob can read through notes/list."""
    alice, _ = store.issue("alice", "worker", AUD)
    app, _ = store.issue("data-chat", "service", AUD)
    seen = []
    for bearer in (alice, app, None):
        out = call(svc, "notes/list", bearer=bearer)
        if not out["isError"]:
            seen += [n for n in json.loads(text(out)) if n == "bob's secret"]
    return seen


def test_no_caller_reads_another_persons_notes():
    _, store, _, svc = make("enforce")
    assert leaked(svc, store) == []


def test_the_leak_test_catches_a_policy_without_the_per_person_rule():
    """Instrument check: drop the per-person rule and the same test finds the leak."""
    loose = {cls: CallerRule(effects=rule.effects, per_person=True, tools=rule.tools)
             for cls, rule in DEFAULT_RULES.items()}
    _, store, _, svc = make("enforce", rules=loose)
    # The anonymous caller (no agent) reaches the handler, which then returns everyone's notes.
    assert leaked(svc, store) == ["bob's secret"]


# --- caller_for -------------------------------------------------------------------------------


def test_caller_for_builds_a_retrieval_caller():
    caller = caller_for(Principal("alice", "worker"), {"worker": Partition(max_visibility="internal_ops")})
    assert (caller.caller_class, caller.viewer, caller.partition.max_visibility) == ("worker", "alice", "internal_ops")
    anon = caller_for(ANONYMOUS)
    assert (anon.caller_class, anon.viewer, anon.partition) == ("anonymous", None, None)


# --- MCP over HTTP -----------------------------------------------------------------------------


@pytest.fixture
def http_service():
    sample, store, audit, svc = make("enforce")
    server = serve(svc, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", svc, store, audit, sample
    finally:
        server.shutdown()
        server.server_close()


def post(url, payload, bearer=None):
    req = urllib.request.Request(f"{url}/mcp", data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {bearer}"} if bearer else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            return resp.status, dict(resp.headers), json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), json.loads(exc.read() or b"null")


def test_http_health_list_and_call(http_service):
    url, svc, store, audit, sample = http_service
    with urllib.request.urlopen(f"{url}/health", timeout=10) as resp:
        assert resp.status == 200 and json.loads(resp.read())["mode"] == "enforce"
    status, _, body = post(url, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert status == 200 and body["result"]["capabilities"] == {"tools": {}}
    _, _, body = post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    hints = {t["name"]: t["annotations"] for t in body["result"]["tools"]}
    assert hints["kb/search"]["readOnlyHint"] and hints["mail/send"]["openWorldHint"]
    alice, _ = store.issue("alice", "worker", AUD)
    _, _, body = post(url, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                            "params": {"name": "notes/list", "arguments": {}}}, bearer=alice)
    assert json.loads(body["result"]["content"][0]["text"]) == ["alice's note"]


def test_http_token_as_an_argument_is_removed_before_the_tool_runs(http_service):
    url, svc, store, _, sample = http_service
    alice, _ = store.issue("alice", "worker", AUD)
    _, _, body = post(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "notes/add", "arguments": {"text": "by arg", "agent_token": alice}}})
    assert body["result"]["isError"] is False and sample.notes["alice"][-1] == "by arg"


def test_http_a_large_request_is_read_only_from_a_known_caller(http_service, monkeypatch):
    from agentloom_runtime.service import mcp_http

    url, svc, store, *_ = http_service
    monkeypatch.setattr(mcp_http, "MAX_BODY", 1000)
    monkeypatch.setattr(mcp_http, "MAX_BODY_KNOWN_CALLER", 3000)
    alice, _ = store.issue("alice", "worker", AUD)
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"text": "x" * 1500}}
    assert [post(url, ping, bearer)[0] for bearer in (alice, None, "als_nobody_nothing")] == [200, 413, 401]
    assert post(url, {**ping, "params": {"text": "x" * 4000}}, alice)[0] == 413

    def gone(token_id):
        raise ConnectionError("the database is restarting")

    monkeypatch.setattr(store, "get", gone)
    assert post(url, ping, alice)[0] == 500, "an answer, not a closed connection"
    assert post(url, ["not", "an", "object"])[0] == 500


def test_http_invalid_token_is_401_without_a_reason(http_service):
    url, _, _, audit, _ = http_service
    status, headers, body = post(url, {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                       "params": {"name": "kb/search", "arguments": {}}}, bearer="als_x_y")
    assert status == 401 and headers.get("WWW-Authenticate", "").startswith("Bearer")
    assert body["error"] == {"code": -32001, "message": "unauthorized"}
    assert audit.entries[-1]["reason"].startswith("token refused: unknown_token")


def test_observe_mode_runs_an_invalid_token_as_anonymous():
    _, _, audit, svc = make("observe")
    out = call(svc, "kb/search", bearer="als_x_y")
    assert out["isError"] is False
    assert audit.entries[0]["decision"] == "would_deny" and "unknown_token" in audit.entries[0]["reason"]
    svc.policy.mode = "enforce"
    with pytest.raises(Unauthorized):
        call(svc, "kb/search", bearer="als_x_y")


def test_http_notification_and_unknown_method(http_service):
    url = http_service[0]
    status, _, body = post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert status == 202 and body is None
    _, _, body = post(url, {"jsonrpc": "2.0", "id": 5, "method": "resources/list"})
    assert body["error"]["code"] == -32601

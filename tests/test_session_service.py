"""Session service: tokens, authorization, the wire format, and offline behavior.

No database is needed. The service runs over an in-memory fake store and an
in-memory token store, and the HTTP tests bind to an ephemeral local port.

The isolation test comes with its own instrument check: a deliberately broken
service must make it fail. A leak test that cannot fail proves nothing.
"""

from __future__ import annotations

import json
import socket
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pymysql
import pytest

from agentloom_runtime.session import backend, codec
from agentloom_runtime.session import cli
from agentloom_runtime.session.codec import RemoteAuthError, RemoteError, RemoteUnavailable
from agentloom_runtime.session.identity import HostContext
from agentloom_runtime.session.remote import RemoteStore, Spool
from agentloom_runtime.session.service import POLICY, SessionService, serve
from agentloom_runtime.session.store import ResumePack, SessionInUseError, SessionRecord
from agentloom_runtime.session.tokens import (
    SCOPE_ADMIN,
    MemoryAuditSink,
    MemoryTokenStore,
    parse_token,
    verify,
)
from agentloom_runtime.session.transcript import TranscriptDocument

HOST = HostContext(host_hint="host-a", ide_hint="editor", workspace_path_hint="/work/widget")

# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


def _record(session_id: str, agent_id: str, parent: str | None = None) -> SessionRecord:
    return SessionRecord(
        session_id=session_id,
        agent_id=agent_id,
        operator_id="op",
        workspace_key="example.org/team/widget",
        status="open",
        parent_session_id=parent,
    )


class FakeStore:
    """Just enough of the store for authorization and wire-format tests."""

    def __init__(self) -> None:
        self.sessions = {
            "s-alice": _record("s-alice", "alice"),
            "s-alice-child": _record("s-alice-child", "alice", parent="s-alice"),
            "s-bob": _record("s-bob", "bob"),
        }
        self.calls: list[tuple[str, dict]] = []

    def _log(self, name, **kw):
        self.calls.append((name, kw))

    def get_session(self, session_id):
        return self.sessions.get(session_id)

    def resolve_workspace_key(self, workspace_key):
        return workspace_key

    def resume(self, agent_id, operator_id, workspace_key, lane="default", host=None, peek=False):
        self._log("resume", agent_id=agent_id, lane=lane, host=host, peek=peek)
        for s in self.sessions.values():
            if s.agent_id == agent_id and s.parent_session_id is None:
                return ResumePack(session=s, checkpoint={"next_action": "carry on"})
        return None

    def open_session(self, agent_id, operator_id, workspace_key, title=None, host=None,
                     parent_session_id=None, fork_checkpoint_id=None, fork_reason=None,
                     lane="default", force=False):
        self._log("open_session", agent_id=agent_id, parent_session_id=parent_session_id)
        if title == "collide":
            raise SessionInUseError("s-alice", [{"host": "host-b", "last_seen_at": "now"}])
        return self.sessions.get(f"s-{agent_id}") or _record(f"s-{agent_id}", agent_id), False

    def search_sessions(self, agent_id=None, **kw):
        self._log("search_sessions", agent_id=agent_id)
        return [s for s in self.sessions.values() if s.agent_id == agent_id]

    def checkpoint(self, session_id, **kw):
        self._log("checkpoint", session_id=session_id, **kw)
        return f"cp-{len(self.calls)}"

    def list_checkpoints(self, session_id, limit=10):
        return [{"next_action": "x"}]

    def hours_since_last_checkpoint(self, session_id):
        return 1.5

    def get_session_lineage(self, session_id):
        return {
            "session": self.sessions[session_id].to_dict(),
            "ancestors": [self.sessions["s-bob"].to_dict()],
            "children": [self.sessions["s-alice-child"].to_dict(), self.sessions["s-bob"].to_dict()],
        }

    def get_workspace_session_tree(self, workspace_key):
        alice = {**self.sessions["s-alice"].to_dict(), "children": [{**self.sessions["s-alice-child"].to_dict(), "children": []}]}
        bob = {**self.sessions["s-bob"].to_dict(), "children": []}
        return [alice, bob]

    def store_transcript(self, doc, workspace_key, session_id=None, agent_id=None, operator_id=None, occurred_at=None,
                         source_token_id=None):
        self._log("store_transcript", agent_id=agent_id, session_id=session_id, turns=len(doc.turns),
                  source_token_id=source_token_id)
        return "t-1", True

    def search_archive(self, query, **kw):
        self._log("search_archive", query=query, **kw)
        return []

    def list_transcripts(self, **kw):
        self._log("list_transcripts", **kw)
        return []

    def count_transcripts(self, **kw):
        self._log("count_transcripts", **kw)
        return 0

    def load_transcript(self, **kw):
        self._log("load_transcript", **kw)
        return None

    def get_transcript_record(self, transcript_id):
        owners = {"t-alice": "alice", "t-bob": "bob"}
        if transcript_id not in owners:
            return None
        return SimpleNamespace(transcript_id=transcript_id, agent_id=owners[transcript_id], to_dict=lambda: {})

    def index_workspace(self, workspace_key, **kw):
        return {"chunks": 0}


@pytest.fixture()
def world():
    tokens = MemoryTokenStore()
    audit = MemoryAuditSink()
    fake = FakeStore()
    service = SessionService(tokens, audit, store=fake)
    alice, _ = tokens.issue("alice")
    bob, _ = tokens.issue("bob")
    admin, _ = tokens.issue("keeper", scopes=frozenset({SCOPE_ADMIN}))
    return SimpleNamespace(service=service, tokens=tokens, audit=audit, store=fake, alice=alice, bob=bob, admin=admin)


# --------------------------------------------------------------------------
# tokens
# --------------------------------------------------------------------------


def test_token_has_a_recognizable_prefix_and_only_its_digest_is_stored():
    store = MemoryTokenStore()
    plaintext, row = store.issue("alice")
    token_id, secret = parse_token(plaintext)
    assert plaintext.startswith("als_") and token_id == row.token_id
    assert secret not in json.dumps(row.public()) and row.secret_sha256 != secret
    assert "secret_sha256" not in row.public()


@pytest.mark.parametrize("mutate,reason", [
    (lambda t, s: "garbage", "malformed"),
    (lambda t, s: t[:-1] + ("0" if t[-1] != "0" else "1"), "bad_secret"),
    (lambda t, s: "als_ffffffffffff_" + "0" * 64, "unknown_token"),
])
def test_bad_tokens_are_rejected_with_a_reason(mutate, reason):
    store = MemoryTokenStore()
    token, _ = store.issue("alice")
    principal, why = verify(store, mutate(token, store))
    assert principal is None and why == reason


def test_revoked_and_expired_tokens_are_rejected():
    store = MemoryTokenStore()
    token, row = store.issue("alice")
    assert verify(store, token)[0].agent_id == "alice"
    store.revoke(row.token_id)
    assert verify(store, token) == (None, "revoked")
    old, _ = store.issue("alice", expires_at=datetime.now() - timedelta(minutes=1))
    assert verify(store, old) == (None, "expired")


# --------------------------------------------------------------------------
# authorization
# --------------------------------------------------------------------------


def test_every_remote_operation_has_a_policy():
    assert set(POLICY) == set(codec.OPERATIONS)


def test_agent_is_taken_from_the_token_not_the_request(world):
    status, body = world.service.handle(world.alice, "resume", {"agent_id": "bob", "operator_id": "op", "workspace_key": "w"})
    assert status == 200
    assert world.store.calls[-1] == ("resume", {"agent_id": "alice", "lane": "default", "host": None, "peek": False})
    assert body["result"]["session"]["session_id"] == "s-alice"


def leaks(service: SessionService, attacker_token: str, victim_session: str) -> bool:
    """True if a token can write a checkpoint into another agent's session."""
    status, _ = service.handle(attacker_token, "checkpoint", {"session_id": victim_session, "next_action": "x"})
    return status == 200


def test_an_agent_cannot_touch_another_agents_session(world):
    assert not leaks(world.service, world.alice, "s-bob")
    status, body = world.service.handle(world.alice, "list_checkpoints", {"session_id": "s-bob"})
    assert status == 403 and body["error"]["code"] == "not_your_session"
    # Own session works; an unknown id gets the same answer as someone else's.
    assert world.service.handle(world.alice, "checkpoint", {"session_id": "s-alice", "next_action": "x"})[0] == 200
    assert world.service.handle(world.alice, "checkpoint", {"session_id": "s-nobody"})[1]["error"]["code"] == "not_your_session"


def test_the_isolation_test_can_fail():
    """Instrument check: without the ownership check, `leaks` must say so."""

    class Broken(SessionService):
        def _require_own_session(self, principal, session_id):
            return None

    tokens = MemoryTokenStore()
    alice, _ = tokens.issue("alice")
    assert leaks(Broken(tokens, MemoryAuditSink(), store=FakeStore()), alice, "s-bob")


def test_forking_from_another_agents_session_is_refused(world):
    status, body = world.service.handle(
        world.alice, "open_session",
        {"agent_id": "alice", "operator_id": "op", "workspace_key": "w", "parent_session_id": "s-bob"},
    )
    assert status == 403 and body["error"]["code"] == "not_your_session"


def test_archive_reads_are_scoped_to_the_token_agent(world):
    for op, args in (
        ("search_archive", {"query": "q", "agent_id": "bob"}),
        ("list_transcripts", {"workspace_key": "w", "agent_id": "bob"}),
        ("count_transcripts", {"workspace_key": "w"}),
        ("load_transcript", {"source_ref": "r", "agent_id": "bob"}),
    ):
        status, _ = world.service.handle(world.alice, op, args)
        assert status == 200, op
        assert world.store.calls[-1][0] == op and world.store.calls[-1][1]["agent_id"] == "alice", op


def test_another_agents_transcript_record_is_refused(world):
    status, body = world.service.handle(world.alice, "get_transcript_record", {"transcript_id": "t-bob"})
    assert status == 403 and body["error"]["code"] == "not_your_transcript"
    assert world.service.handle(world.alice, "get_transcript_record", {"transcript_id": "t-nope"})[0] == 403
    assert world.service.handle(world.admin, "get_transcript_record", {"transcript_id": "t-bob"})[0] == 200


def test_the_service_embeds_the_query_when_asked(world):
    seen = []
    world.service._embed_query = lambda q, model=None: seen.append((q, model)) or [0.1, 0.2]
    world.service.handle(world.alice, "search_archive", {"query": "rain", "model": "m", "server_embed": True})
    assert seen == [("rain", "m")] and world.store.calls[-1][1]["query_vec"] == [0.1, 0.2]
    world.service.handle(world.alice, "search_archive", {"query": "rain", "model": "m"})
    assert "query_vec" not in world.store.calls[-1][1]


def test_a_failed_service_embedding_falls_back_to_lexical(world):
    def broken(q, model=None):
        raise RuntimeError("no key")

    world.service._embed_query = broken
    status, _ = world.service.handle(world.alice, "search_archive", {"query": "rain", "model": "m", "server_embed": True})
    assert status == 200 and world.store.calls[-1][1]["query_vec"] is None


def test_private_sessions_leave_admin_maintenance_only(world):
    world.service.private_sessions = True
    for op, args in (("get_session", {"session_id": "s-bob"}), ("list_checkpoints", {"session_id": "s-bob"}),
                     ("get_transcript_record", {"transcript_id": "t-bob"}), ("checkpoint", {"session_id": "s-bob"})):
        assert world.service.handle(world.admin, op, args)[0] == 403, op
    for op in ("search_sessions", "list_transcripts", "resume"):
        args = {"agent_id": "bob", **({"operator_id": "o", "workspace_key": "w"} if op == "resume" else {})}
        assert world.service.handle(world.admin, op, args)[0] == 200, op
        assert _last(world, op)["agent_id"] == "keeper", op
    assert world.service.handle(world.admin, "index_workspace", {"workspace_key": "w", "model": "m"})[0] == 200
    assert world.service.handle(world.bob, "get_session", {"session_id": "s-bob"})[0] == 200


def test_maintenance_is_admin_only(world):
    assert world.service.handle(world.alice, "index_workspace", {"workspace_key": "w", "model": "m"})[1]["error"]["code"] == "admin_only"
    assert world.service.handle(world.admin, "index_workspace", {"workspace_key": "w", "model": "m"})[0] == 200


def test_workspace_tree_and_lineage_are_pruned_to_the_caller(world):
    _, body = world.service.handle(world.alice, "get_workspace_session_tree", {"workspace_key": "w"})
    assert [n["session_id"] for n in body["result"]] == ["s-alice"]
    _, body = world.service.handle(world.admin, "get_workspace_session_tree", {"workspace_key": "w"})
    assert {n["session_id"] for n in body["result"]} == {"s-alice", "s-bob"}
    _, body = world.service.handle(world.alice, "get_session_lineage", {"session_id": "s-alice"})
    assert body["result"]["ancestors"] == []
    assert [c["session_id"] for c in body["result"]["children"]] == ["s-alice-child"]


def test_transcript_upload_is_written_as_the_token_agent(world):
    doc = TranscriptDocument(source_host="editor", source_ref="ref-1")
    args = codec.encode_args({"doc": doc, "workspace_key": "w", "session_id": "s-alice", "agent_id": "bob"})
    status, body = world.service.handle(world.alice, "store_transcript", args)
    assert status == 200 and body["result"] == ["t-1", True]
    assert world.store.calls[-1][1]["agent_id"] == "alice"
    args["session_id"] = "s-bob"
    assert world.service.handle(world.alice, "store_transcript", args)[0] == 403


def test_rejected_token_gives_no_reason_but_the_audit_keeps_it(world):
    world.tokens.revoke(parse_token(world.alice)[0])
    status, body = world.service.handle(world.alice, "resume", {"operator_id": "op", "workspace_key": "w"})
    assert status == 401 and body["error"] == {"code": "invalid_token", "message": ""}
    assert world.audit.entries[-1]["detail"] == "invalid_token:revoked"


def test_every_call_is_audited(world):
    world.service.handle(world.alice, "checkpoint", {"session_id": "s-bob"})
    entry = world.audit.entries[-1]
    assert entry["agent_id"] == "alice" and entry["op"] == "checkpoint" and entry["status"] == 403
    assert entry["session_id"] == "s-bob"


# --------------------------------------------------------------------------
# over HTTP
# --------------------------------------------------------------------------


@pytest.fixture()
def live(world):
    server = serve(world.service, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield SimpleNamespace(**vars(world), url=url)
    finally:
        server.shutdown()
        server.server_close()


def test_remote_store_round_trips_typed_results(live):
    remote = RemoteStore(live.url, live.alice)
    assert remote.health()["ok"] is True
    pack = remote.resume("ignored", "op", "w", lane="default", host=HOST)
    assert isinstance(pack, ResumePack) and pack.session.session_id == "s-alice"
    assert live.store.calls[-1][1]["host"] == HOST
    session, created = remote.open_session("alice", "op", "w")
    assert isinstance(session, SessionRecord) and created is False
    assert remote.checkpoint("s-alice", next_action="ship it", decisions=["d1"], host=HOST).startswith("cp-")


def test_remote_errors_come_back_as_the_local_types(live):
    remote = RemoteStore(live.url, live.alice)
    with pytest.raises(RemoteAuthError) as denied:
        remote.checkpoint("s-bob", next_action="x")
    assert denied.value.status == 403
    with pytest.raises(SessionInUseError) as in_use:
        remote.open_session("alice", "op", "w", title="collide")
    assert in_use.value.hosts[0]["host"] == "host-b"
    with pytest.raises(RemoteAuthError) as bad:
        RemoteStore(live.url, "als_000000000000_" + "0" * 64).resume("a", "op", "w")
    assert bad.value.status == 401


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_an_unreachable_service_is_an_outage_not_an_auth_error():
    remote = RemoteStore(f"http://127.0.0.1:{_closed_port()}", "als_000000000000_" + "0" * 64, timeout=2)
    with pytest.raises(RemoteUnavailable):
        remote.resume("a", "op", "w")


@pytest.fixture()
def front(monkeypatch, tmp_path):
    """Something other than the service answers at its address."""
    class Page(BaseHTTPRequestHandler):
        status, body = 200, b"<html>"

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(self.status)
            self.end_headers()
            self.wfile.write(self.body)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", "als_000000000000_" + "0" * 64)
    monkeypatch.setenv("AGENTLOOM_SESSION_SPOOL", str(tmp_path / "spool"))
    yield Page
    server.shutdown()
    server.server_close()


IDENTITY = ["--agent", "alice", "--workspace", "example.org/team/widget"]
SAVE = ["checkpoint", *IDENTITY, "--next", "keep going", "--no-vcs"]


@pytest.mark.parametrize("status,body,says", [
    (502, b"<html>", "HTTP 502"),  # the web server in front of a stopped service
    (503, b'{"ok": false, "error": {"code": "unavailable", "message": "the service cannot use its database"}}', "its database"),
    (200, b"<html>", "not like a session service"),
    (200, b"[]", "not like a session service"),
    (200, b'{"status": "up"}', "not like a session service"),
    (502, b'{"error": "Bad Gateway"}', "HTTP 502"),
])
def test_a_checkpoint_is_kept_while_something_else_answers(front, tmp_path, capsys, status, body, says):
    front.status, front.body = status, body
    assert cli.main(SAVE) == 0
    assert says in capsys.readouterr().out and len(list((tmp_path / "spool").glob("*.json"))) == 1


def test_a_change_that_nobody_made_is_an_error(front, capsys):
    front.status = 502
    for command in (["park"], ["title", "New name"], ["alias", "--add", "a", "--to", "b"], ["open"]):
        assert cli.main([*command, *IDENTITY]) == 1, command
        assert "error: session service unreachable" in capsys.readouterr().err


@pytest.mark.parametrize("body", [b"<html>", b'{"error": "no such page"}'])
def test_an_address_that_is_no_session_service_is_an_error_that_says_so(front, capsys, body):
    front.status, front.body = 404, body
    assert cli.main(SAVE) == 1 and "does not answer like a session service" in capsys.readouterr().err


@pytest.mark.parametrize("name,value,says", [
    ("URL", "sessions.example.com", "AGENTLOOM_SESSION_URL must start with https://"),
    ("URL", "https://team..example.com", "is mistyped"),
    ("URL", "https://example.com:session", "is mistyped"),
    ("TOKEN", "\u201cals_000000000000_" + "0" * 64 + "\u201d", "is mistyped"),
])
def test_a_mistyped_setting_is_not_an_outage(front, tmp_path, capsys, monkeypatch, name, value, says):
    monkeypatch.setenv(f"AGENTLOOM_SESSION_{name}", value)
    assert cli.main(SAVE) == 1
    err = capsys.readouterr().err
    assert says in err and "als_" not in err and not (tmp_path / "spool").exists()


@pytest.mark.parametrize("where", ["verify", "checkpoint_storage_ready"])
def test_a_service_without_its_database_says_only_that(world, monkeypatch, capsys, where):
    def away(*a):
        raise pymysql.err.OperationalError(2003, "Can't connect to MySQL server on '192.0.2.5'")

    if where == "verify":
        monkeypatch.setattr("agentloom_runtime.session.service.verify", away)
    else:
        world.store.checkpoint_storage_ready = away
    status, body = world.service.handle(world.alice, "checkpoint_capabilities", {"agent_id": "alice"})
    assert status == 503 and body["error"] == {"code": "unavailable", "message": "the service cannot use its database"}
    assert "the database is out of order" in (said := capsys.readouterr().err) and "192.0.2.5" in said
    assert "checkpoint_capabilities" not in said  # a stranger's text must not get into the log


@pytest.fixture()
def doctor(live, monkeypatch, tmp_path):
    """Run the command the bootstrap names when `resume` fails, on a member's computer: it has no database."""
    live.store.checkpoint_storage_ready = lambda: True
    for name in ("DATABASE_URL", "AGENTLOOM_DB_HOST", "AGENTLOOM_DB_DRIVER", "AGENTLOOM_SESSION_LANE", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", live.url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", live.alice)
    monkeypatch.setenv("AGENTLOOM_AGENT_ID", "alice")

    def run(capsys, *more):
        code = cli.main(["doctor", "--json", *more])
        return code, {c["check"]: c for c in json.loads(capsys.readouterr().out)}

    return run


def test_doctor_asks_the_service_and_no_database(live, doctor, capsys):
    code, checks = doctor(capsys)
    assert code == 0 and checks["session service"]["status"] == "ok" and live.url in checks["session service"]["detail"]
    assert not {"db config", "db connect", "migrations", "embeddings", "vector sidecar"} & set(checks)
    assert not live.store.calls  # it only asked


@pytest.mark.parametrize("change,says", [
    ({"AGENTLOOM_SESSION_TOKEN": "als_000000000000_" + "0" * 64}, "scripts/enroll_device.py --device"),
    ({"AGENTLOOM_SESSION_TOKEN": ""}, "AGENTLOOM_SESSION_TOKEN"),
    ({"AGENTLOOM_SESSION_URL": "http://127.0.0.1:1"}, "unreachable at http://127.0.0.1:1"),
    ({"AGENTLOOM_SESSION_URL": "sessions.example.com"}, "must start with https://"),
    ({"AGENTLOOM_AGENT_ID": "bob"}, "does not match"),
])
def test_doctor_names_why_the_service_would_not_take_the_work(live, doctor, capsys, monkeypatch, change, says):
    for name, value in change.items():
        monkeypatch.setenv(name, value)
    code, checks = doctor(capsys)
    assert code == 1 and checks["session service"]["status"] == "fail" and says in checks["session service"]["detail"]
    assert "0" * 64 not in json.dumps(checks)


def test_doctor_looks_at_this_machines_database_too_when_a_schema_is_named(doctor, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_database_checks", lambda group: [("migrations", "fail", group)])
    code, checks = doctor(capsys, "--group", "all")
    assert code == 1 and checks["session service"]["status"] == "ok" and checks["migrations"]["detail"] == "all"


def test_doctor_without_an_agent_id_blames_only_that(doctor, capsys, monkeypatch):
    monkeypatch.delenv("AGENTLOOM_AGENT_ID")
    code, checks = doctor(capsys)
    assert code == 1 and [c for c in checks if checks[c]["status"] == "fail"] == ["agent id"]


def test_doctor_says_when_the_access_names_no_computer(world, live, doctor, capsys, monkeypatch):
    world.service.device_lane_agents = frozenset({"*"})
    assert "names no computer" in doctor(capsys)[1]["session service"]["detail"]
    monkeypatch.setenv("AGENTLOOM_SESSION_LANE", "main")
    assert doctor(capsys)[0] == 0


def test_old_spooled_checkpoints_are_preserved_for_review(live, tmp_path):
    spool = Spool(tmp_path)
    spool.add({
        "identity": {"agent_id": "alice", "operator_id": "op", "workspace_key": "w", "lane": "default"},
        "checkpoint": {"next_action": "written offline", "decisions": ["d"], "host": HOST},
    })
    results = spool.flush(RemoteStore(live.url, live.alice))
    assert results[0]["status"] == "needs_review" and len(spool.entries()) == 1
    assert not live.store.calls


# --------------------------------------------------------------------------
# backend selection and the CLI
# --------------------------------------------------------------------------


def test_backend_is_local_unless_a_service_url_is_set(monkeypatch):
    from agentloom_runtime.session import store as local

    monkeypatch.delenv("AGENTLOOM_SESSION_URL", raising=False)
    assert backend.store.mode == "local"
    assert backend.store.resume is local.resume
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", "als_x_y")
    assert backend.store.mode == "remote"
    assert backend.store.resume is not local.resume
    assert backend.store.render_resume_pack is local.render_resume_pack  # pure: stays local
    assert backend.store.SessionInUseError is SessionInUseError
    with pytest.raises(backend.RemoteUnsupported):
        backend.store.set_transcript_title


def test_cli_spools_a_checkpoint_when_the_service_is_down(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", f"http://127.0.0.1:{_closed_port()}")
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", "als_000000000000_" + "0" * 64)
    monkeypatch.setenv("AGENTLOOM_SESSION_TIMEOUT", "2")
    monkeypatch.setenv("AGENTLOOM_SESSION_SPOOL", str(tmp_path))
    code = cli.main([
        "checkpoint", "--agent", "alice", "--workspace", "example.org/team/widget",
        "--next", "keep going", "--no-archive", "--no-vcs", "--path", str(tmp_path),
    ])
    assert code == 0
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    entry = json.loads(files[0].read_text(encoding="utf-8"))
    assert entry["identity"]["agent_id"] == "alice"
    assert entry["checkpoint"]["next_action"] == "keep going"
    assert "spooled" in capsys.readouterr().out


def test_cli_warns_and_continues_when_the_service_is_down(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", f"http://127.0.0.1:{_closed_port()}")
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", "als_000000000000_" + "0" * 64)
    monkeypatch.setenv("AGENTLOOM_SESSION_TIMEOUT", "2")
    code = cli.main(["resume", "--agent", "alice", "--workspace", "w", "--path", str(tmp_path)])
    assert code == 0 and "Continuing without session memory" in capsys.readouterr().err


def test_admin_rotate_issues_before_it_revokes(capsys):
    from agentloom_runtime.session import admin

    tokens = MemoryTokenStore()
    old_plain, old_row = tokens.issue("alice", note="laptop")
    assert admin.main(["token", "rotate", old_row.token_id, "--json"], tokens=tokens) == 0
    new = json.loads(capsys.readouterr().out)
    assert new["agent_id"] == "alice" and new["replaces"] == old_row.token_id
    assert verify(tokens, old_plain) == (None, "revoked")
    assert verify(tokens, new["token"])[0].agent_id == "alice"
    assert admin.main(["token", "list"], tokens=tokens) == 0
    listing = capsys.readouterr().out
    assert new["token"] not in listing and old_plain not in listing


def test_cli_stops_on_a_refused_token(live, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", live.url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", "als_000000000000_" + "0" * 64)
    code = cli.main(["resume", "--agent", "alice", "--workspace", "w", "--path", str(tmp_path)])
    assert code == 1 and "refused" in capsys.readouterr().err


# --------------------------------------------------------------------------
# store-level archive scoping and token redaction
# --------------------------------------------------------------------------


def test_a_scoped_archive_search_filters_by_transcript_owner_and_skips_channels(monkeypatch):
    from agentloom_runtime.session import store

    captured = {}

    def fake_rows(clauses, params, vector_columns, query, workspace_key):
        captured["clauses"], captured["params"] = list(clauses), list(params)
        return []

    monkeypatch.setattr(store, "_search_mode", lambda: "channels")
    monkeypatch.setattr(store, "_search_channels", lambda *a, **k: pytest.fail("channels bypass the agent filter"))
    monkeypatch.setattr(store, "_load_search_rows", fake_rows)
    store.search_archive("rain", workspace_key="w", agent_id="alice")
    assert any("SELECT transcript_id FROM session_transcripts WHERE agent_id = ?" in c for c in captured["clauses"])
    assert captured["params"][-1] == "alice"


def test_session_tokens_are_redacted_from_transcripts():
    from agentloom_runtime.session.transcript import redact

    fake = "_".join(["als", "0123456789ab", "f" * 64])  # shape only, never a real token
    for text in (f"my token is {fake}", f"AGENTLOOM_SESSION_TOKEN={fake}"):
        cleaned, hits = redact(text)
        assert fake not in cleaned and hits >= 1


def test_remote_positional_calls_match_the_local_store_signatures():
    import inspect

    from agentloom_runtime.session import store
    from agentloom_runtime.session.remote import positional_names

    for op in set(codec.OPERATIONS) - codec.SERVICE_ONLY:
        expected = tuple(
            p.name for p in inspect.signature(getattr(store, op)).parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        )
        assert positional_names(op) == expected, op
    assert positional_names("store_transcript")[:2] == ("doc", "workspace_key")


# --------------------------------------------------------------------------
# one clock: the database's (regression for the 2026-11-29 time-zone skew)
# --------------------------------------------------------------------------


class _FakeConn:
    """Captures SQL; answers SELECTs with one preset row."""

    def __init__(self, log, row=None):
        self.log, self.row = log, row

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), list(params or [])))
        return self

    def fetchone(self):
        return self.row

    def fetchall(self):
        return [self.row] if self.row else []

    def commit(self):
        pass

    def close(self):
        pass


def test_db_token_store_and_audit_write_times_with_the_database_clock(monkeypatch):
    from agentloom_runtime.session import tokens as tk

    log = []
    row = {"token_id": "abc", "agent_id": "alice", "secret_sha256": "x" * 64, "scopes": "agent",
           "created_at": None, "expires_at": None, "revoked_at": None, "last_used_at": None,
           "note": None, "db_clock": datetime(2026, 1, 1, 12, 0)}
    monkeypatch.setattr(tk, "connect", lambda: _FakeConn(log, row))
    store = tk.DbTokenStore()
    store.issue("alice", expires_days=14)
    store.revoke("abc")
    store.touch("abc")
    tk.DbAuditSink().record({"token_id": "abc", "agent_id": "alice", "op": "resume", "status": 200})
    writes = [(sql, params) for sql, params in log if not sql.startswith("SELECT")]
    assert len(writes) == 4
    for sql, params in writes:
        assert "CURRENT_TIMESTAMP" in sql, sql
        assert not any(isinstance(p, datetime) for p in params), (sql, params)
    assert "DATE_ADD(CURRENT_TIMESTAMP, INTERVAL ? DAY)" in writes[0][0] and 14 in writes[0][1]
    assert any("CURRENT_TIMESTAMP AS db_clock" in sql for sql, _ in log if sql.startswith("SELECT"))


def test_expiry_is_judged_by_the_store_clock_not_the_process_clock():
    """The service container ran on UTC, five hours ahead of the database."""
    store = MemoryTokenStore()
    token, row = store.issue("alice")
    process_now = datetime.now()
    # Process clock says valid; the store's clock says expired -> expired.
    row.expires_at, row.clock = process_now + timedelta(hours=3), process_now + timedelta(hours=3, minutes=1)
    assert verify(store, token) == (None, "expired")
    # Process clock (five hours ahead) says expired; the store's clock says valid -> valid.
    row.expires_at, row.clock = process_now - timedelta(hours=3), process_now - timedelta(hours=4)
    assert verify(store, token)[0].agent_id == "alice"


# --------------------------------------------------------------------------
# provenance: which device token wrote a checkpoint or transcript (issue #40)
# --------------------------------------------------------------------------


def _token_id(plaintext):
    return parse_token(plaintext)[0]


def _last(world, name):
    return next(kw for call, kw in reversed(world.store.calls) if call == name)


def test_the_service_stamps_the_writing_token_on_a_checkpoint(world):
    status, _ = world.service.handle(world.alice, "checkpoint", {"session_id": "s-alice", "next_action": "go"})
    assert status == 200
    assert _last(world, "checkpoint")["source_token_id"] == _token_id(world.alice)


def test_a_source_token_id_sent_by_the_client_is_ignored(world):
    forged = {"session_id": "s-alice", "next_action": "go", "source_token_id": "tok-of-somebody-else"}
    assert world.service.handle(world.alice, "checkpoint", forged)[0] == 200
    assert _last(world, "checkpoint")["source_token_id"] == _token_id(world.alice)
    # an operation that does not stamp must not fail on the extra argument either
    assert world.service.handle(world.alice, "resume", {"operator_id": "op", "workspace_key": "w",
                                                         "source_token_id": "forged"})[0] == 200
    assert "source_token_id" not in _last(world, "resume")


def test_the_admin_token_is_stamped_like_any_other(world):
    assert world.service.handle(world.admin, "checkpoint", {"session_id": "s-bob", "next_action": "x"})[0] == 200
    assert _last(world, "checkpoint")["source_token_id"] == _token_id(world.admin)


def test_each_device_token_of_one_person_is_told_apart(world):
    """Two tokens, one agent: the checkpoint names the token that wrote it, whatever host it reports."""
    laptop_b, _ = world.tokens.issue("alice", note="device:laptop-b")
    world.service.handle(world.alice, "checkpoint", {"session_id": "s-alice", "next_action": "a"})
    world.service.handle(laptop_b, "checkpoint", {"session_id": "s-alice", "next_action": "b"})
    stamped = [kw["source_token_id"] for call, kw in world.store.calls if call == "checkpoint"]
    assert stamped == [_token_id(world.alice), _token_id(laptop_b)] and stamped[0] != stamped[1]


def test_a_transcript_upload_is_stamped_and_a_forged_value_dropped(world):
    doc = TranscriptDocument(source_host="editor", source_ref="ref-1")
    args = codec.encode_args({"doc": doc, "workspace_key": "w", "session_id": "s-alice",
                              "source_token_id": "forged"})
    assert world.service.handle(world.alice, "store_transcript", args)[0] == 200
    assert _last(world, "store_transcript")["source_token_id"] == _token_id(world.alice)


def test_a_denied_call_writes_nothing_and_stamps_nothing(world):
    before = len(world.store.calls)
    assert world.service.handle(world.alice, "checkpoint", {"session_id": "s-bob", "next_action": "x"})[0] == 403
    assert len(world.store.calls) == before

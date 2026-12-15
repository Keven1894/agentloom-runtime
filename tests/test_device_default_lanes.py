"""Device default lanes: an omitted lane means ``dev/<device-id>`` for opted-in agents.

The device comes from the server's token table (a ``device:<id>`` note), so a
client cannot pick another device's lane by omission. Explicit lanes, including
an explicit ``default``, always win. Offline checkpoints freeze the lane the
service chose, so a replay cannot land elsewhere.
"""

from __future__ import annotations

import json
import os
import socket
import threading
from types import SimpleNamespace

import pytest

from agentloom_runtime.db import migrate
from agentloom_runtime.session import cli
from agentloom_runtime.session.codec import RemoteError
from agentloom_runtime.session.identity import device_lane_name, explicit_lane
from agentloom_runtime.session.remote import RemoteStore, Spool
from agentloom_runtime.session.service import SessionService, serve
from agentloom_runtime.session.tokens import (
    SCOPE_ADMIN,
    MemoryAuditSink,
    MemoryTokenStore,
    parse_device_id,
    verify,
)

WS = "example.invalid/team/repo"


def test_device_ids_come_only_from_a_device_note():
    assert parse_device_id("device:macbook-pro") == "macbook-pro"
    assert parse_device_id("device:Win_Desk.01 spare") == "win_desk.01"
    assert parse_device_id("laptop") is None
    assert parse_device_id("device:") is None
    assert parse_device_id("device:../etc") is None
    assert parse_device_id(None) is None
    assert device_lane_name("MacBook-Pro") == "dev/macbook-pro"
    with pytest.raises(ValueError):
        device_lane_name("a/b")


def test_an_omitted_lane_is_distinct_from_an_explicit_default(monkeypatch):
    monkeypatch.delenv("AGENTLOOM_SESSION_LANE", raising=False)
    assert explicit_lane(None) is None and explicit_lane("  ") is None
    assert explicit_lane("default") == "default"
    monkeypatch.setenv("AGENTLOOM_SESSION_LANE", "docs")
    assert explicit_lane(None) == "docs"


@pytest.fixture
def svc(tmp_path, monkeypatch):
    for key in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL", "AGENTLOOM_SESSION_URL", "AGENTLOOM_SESSION_TOKEN",
                "AGENTLOOM_SESSION_LANE", "AGENTLOOM_WORKSPACE", "AGENTLOOM_AGENT_ID", "AGENTLOOM_SESSION_MODE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    monkeypatch.setenv("AGENTLOOM_SWITCH_FILE", str(tmp_path / "no-switch.json"))
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("AGENTLOOM_SESSION_SPOOL", str(tmp_path / "spool"))
    migrate.apply_migrations("session")
    tokens = MemoryTokenStore()
    service = SessionService(tokens, MemoryAuditSink(), device_lane_agents=frozenset({"owner"}))
    server = serve(service, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    issue = lambda agent, note=None, **kw: tokens.issue(agent, note=note, **kw)[0]  # noqa: E731
    try:
        yield SimpleNamespace(url=url, tokens=tokens, service=service, issue=issue, tmp=tmp_path)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_the_service_resolves_each_device_to_its_own_lane(svc):
    a = RemoteStore(svc.url, svc.issue("owner", "device:laptop-a"))
    b = RemoteStore(svc.url, svc.issue("owner", "device:desktop-b"))
    sa, _ = a.open_session("owner", "op", WS, lane=None)
    sb, _ = b.open_session("owner", "op", WS, lane=None)
    assert (sa.lane, sb.lane) == ("dev/laptop-a", "dev/desktop-b")
    assert sa.session_id != sb.session_id
    assert a.resume("owner", "op", WS, lane=None, peek=True).session.session_id == sa.session_id


def test_explicit_lanes_win_including_default(svc):
    a = RemoteStore(svc.url, svc.issue("owner", "device:laptop-a"))
    assert a.open_session("owner", "op", WS, lane="sprint-7")[0].lane == "sprint-7"
    assert a.open_session("owner", "op", WS, lane="default")[0].lane == "default"


def test_a_token_without_a_device_cannot_use_an_omitted_lane(svc):
    unknown = RemoteStore(svc.url, svc.issue("owner", "spare token"))
    for call in (lambda: unknown.open_session("owner", "op", WS, lane=None),
                 lambda: unknown.resume("owner", "op", WS, lane=None)):
        with pytest.raises(RemoteError, match="device_identity_required"):
            call()
    # It never fell back to the shared lane, and an explicit lane still works.
    assert unknown.resume("owner", "op", WS, lane="default") is None
    assert unknown.open_session("owner", "op", WS, lane="task")[0].lane == "task"


def test_agents_not_opted_in_keep_the_shared_default(svc):
    partner = RemoteStore(svc.url, svc.issue("partner", "device:laptop-a"))
    assert partner.open_session("partner", "op", WS, lane=None)[0].lane == "default"


def test_an_admin_cannot_resolve_another_agents_device_lane(svc):
    admin = RemoteStore(svc.url, svc.issue("keeper", "device:laptop-a", scopes=frozenset({SCOPE_ADMIN})))
    with pytest.raises(RemoteError, match="device_identity_required"):
        admin.call("resume", agent_id="owner", operator_id="op", workspace_key=WS, lane=None)


def test_a_rotated_token_for_the_same_device_keeps_the_lane(svc):
    first = RemoteStore(svc.url, svc.issue("owner", "device:laptop-a"))
    session, _ = first.open_session("owner", "op", WS, lane=None)
    rotated = RemoteStore(svc.url, svc.issue("owner", "device:laptop-a"))
    assert rotated.resume("owner", "op", WS, lane=None, peek=True).session.session_id == session.session_id


def test_without_opt_in_nothing_changes(tmp_path):
    tokens = MemoryTokenStore()
    service = SessionService(tokens, MemoryAuditSink(), store=SimpleNamespace())
    token, _ = tokens.issue("owner", note="device:laptop-a")
    principal = verify(tokens, token)[0]
    assert service.default_lane(principal, "owner") == "default"


# -- the CLI against a live service ------------------------------------------------


def _cli(svc, monkeypatch, token, *argv):
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", svc.url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", token)
    monkeypatch.setenv("AGENTLOOM_SESSION_TIMEOUT", "2")
    return cli.main([*argv, "--agent", "owner", "--operator", "op", "--workspace", WS, "--path", str(svc.tmp)])


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_cli_checkpoint_and_resume_use_the_device_lane(svc, monkeypatch, capsys):
    token = svc.issue("owner", "device:laptop-a")
    assert _cli(svc, monkeypatch, token, "checkpoint", "--next", "write tests", "--no-archive", "--no-vcs") == 0
    assert _cli(svc, monkeypatch, token, "resume", "--json") == 0
    pack = json.loads(capsys.readouterr().out.split("\n", 1)[1])
    assert pack["session"]["lane"] == "dev/laptop-a"
    assert pack["checkpoint"]["next_action"] == "write tests"
    # The old shared lane is untouched and still reachable by name.
    assert _cli(svc, monkeypatch, token, "resume", "--lane", "default", "--json") == 0
    assert capsys.readouterr().out.strip() == "null"


def test_an_offline_checkpoint_is_frozen_to_the_lane_the_service_chose(svc, monkeypatch, capsys):
    token = svc.issue("owner", "device:laptop-a")
    assert _cli(svc, monkeypatch, token, "checkpoint", "--next", "online", "--no-archive", "--no-vcs") == 0
    assert _cli(svc, monkeypatch, token, "resume") == 0
    capsys.readouterr()

    # The service goes away; the checkpoint is spooled with the concrete lane.
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", f"http://127.0.0.1:{_closed_port()}")
    code = cli.main(["checkpoint", "--agent", "owner", "--operator", "op", "--workspace", WS,
                     "--path", str(svc.tmp), "--next", "offline", "--no-archive", "--no-vcs"])
    assert code == 0
    spool = Spool()
    [path] = spool.entries()
    entry = json.loads(path.read_text(encoding="utf-8"))
    assert entry["identity"]["lane"] == "dev/laptop-a"
    assert entry["session_id"]

    # Replayed later with another device's token, it still lands in laptop-a's lane.
    other = RemoteStore(svc.url, svc.issue("owner", "device:desktop-b"))
    [result] = spool.flush(other)
    assert result["status"] == "saved"
    pack = other.resume("owner", "op", WS, lane="dev/laptop-a", peek=True)
    assert pack.checkpoint["next_action"] == "offline"
    assert other.resume("owner", "op", WS, lane=None, peek=True) is None


def test_an_offline_checkpoint_before_any_resume_is_resolved_by_the_same_device(svc, monkeypatch):
    token = svc.issue("owner", "device:laptop-a")
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", f"http://127.0.0.1:{_closed_port()}")
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", token)
    monkeypatch.setenv("AGENTLOOM_SESSION_TIMEOUT", "2")
    assert cli.main(["checkpoint", "--agent", "owner", "--operator", "op", "--workspace", WS,
                     "--path", str(svc.tmp), "--next", "first", "--no-archive", "--no-vcs"]) == 0
    spool = Spool()
    [path] = spool.entries()
    assert json.loads(path.read_text(encoding="utf-8"))["identity"]["lane"] is None
    remote = RemoteStore(svc.url, token)
    [result] = spool.flush(remote)
    assert result["status"] == "saved"
    assert remote.resume("owner", "op", WS, lane="dev/laptop-a", peek=True).checkpoint["next_action"] == "first"


def test_legacy_spool_entries_without_a_lane_still_go_to_default(svc):
    token = svc.issue("owner", "device:laptop-a")
    spool = Spool()
    spool.add({"identity": {"agent_id": "owner", "operator_id": "op", "workspace_key": WS},
               "checkpoint": {"next_action": "from an old client"}})
    remote = RemoteStore(svc.url, token)
    [result] = spool.flush(remote)
    assert result["status"] == "saved"
    assert remote.resume("owner", "op", WS, lane="default", peek=True).checkpoint["next_action"] == "from an old client"


def test_an_old_client_that_always_sends_default_is_unaffected(svc):
    remote = RemoteStore(svc.url, svc.issue("owner", "device:laptop-a"))
    session, _ = remote.open_session("owner", "op", WS, lane="default")
    assert session.lane == "default"

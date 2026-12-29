"""Tests for optional server-resolved device default lanes (D3)."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from types import SimpleNamespace

import pytest

from agentloom_runtime.db import DatabaseSettings, migrate
from agentloom_runtime.session import cli, elsewhere, mcp as mcp_mod
from agentloom_runtime.session.codec import RemoteError, RemoteUnavailable
from agentloom_runtime.session.identity import HostContext, device_lane_name, explicit_lane
from agentloom_runtime.session.remote import RemoteStore, Spool, checkpoint_event
from agentloom_runtime.session.service import SessionService, serve
from agentloom_runtime.session.tokens import MemoryAuditSink, MemoryTokenStore, SCOPE_ADMIN, parse_device_id


def test_parse_device_id_and_device_lane_name():
    assert parse_device_id("device:macbook-pro") == "macbook-pro"
    assert parse_device_id("device:Win_Workstation.01 (desk)") == "win_workstation.01"
    assert parse_device_id("unlabeled token") is None
    assert parse_device_id("device:../bad") is None
    assert device_lane_name("Workstation-A") == "dev/workstation-a"
    with pytest.raises(ValueError):
        device_lane_name("bad/slash")


def test_explicit_lane_distinguishes_omitted_from_explicit_default(monkeypatch):
    monkeypatch.delenv("AGENTLOOM_SESSION_LANE", raising=False)
    assert explicit_lane(None) is None
    assert explicit_lane("") is None
    assert explicit_lane("default") == "default"
    assert explicit_lane("task-alpha") == "task-alpha"
    monkeypatch.setenv("AGENTLOOM_SESSION_LANE", "pinned-lane")
    assert explicit_lane(None) == "pinned-lane"


@pytest.fixture
def env_service(tmp_path, monkeypatch):
    for key in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL", "AGENTLOOM_SESSION_URL", "AGENTLOOM_SESSION_TOKEN",
                "AGENTLOOM_SESSION_LANE", "AGENTLOOM_WORKSPACE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "d3.db"))
    monkeypatch.setenv("AGENTLOOM_SESSION_SPOOL", str(tmp_path / "spool"))
    migrate.apply_migrations("session")
    # the service of this process has its database here; a computer that uses it has a file of its own, or none
    monkeypatch.setattr(elsewhere, "get_database_settings", lambda: DatabaseSettings("sqlite", path=str(tmp_path / "own.db")))

    tokens = MemoryTokenStore()
    device_map: dict[str, str] = {}

    def resolve_device(principal):
        return device_map.get(principal.token_id) or principal.device_id

    service = SessionService(
        tokens,
        MemoryAuditSink(),
        guarded_agents=frozenset({"owner"}),
        device_lane_agents=frozenset({"owner"}),
        device_resolver=resolve_device,
    )
    server = serve(service, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield SimpleNamespace(url=url, tokens=tokens, service=service, device_map=device_map, tmp=tmp_path)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_opt_in_device_lanes_explicit_override_unknown_stop_and_legacy_default(env_service):
    url, tokens = env_service.url, env_service.tokens
    tok_dev_a, _ = tokens.issue("owner", note="device:workstation-a")
    tok_dev_b, _ = tokens.issue("owner", note="device:workstation-b")
    tok_unknown, _ = tokens.issue("owner", note="unmapped token")
    tok_legacy_agent, _ = tokens.issue("legacy-agent", note="no device needed")
    tok_admin, _ = tokens.issue("admin", scopes=frozenset({SCOPE_ADMIN}))

    rem_a = RemoteStore(url, tok_dev_a)
    rem_b = RemoteStore(url, tok_dev_b)
    rem_unk = RemoteStore(url, tok_unknown)
    rem_leg = RemoteStore(url, tok_legacy_agent)
    rem_adm = RemoteStore(url, tok_admin)

    # 1. Opt-out legacy agent keeps shared default when lane is omitted
    leg_caps = rem_leg.require_checkpoint_events("legacy-agent")
    assert leg_caps["default_lane_policy"] == "shared" and leg_caps["default_lane"] == "default"
    leg_sess, _ = rem_leg.open_session("legacy-agent", "op", "example.invalid/repo", lane=None)
    assert leg_sess.lane == "default"

    # 2. Opt-in agent resolves omitted lane to dev/<stable-device-id> per device
    caps_a = rem_a.require_checkpoint_events("owner")
    assert caps_a["default_lane_policy"] == "device" and caps_a["default_lane"] == "dev/workstation-a"
    sess_a, _ = rem_a.open_session("owner", "op", "example.invalid/repo", lane=None)
    sess_b, _ = rem_b.open_session("owner", "op", "example.invalid/repo", lane=None)
    assert sess_a.lane == "dev/workstation-a"
    assert sess_b.lane == "dev/workstation-b"
    assert sess_a.session_id != sess_b.session_id

    # 3. Explicit task lane AND explicit "default" always win over device default lane
    task_sess, _ = rem_a.open_session("owner", "op", "example.invalid/repo", lane="sprint-7")
    assert task_sess.lane == "sprint-7"
    explicit_def, _ = rem_a.open_session("owner", "op", "example.invalid/repo", lane="default")
    assert explicit_def.lane == "default"

    # 4. Unknown device stops (fail closed) when lane is omitted — never silently uses "default"
    caps_unk = rem_unk.require_checkpoint_events("owner")
    assert caps_unk["default_lane_policy"] == "device" and caps_unk["default_lane"] is None
    with pytest.raises(RemoteError, match="device_identity_required"):
        rem_unk.open_session("owner", "op", "example.invalid/repo", lane=None)
    with pytest.raises(RemoteError, match="device_identity_required"):
        rem_unk.resume("owner", "op", "example.invalid/repo", lane=None)
    # Explicit lane still works for the unmapped token
    unk_explicit, _ = rem_unk.open_session("owner", "op", "example.invalid/repo", lane="explicit-task")
    assert unk_explicit.lane == "explicit-task"

    # 5. Cross-agent / admin capability query does not leak owner's private device lane
    adm_caps = rem_adm.call("checkpoint_capabilities", agent_id="owner")
    assert adm_caps["default_lane_policy"] == "device"
    assert "default_lane" not in adm_caps


def test_host_rename_and_token_rotation_stay_on_same_device_lane(env_service, monkeypatch, capsys):
    url, tokens, dev_map = env_service.url, env_service.tokens, env_service.device_map
    tok_v1, row_v1 = tokens.issue("owner", note="first token")
    dev_map[row_v1.token_id] = "laptop-42"

    monkeypatch.setenv("AGENTLOOM_SESSION_URL", url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", tok_v1)
    monkeypatch.setenv("AGENTLOOM_AGENT_ID", "owner")
    monkeypatch.setenv("AGENTLOOM_OPERATOR_ID", "op")
    monkeypatch.setenv("AGENTLOOM_WORKSPACE", "example.invalid/repo")
    monkeypatch.setattr(
        cli,
        "detect_host_context",
        lambda *_: HostContext(host_hint="old-hostname.local", ide_hint="cursor", workspace_path_hint="/tmp/a"),
    )

    assert cli.main(["checkpoint", "--next", "before rotation", "--no-vcs", "--json"]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["status"] == "saved"
    assert out1["session_id"]

    # Rotate credential AND rename host: new token maps to the same stable device_id
    tokens.revoke(row_v1.token_id)
    tok_v2, row_v2 = tokens.issue("owner", note="rotated token")
    dev_map[row_v2.token_id] = "laptop-42"
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", tok_v2)
    monkeypatch.setattr(
        cli,
        "detect_host_context",
        lambda *_: HostContext(host_hint="renamed-on-wifi.local", ide_hint="vscode", workspace_path_hint="/tmp/b"),
    )

    assert cli.main(["resume", "--json"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["session"]["session_id"] == out1["session_id"]
    assert resumed["session"]["lane"] == "dev/laptop-42"
    assert resumed["checkpoint"]["next_action"] == "before rotation"

    # MCP with omitted lane also resolves to dev/laptop-42
    monkeypatch.setattr(
        mcp_mod,
        "detect_host_context",
        lambda *_: HostContext(host_hint="renamed-on-wifi.local", ide_hint="vscode", workspace_path_hint="/tmp/b"),
    )
    mcp_text = mcp_mod.tool_session_get_checkpoint({})
    assert "before rotation" in mcp_text


def test_offline_replay_pins_device_lane_across_token_rotation_and_other_device(env_service, monkeypatch, capsys):
    url, tokens = env_service.url, env_service.tokens
    tok_a1, row_a1 = tokens.issue("owner", note="device:mac-1")
    tok_a2, _ = tokens.issue("owner", note="device:mac-1")
    tok_b, _ = tokens.issue("owner", note="device:win-2")
    spool_dir = env_service.tmp / "spool-mac-1"

    monkeypatch.setenv("AGENTLOOM_SESSION_URL", url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", tok_a1)
    monkeypatch.setenv("AGENTLOOM_SESSION_SPOOL", str(spool_dir))
    monkeypatch.setenv("AGENTLOOM_AGENT_ID", "owner")
    monkeypatch.setenv("AGENTLOOM_OPERATOR_ID", "op")
    monkeypatch.setenv("AGENTLOOM_WORKSPACE", "example.invalid/repo")

    # Online baseline + resume on omitted lane -> resolves to dev/mac-1
    assert cli.main(["checkpoint", "--next", "online C0", "--no-vcs", "--json"]) == 0
    c0_out = json.loads(capsys.readouterr().out)
    assert cli.main(["resume", "--json"]) == 0
    r0 = json.loads(capsys.readouterr().out)
    assert r0["session"]["lane"] == "dev/mac-1"

    # Go offline and checkpoint with omitted lane -> spooled entry MUST pin dev/mac-1
    with monkeypatch.context() as patch:
        def offline(*_a, **_k):
            raise RemoteUnavailable("synthetic offline")

        patch.setattr(RemoteStore, "require_checkpoint_events", offline)
        assert cli.main(["checkpoint", "--next", "offline C1 on mac-1", "--no-vcs", "--json"]) == 0
        sp_out = json.loads(capsys.readouterr().out)
        assert sp_out["status"] == "queued"

    spool = Spool(spool_dir)
    entry_path, = spool.entries()
    entry = json.loads(entry_path.read_text(encoding="utf-8"))
    assert entry["target"]["lane"] == "dev/mac-1"
    assert entry["identity"]["lane"] == "dev/mac-1"
    assert entry["checkpoint"]["expected_checkpoint_id"] == c0_out["checkpoint_id"]

    # Rotate mac-1 token and flush (even using a different token for the same agent): replay stays on dev/mac-1
    tokens.revoke(row_a1.token_id)
    flushed = spool.flush(RemoteStore(url, tok_a2))
    assert flushed[0]["status"] == "saved"
    res_mac = RemoteStore(url, tok_a2).resume("owner", "op", "example.invalid/repo", lane=None, peek=True)
    assert res_mac.session.lane == "dev/mac-1"
    assert res_mac.checkpoint["next_action"] == "offline C1 on mac-1"
    # win-2 device lane remains completely separate (no session created there)
    assert RemoteStore(url, tok_b).resume("owner", "op", "example.invalid/repo", lane=None, peek=True) is None


def test_service_command_line_opts_agents_into_device_lanes(monkeypatch):
    from agentloom_runtime.session import service as service_mod

    built = {}

    class _Server:
        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def fake_serve(svc, host, port):
        built["service"] = svc
        return _Server()

    monkeypatch.setattr("agentloom_runtime.config.load_env", lambda *a, **k: None)
    monkeypatch.setattr("agentloom_runtime.db.get_database_settings", lambda: SimpleNamespace(driver="mysql"))
    monkeypatch.setattr("agentloom_runtime.session.tokens.DbTokenStore", MemoryTokenStore)
    monkeypatch.setattr("agentloom_runtime.session.tokens.DbAuditSink", MemoryAuditSink)
    monkeypatch.setattr(service_mod, "serve", fake_serve)

    assert service_mod.main(["--device-lane-agent", "Agent-A", "--device-lane-agent", "agent-b"]) == 0
    assert built["service"].device_lane_agents == frozenset({"agent-a", "agent-b"})

    assert service_mod.main([]) == 0
    assert built["service"].device_lane_agents == frozenset()


def test_a_new_computer_is_told_where_the_work_stopped(env_service, monkeypatch, capsys, tmp_path):
    """An empty device lane must not read as "no history" when the person worked on another computer."""
    from agentloom_runtime.session import mcp

    first, _ = env_service.tokens.issue("owner", note="device:laptop")
    second, _ = env_service.tokens.issue("owner", note="device:desktop")
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", env_service.url)
    who = ["--agent", "owner", "--operator", "op", "--workspace", "example.invalid/repo", "--path", str(tmp_path)]

    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", first)
    assert cli.main(["resume", *who]) == 0
    assert "No previous session found" in capsys.readouterr().out
    assert cli.main(["checkpoint", *who, "--next", "Order the adapter", "--no-archive", "--no-vcs"]) == 0

    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", second)
    capsys.readouterr()
    assert cli.main(["resume", *who]) == 0
    said = capsys.readouterr().out
    assert "dev/laptop" in said and "Order the adapter" in said and "resume --lane dev/laptop" in said
    told = mcp.tool_session_get_checkpoint({"agent_id": "owner", "operator_id": "op",
                                            "workspace_key": "example.invalid/repo"})
    assert "resume --lane dev/laptop" in told
    assert cli.main(["resume", *who, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) is None

    assert cli.main(["resume", *who, "--lane", "dev/laptop"]) == 0
    assert "Order the adapter" in capsys.readouterr().out


def test_back_at_the_first_computer_newer_work_elsewhere_is_named(env_service, monkeypatch, capsys, tmp_path):
    """Each computer has its own lane, so its last checkpoint is not always the person's last."""
    from agentloom_runtime.db import connect

    who = ["--agent", "owner", "--operator", "op", "--workspace", "example.invalid/repo", "--path", str(tmp_path)]
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", env_service.url)
    tokens = {name: env_service.tokens.issue("owner", note=f"device:{name}")[0] for name in ("laptop", "desktop")}

    def on(name, *command):
        monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", tokens[name])
        capsys.readouterr()
        assert cli.main([command[0], *who, *command[1:]]) == 0
        return capsys.readouterr().out

    def save(name, text, *more):
        on(name, "checkpoint", "--next", text, "--no-archive", "--no-vcs", *more)

    save("laptop", "Ask for the price")
    assert "newer:" not in on("laptop", "resume")
    conn = connect()  # that was yesterday
    conn.execute("UPDATE agent_sessions SET updated_at = datetime(updated_at, '-20 hours'), last_checkpoint_at = "
                 "datetime(last_checkpoint_at, '-20 hours')")
    conn.commit()
    conn.close()
    save("desktop", "Send the offer")
    said = on("laptop", "resume")
    assert "Ask for the price" in said and "To continue that: agentloom-session resume --lane dev/desktop" in said
    assert "newer:" not in on("desktop", "resume")
    save("desktop", "A line of its own", "--lane", "price-list")
    assert "newer:" not in on("desktop", "resume") and "newer:" not in on("desktop", "resume", "--lane", "price-list")


def test_without_an_operator_name_work_is_found_under_the_one_it_was_saved_with(env_service, monkeypatch, capsys, tmp_path):
    """Without AGENTLOOM_OPERATOR_ID the operator is the login name, which differs between computers."""
    who = ["--agent", "owner", "--workspace", "example.invalid/repo", "--path", str(tmp_path)]
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", env_service.url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", env_service.tokens.issue("owner", note="device:laptop")[0])
    assert cli.main(["checkpoint", *who, "--operator", "ana.example", "--next", "Order the adapter", "--no-archive", "--no-vcs"]) == 0
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", env_service.tokens.issue("owner", note="device:desktop")[0])
    capsys.readouterr()
    # an operator somebody chose may be another person: that work is not offered as theirs
    assert cli.main(["resume", *who, "--operator", "ben"]) == 0 and "No previous session" in capsys.readouterr().out
    monkeypatch.setenv("AGENTLOOM_OPERATOR_ID", "ben")
    assert cli.main(["resume", *who]) == 0 and "No previous session" in capsys.readouterr().out

    monkeypatch.delenv("AGENTLOOM_OPERATOR_ID")
    monkeypatch.setenv("USERNAME", "ana")
    assert cli.main(["resume", *who]) == 0
    said = capsys.readouterr().out
    assert "Order the adapter" in said and "Is that you? Set AGENTLOOM_OPERATOR_ID=ana.example" in said
    assert "resume --lane dev/laptop --operator ana.example" in said
    assert cli.main(["resume", *who, "--lane", "dev/laptop", "--operator", "ana.example"]) == 0
    assert "Order the adapter" in capsys.readouterr().out


def test_what_this_computer_did_before_it_was_registered_is_told_until_the_first_checkpoint(env_service, monkeypatch, capsys, tmp_path):
    """Somebody who worked alone joins a team: the service does not know that work, a file on this computer does."""
    from agentloom_runtime.session import mcp

    service_db, own_file = os.environ["AGENTLOOM_DB_PATH"], tmp_path / "own.db"
    who = ["--agent", "owner", "--workspace", "example.invalid/repo", "--path", str(tmp_path)]
    monkeypatch.delenv("AGENTLOOM_OPERATOR_ID", raising=False)
    monkeypatch.setenv("USER", "nana")
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(own_file))
    migrate.apply_migrations("session")
    assert cli.main(["checkpoint", *who, "--next", "Ask the mill for the prices", "--decision", "Rye only on Fridays",
                     "--no-archive", "--no-vcs"]) == 0
    before = own_file.read_bytes()

    # registered: the service, and a name for the operator
    monkeypatch.setenv("AGENTLOOM_DB_PATH", service_db)
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", env_service.url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", env_service.tokens.issue("owner", note="device:laptop")[0])
    monkeypatch.setenv("AGENTLOOM_OPERATOR_ID", "owner")

    def resume(*more):
        capsys.readouterr()
        assert cli.main(["resume", *who, *more]) == 0
        return capsys.readouterr().out

    said = resume()
    assert "Ask the mill for the prices" in said and "Rye only on Fridays" in said and "No previous session" not in said
    told = mcp.tool_session_get_checkpoint({"agent_id": "owner", "workspace_key": "example.invalid/repo"})
    assert "Ask the mill for the prices" in told
    assert "Ask the mill" not in resume("--lane", "price-list") and "Ask the mill" not in resume("--agent", "owner", "--workspace", "x/y")
    assert own_file.read_bytes() == before, "only read"

    assert cli.main(["checkpoint", *who, "--next", "Bake", "--no-archive", "--no-vcs"]) == 0
    assert "Ask the mill" not in resume()


def test_the_earlier_work_of_another_folder_is_not_told_as_this_ones(env_service, monkeypatch, capsys, tmp_path):
    service_db, own_file = os.environ["AGENTLOOM_DB_PATH"], tmp_path / "own.db"
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(own_file))
    migrate.apply_migrations("session")
    for folder in (a, b):
        assert cli.main(["checkpoint", "--agent", "owner", "--path", str(folder), "--next", f"Go on in {folder.name}",
                         "--no-archive", "--no-vcs"]) == 0
    monkeypatch.setenv("AGENTLOOM_DB_PATH", service_db)
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", env_service.url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", env_service.tokens.issue("owner", note="device:laptop")[0])
    monkeypatch.chdir(a)

    def resume(*where):
        capsys.readouterr()
        assert cli.main(["resume", "--agent", "owner", *where]) == 0
        out = capsys.readouterr().out
        return [name for name in "ab" if f"Go on in {name}" in out]

    # as they were called before they had a remote, and by the remote they have now
    for remote in (False, True):
        if remote:
            for folder in (a, b):
                for command in (["init", "-q"], ["remote", "add", "origin", f"https://example.com/x/{folder.name}-agent.git"]):
                    subprocess.run(["git", "-C", str(folder), *command], check=True)
        assert (resume(), resume("--path", str(a)), resume("--path", str(b))) == (["a"], ["a"], ["b"])
        assert resume("--workspace", "example.com/x/other") == []


def test_an_odd_or_missing_file_from_before_is_no_problem(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    for key in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    path = tmp_path / "local.db"
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(path))
    assert elsewhere.render_before("owner", "x/y") == "" and not path.exists()
    path.write_text("not a database")
    assert elsewhere.render_before("owner", "x/y") == ""
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "mysql")
    assert elsewhere.render_before("owner", "x/y") == ""

"""Session modes (active / incognito / dormant), read-only peek, and pinned workspace."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agentloom_runtime.session import cli, mcp as mcp_mod
from agentloom_runtime.session import mode as session_modes
from agentloom_runtime.session.store import ResumePack, SessionRecord


class Recorder:
    """Stands in for the store proxy; records every call and serves fixed answers."""

    def __init__(self, mode: str = "local"):
        self.mode = mode
        self.calls: list[tuple[str, dict]] = []

    def remote(self):
        return SimpleNamespace(destination="http://example.invalid:9999")

    def resolve_workspace_key(self, key):
        return key

    def resume(self, agent_id, operator_id, workspace_key, lane="default", host=None, peek=False):
        self.calls.append(("resume", {"workspace_key": workspace_key, "lane": lane, "peek": peek}))
        session = SessionRecord(
            session_id="s-1",
            agent_id=agent_id,
            operator_id=operator_id,
            workspace_key=workspace_key,
            lane=lane,
            status="open",
        )
        return ResumePack(session=session, checkpoint={"checkpoint_id": "c-1", "next_action": "n"})

    def detect_host_switch(self, pack, host_hint):
        return None

    def render_resume_pack(self, pack, current_host=None):
        return f"resume {pack.session.workspace_key}"

    def search_archive(self, query, **kw):
        self.calls.append(("search_archive", kw))
        return []

    def get_transcript_search_state(self, transcript_id):
        self.calls.append(("get_transcript_search_state", {"transcript_id": transcript_id}))
        return "lexical_ready"

    def __getattr__(self, name):
        def record(*args, **kw):
            self.calls.append((name, kw))
            return {}

        return record


@pytest.fixture
def env(monkeypatch, tmp_path):
    for var in (
        session_modes.MODE_ENV,
        session_modes.WORKSPACE_ENV,
        "AGENTLOOM_SESSION_URL",
        "AGENTLOOM_SESSION_TOKEN",
        "AGENTLOOM_SESSION_LANE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AGENTLOOM_AGENT_ID", "alpha")
    monkeypatch.setenv("AGENTLOOM_OPERATOR_ID", "op")
    monkeypatch.setenv("AGENTLOOM_SESSION_SPOOL", str(tmp_path / "spool"))
    monkeypatch.setattr(cli, "load_env", lambda *a, **k: None)
    monkeypatch.setattr(cli, "detect_workspace_key", lambda path=None: "example.invalid/me/project")
    monkeypatch.setattr(mcp_mod, "detect_workspace_key", lambda path=None: "example.invalid/me/project")
    monkeypatch.setattr(mcp_mod, "detect_host_context", lambda *a: SimpleNamespace(host_hint="h"))
    rec = Recorder()
    monkeypatch.setattr(cli, "store", rec)
    monkeypatch.setattr(mcp_mod, "store", rec)
    return SimpleNamespace(rec=rec, spool=tmp_path / "spool", set=monkeypatch.setenv, patch=monkeypatch)


def spool_files(path):
    return sorted(p.name for p in path.rglob("*")) if path.exists() else []


# --------------------------------------------------------------------------- mode parsing


def test_mode_defaults_and_fails_closed(env):
    assert session_modes.session_mode() == "active"
    env.set(session_modes.MODE_ENV, "Incognito")
    assert session_modes.session_mode() == "incognito"
    env.set(session_modes.MODE_ENV, "off")
    assert session_modes.session_mode() == "dormant"
    assert "treated as dormant" in session_modes.mode_problem()


# --------------------------------------------------------------------------- CLI


@pytest.mark.parametrize(
    "argv",
    [
        ["resume"],
        ["checkpoint", "--next", "x"],
        ["search", "q"],
        ["list"],
        ["open"],
        ["archive", "--host", "claude-code", "--ref", "r", "--source-path", "/tmp"],
        ["archive-status", "--id", "t-1"],
        ["park"],
    ],
)
def test_cli_dormant_sends_nothing(env, argv, capsys):
    env.set(session_modes.MODE_ENV, "dormant")
    assert cli.main(argv) == 3
    assert env.rec.calls == []
    assert "dormant" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["checkpoint", "--next", "x"],
        ["open"],
        ["archive", "--host", "claude-code", "--ref", "r", "--source-path", "/tmp"],
        ["index-pending"],
        ["park"],
        ["close"],
        ["title", "t"],
        ["index"],
        ["present", "--id", "t-1"],
        ["spool", "flush"],
        ["init"],
    ],
)
def test_cli_incognito_refuses_writes_and_external_models(env, argv, capsys):
    env.set(session_modes.MODE_ENV, "incognito")
    assert cli.main(argv) == 3
    assert env.rec.calls == []
    assert "incognito" in capsys.readouterr().err


def test_cli_incognito_allows_read_only_commands_without_side_effects(env):
    env.set(session_modes.MODE_ENV, "incognito")
    assert cli.main(["resume"]) == 0
    assert env.rec.calls == [
        ("resume", {"workspace_key": "example.invalid/me/project", "lane": "default", "peek": True})
    ]
    assert spool_files(env.spool) == []
    assert cli.main(["archive-status", "--id", "t-1"]) == 0
    assert env.rec.calls[-1] == ("get_transcript_search_state", {"transcript_id": "t-1"})


def test_cli_incognito_search_is_lexical_local_and_remote(env):
    env.set(session_modes.MODE_ENV, "incognito")
    assert cli.main(["search", "anything"]) == 0
    (name, kw), = env.rec.calls
    assert name == "search_archive" and kw["query_vec"] is None

    remote_rec = Recorder(mode="remote")
    env.patch.setattr(cli, "store", remote_rec)
    assert cli.main(["search", "anything"]) == 0
    (rname, rkw), = remote_rec.calls
    assert rname == "search_archive" and rkw["server_embed"] is False


def test_cli_peek_records_nothing_even_when_active(env):
    remote_rec = Recorder(mode="remote")
    env.patch.setattr(cli, "store", remote_rec)
    assert cli.main(["resume", "--peek"]) == 0
    assert remote_rec.calls[0][1]["peek"] is True
    assert spool_files(env.spool) == []
    assert cli.main(["resume"]) == 0  # active non-peek still remembers head for offline replay
    assert remote_rec.calls[1][1]["peek"] is False
    assert spool_files(env.spool) != []


def test_cli_workspace_pin(env):
    env.set(session_modes.WORKSPACE_ENV, "example.invalid/me/instance")
    assert cli.main(["resume", "--peek"]) == 0
    assert env.rec.calls[0][1]["workspace_key"] == "example.invalid/me/instance"
    assert cli.main(["resume", "--peek", "--workspace", "explicit/key"]) == 0
    assert env.rec.calls[1][1]["workspace_key"] == "explicit/key"


# --------------------------------------------------------------------------- MCP


def call(name, arguments=None, req_id=7):
    return mcp_mod.handle_request(
        {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
    )


def tools():
    return mcp_mod.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]


def test_mcp_dormant_offers_and_runs_nothing(env):
    env.set(session_modes.MODE_ENV, "dormant")
    assert tools() == []
    resp = call("session_get_checkpoint")
    assert resp["result"]["isError"] is True
    assert "dormant" in resp["result"]["content"][0]["text"]
    assert env.rec.calls == []


def test_mcp_incognito_reads_without_activity_or_embedding(env):
    env.set(session_modes.MODE_ENV, "incognito")
    assert {t["name"] for t in tools()} >= {"session_get_checkpoint", "session_search"}
    call("session_get_checkpoint")
    assert env.rec.calls[0] == (
        "resume",
        {"workspace_key": "example.invalid/me/project", "lane": "default", "peek": True},
    )
    call("session_search", {"query": "q"})
    assert env.rec.calls[1][0] == "search_archive" and env.rec.calls[1][1]["query_vec"] is None

    remote_rec = Recorder(mode="remote")
    env.patch.setattr(mcp_mod, "store", remote_rec)
    call("session_search", {"query": "q"})
    assert remote_rec.calls[0][0] == "search_archive" and remote_rec.calls[0][1]["server_embed"] is False


def test_mcp_active_still_records_activity(env):
    call("session_get_checkpoint")
    assert env.rec.calls[0][1]["peek"] is False


def test_mcp_workspace_pin(env):
    env.set(session_modes.WORKSPACE_ENV, "example.invalid/me/instance")
    call("session_get_checkpoint")
    assert env.rec.calls[0][1]["workspace_key"] == "example.invalid/me/instance"
    call("session_get_checkpoint", {"workspace_key": "explicit/key"})
    assert env.rec.calls[1][1]["workspace_key"] == "explicit/key"


# --------------------------------------------------------------------------- machine-wide switch


def write_switch(mode, until=None, raw=None):
    path = session_modes.switch_path()
    path.write_text(raw if raw is not None else json.dumps({"mode": mode, "until": until}), encoding="utf-8")
    return path


def test_switch_only_restricts(env):
    write_switch("incognito")
    assert session_modes.session_mode() == "incognito"
    env.set(session_modes.MODE_ENV, "dormant")
    assert session_modes.session_mode() == "dormant"  # stricter of env and switch
    env.set(session_modes.MODE_ENV, "active")
    write_switch("active")
    assert session_modes.session_mode() == "active"
    env.set(session_modes.MODE_ENV, "incognito")
    assert session_modes.session_mode() == "incognito"  # switch cannot loosen env


def test_switch_expires_and_fails_closed(env):
    write_switch("dormant", until=1.0)
    assert session_modes.session_mode() == "active"
    write_switch("dormant", until=4102444800)
    assert session_modes.session_mode() == "dormant"
    write_switch(None, raw="{not json")
    assert session_modes.session_mode() == "dormant"
    assert "malformed" in session_modes.mode_source()
    write_switch(None, raw='{"mode": "dormant", "until": true}')
    assert session_modes.session_mode() == "dormant"
    write_switch(None, raw='{"mode": "asleep"}')
    assert session_modes.session_mode() == "dormant"
    session_modes.switch_path().unlink()
    assert session_modes.session_mode() == "active"


def test_switch_takes_effect_on_a_running_mcp_server(env):
    assert tools() != []
    path = write_switch("dormant")
    assert tools() == []
    resp = call("session_get_checkpoint")
    assert resp["result"]["isError"] is True and "session switch (dormant)" in resp["result"]["content"][0]["text"]
    assert env.rec.calls == []
    path.unlink()
    assert tools() != []


def test_switch_incognito_banner_and_cli_refusal(env, capsys):
    write_switch("incognito")
    resp = call("session_get_checkpoint")
    assert resp["result"]["content"][0]["text"].startswith("[session memory incognito: session switch (incognito)")
    assert env.rec.calls[0][1]["peek"] is True
    assert cli.main(["checkpoint", "--next", "x"]) == 3
    assert "session switch (incognito)" in capsys.readouterr().err
    assert cli.main(["resume"]) == 0
    assert "session memory incognito" in capsys.readouterr().err


def test_concurrent_sessions_with_separate_switches_are_isolated(env, tmp_path):
    sw_a = tmp_path / "switch-a.json"
    sw_b = tmp_path / "switch-b.json"
    sw_a.write_text(json.dumps({"mode": "dormant", "until": None}), encoding="utf-8")

    env.set(session_modes.SWITCH_ENV, str(sw_a))
    assert session_modes.session_mode() == "dormant"
    assert tools() == []

    env.set(session_modes.SWITCH_ENV, str(sw_b))
    assert session_modes.session_mode() == "active"
    assert tools() != []

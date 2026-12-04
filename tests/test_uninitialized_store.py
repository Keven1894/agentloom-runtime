"""A configured but never initialized store says what to do, instead of a traceback.

Found by rehearsing a fresh clone of the AgentLoom reference instance: its
``.agentloom/local.db`` is git-ignored, so ``agentloom-session resume`` before
``agentloom-session init`` failed with ``sqlite3.OperationalError: no such
table: agent_sessions``.
"""

from __future__ import annotations

import os
import sqlite3

import pytest


@pytest.fixture
def fresh_store(tmp_path, monkeypatch):
    from agentloom_runtime import config

    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    monkeypatch.setattr(config, "_loaded", set())
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "local.db"))
    monkeypatch.setenv("AGENTLOOM_AGENT_ID", "fresh-agent")
    for var in ("DATABASE_URL", "AGENTLOOM_SESSION_URL"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


@pytest.mark.parametrize("command", [
    ["resume"],
    ["checkpoint", "--next", "first step"],
])
def test_a_command_on_an_uninitialized_store_says_to_run_init(fresh_store, capsys, command):
    from agentloom_runtime.session import cli

    code = cli.main(command + ["--path", str(fresh_store)])
    err = capsys.readouterr().err
    assert code == 2
    assert "agentloom-session init" in err and "agent_sessions" in err
    assert "Traceback" not in err


def test_after_init_the_same_command_works(fresh_store, capsys):
    from agentloom_runtime.session import cli

    assert cli.main(["init"]) == 0
    capsys.readouterr()
    assert cli.main(["resume", "--path", str(fresh_store)]) == 0
    assert "Starting fresh" in capsys.readouterr().out


def test_only_a_missing_table_is_translated(fresh_store, monkeypatch):
    """Any other database error still surfaces as itself."""
    from agentloom_runtime.session import cli

    def boom(args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cli, "cmd_resume", boom)  # build_parser() looks it up on each call
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        cli.main(["resume", "--path", str(fresh_store)])


def test_the_mysql_form_is_recognized():
    from agentloom_runtime.session.cli import _missing_table

    class FakeMySQLError(Exception):
        pass

    assert _missing_table(FakeMySQLError(1146, "Table 'envdb.agent_sessions' doesn't exist")) == "agent_sessions"
    wrapped = RuntimeError("query failed")
    wrapped.__cause__ = sqlite3.OperationalError("no such table: agent_checkpoints")
    assert _missing_table(wrapped) == "agent_checkpoints"
    assert _missing_table(ValueError("something else")) is None

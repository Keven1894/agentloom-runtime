"""Our programs talk UTF-8 through pipes, also where the system's own encoding is another one (Windows)."""

import io
import json
import os
import subprocess
import sys

import pytest

from agentloom_runtime import console

NEXT = "把新价目表发给 Ben → ok"


def pipes(monkeypatch, encoding, given=b""):
    for name, raw in (("stdin", given), ("stdout", b""), ("stderr", b"")):
        monkeypatch.setattr(sys, name, io.TextIOWrapper(io.BytesIO(raw), encoding=encoding, errors="backslashreplace" if name == "stderr" else "strict"))


@pytest.mark.parametrize("asked, always, wanted", [("", False, "utf-8"), ("cp936", False, "cp936"), ("cp936", True, "utf-8")])
def test_pipes_carry_utf8_unless_another_encoding_was_asked_for(monkeypatch, asked, always, wanted):
    monkeypatch.setenv("PYTHONIOENCODING", asked)
    pipes(monkeypatch, asked or "cp1252", "价目表\n".encode(wanted))
    console.use_utf8(always)
    assert sys.stdin.readline() == "价目表\n"
    print("价目表", end="")
    sys.stdout.flush()
    assert sys.stdout.buffer.getvalue() == "价目表".encode(wanted)
    assert sys.stderr.errors == "backslashreplace"  # a message about an error must not cause another one


def test_a_stream_that_is_not_there_or_not_text_is_left_alone(monkeypatch):
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(sys, "stdin", None)  # pythonw, a service
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    console.use_utf8()


def test_a_session_in_any_language_on_a_system_with_another_encoding(tmp_path):
    """The whole programs, started the way an editor starts them, where the pipes are Latin-1."""
    plain = {**os.environ, "PYTHONUTF8": "1", "AGENTLOOM_DB_DRIVER": "sqlite", "AGENTLOOM_AGENT_ID": "ana",
             "AGENTLOOM_OPERATOR_ID": "ana", "AGENTLOOM_ENV_FILE": os.devnull}
    for name in ("PYTHONIOENCODING", "AGENTLOOM_SESSION_URL", "DATABASE_URL", "AGENTLOOM_DB_PATH"):
        plain.pop(name, None)
    other = {**plain, "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "en_US.ISO8859-1"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    def run(env, module, *arguments, given=None):
        done = subprocess.run([sys.executable, "-m", f"agentloom_runtime.session.{module}", *arguments], cwd=tmp_path, env=env,
                              capture_output=True, input=given)
        assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
        return done.stdout.decode("utf-8")

    run(plain, "cli", "init")
    run(plain, "cli", "checkpoint", "--lane", "价目表", "--next", NEXT)
    assert NEXT in run(other, "cli", "resume")  # it names the lanes of this repository, with their next action
    ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "session_get_checkpoint", "arguments": {"lane": "价目表"}}}
    answer = json.loads(run(other, "mcp", given=(json.dumps(ask, ensure_ascii=False) + "\n").encode()))
    assert NEXT in answer["result"]["content"][0]["text"]

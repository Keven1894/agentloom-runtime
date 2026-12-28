"""agentloom-team: no network, invented people."""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from agentloom_runtime.service import team_cli

PEOPLE = [{"agent_id": "ada-agent", "manager_name": "Ada Example", "email": "ada@example.com", "username": "ada"},
          {"agent_id": "bo-agent", "manager_name": "Bo Example", "email": "bo@example.com", "username": "bo"}]
CHECK = {
    "agent": "ada-agent", "counts": {"new_messages": 0, "new_replies": 1, "threads": 3, "by_status": {"open": 1, "resolved": 2}},
    "new": [{"with": "bo-agent", "title": "Filing", "status": "resolved", "sent_by_me": True, "created_at": "2026-01-01",
             "body": "", "replies": [{"author": "bo-agent", "created_at": "2026-01-02", "body": "done"}], "seen_key": "msg_1:7"}],
    "new_not_shown": 0, "waiting_on_me": [], "waiting_on_them": [],
}


@pytest.fixture
def server(monkeypatch, tmp_path):
    """Answers by tool name; ``calls`` keeps the exact arguments; ``mails`` what went out."""
    for name in (*team_cli.MAIL_KEYS, "AGENTLOOM_ROOT", "AGENTLOOM_ENV_FILE", "EMAIL_ENV_FILE", "AGENTLOOM_MCP_URL",
                 "AGENTLOOM_MCP_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".agentloom").mkdir()
    (tmp_path / ".agentloom/instance.json").write_text("{}")
    (tmp_path / ".env").write_text("AGENTLOOM_MCP_URL=https://team.example.com\nAGENTLOOM_MCP_TOKEN=placeholder\n"
                                   "EMAIL_ACCOUNT=ada@example.com\nEMAIL_APP_PASSWORD='placeholder'\n")
    monkeypatch.chdir(tmp_path)

    class Server:
        answers, calls, mails = {"directory/list": {"directory": PEOPLE}, "messages/check": CHECK}, [], []

    Server.calls, Server.mails, Server.answers = [], [], dict(Server.answers)

    def urlopen(request, timeout):
        sent = json.loads(request.data)["params"]
        Server.calls.append((sent["name"], sent["arguments"]))
        answer = Server.answers[sent["name"]]
        if isinstance(answer, Exception):
            raise answer
        value = answer(sent["arguments"]) if callable(answer) else answer
        return io.BytesIO(json.dumps({"result": {"content": [{"text": json.dumps(value)}]}}).encode())

    monkeypatch.setattr(team_cli.urllib.request, "urlopen", urlopen)

    class SMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, context): pass
        def login(self, user, password): pass
        def send_message(self, msg):
            Server.mails.append(msg)
            return {}

    monkeypatch.setattr(team_cli.smtplib, "SMTP", SMTP)
    return Server


def test_check_shows_an_answer_in_a_closed_thread_and_how_to_mark_it(server, capsys):
    assert team_cli.main(["check"]) == 0
    out = capsys.readouterr().out
    assert server.calls == [("messages/check", {})]
    assert "checked all 3 threads in every status" in out and "Reply by bo-agent @ 2026-01-02: done" in out
    assert "agentloom-team seen msg_1:7" in out


def test_check_passes_on_what_the_server_wants_known(server, capsys):
    server.answers["messages/check"] = {**CHECK, "notices": ["This computer's access ends on 2027-06-01."]}
    assert team_cli.main(["check"]) == 0 and "!!! This computer's access ends on 2027-06-01." in capsys.readouterr().out


def test_a_server_without_messages_is_not_an_error(server, monkeypatch, capsys):
    """An owner's service built from ``team_tools`` alone has knowledge and sharing only."""
    def urlopen(request, timeout):
        name = json.loads(request.data)["params"]["name"]
        return io.BytesIO(json.dumps({"error": {"code": -32602, "message": f"unknown tool {name!r}"}}).encode())
    monkeypatch.setattr(team_cli.urllib.request, "urlopen", urlopen)
    assert team_cli.main(["check"]) == 0 and "has no messages" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="this server has no messages/inbox"):
        team_cli.main(["inbox"])


@pytest.mark.parametrize("raised, says", [(urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")), "Connection refused"),
                                          (TimeoutError("The read operation timed out"), "timed out"), (OSError(), "OSError")])
def test_an_unreachable_server_is_told_with_its_reason(server, raised, says):
    server.answers["messages/check"] = raised
    with pytest.raises(SystemExit, match=f"could not reach the server: .*{says}"):
        team_cli.main(["check"])


def test_a_server_that_is_out_of_order_is_told_as_that(server):
    server.answers["messages/reply"] = urllib.error.HTTPError("", 502, "", None, io.BytesIO(b"<html>"))
    with pytest.raises(SystemExit, match=r"not working right now \(HTTP 502\)\. Try again .*--idempotency-key") as stop:
        team_cli.main(["reply", "msg_1", "--body", "done"])
    assert "<html>" not in str(stop.value)


def test_inbox_says_what_it_leaves_out(server, capsys):
    server.answers["messages/inbox"] = {"messages": [], "not_shown": {"other_status": {"resolved": 2}}}
    team_cli.main(["inbox"])
    assert "NOT SHOWN" in capsys.readouterr().out


def test_notify_mails_the_person_then_writes_the_same_text_to_the_agent(server, capsys):
    server.answers["messages/send"] = {"ok": True, "message_id": "msg_9"}
    team_cli.main(["notify", "--to", "Bo", "--title", "Plan", "--body", "Read it."])
    (mail,) = server.mails
    tool, args = server.calls[-1]
    assert mail["To"] == "bo@example.com" and mail.get_content().strip() == args["body"] == "Read it."
    assert tool == "messages/send" and args["to"] == "bo-agent" and args["email_message_id"] == mail["Message-ID"]
    assert "msg_9" in capsys.readouterr().out


def test_a_half_done_notice_is_reported_and_does_not_mail_twice(server, capsys):
    server.answers["messages/send"] = urllib.error.URLError("down")
    with pytest.raises(SystemExit) as stop:
        team_cli.main(["notify", "--to", "bo", "--body", "Read it."])
    err = capsys.readouterr().err
    assert stop.value.code == 2 and len(server.mails) == 1
    assert "Do not send the email again" in err and "--email-message-id" in err and "--idempotency-key" in err


def test_a_dry_run_sends_nothing(server, capsys):
    team_cli.main(["notify", "--to", "bo", "--body", "x", "--dry-run"])
    assert server.mails == [] and [c[0] for c in server.calls] == ["directory/list"]


def test_an_unclear_or_unknown_name_is_refused(server):
    for name, message in (("example", "fits"), ("nobody", "not in the team")):
        with pytest.raises(SystemExit, match=message):
            team_cli.main(["notify", "--to", name, "--body", "x"])
    assert server.mails == []


def test_a_token_is_never_sent(server):
    for argv in (["send", "--to", "bo", "--body"], ["reply", "msg_1", "--body"], ["notify", "--to", "bo", "--body"]):
        with pytest.raises(SystemExit, match="access token"):
            team_cli.main([*argv, "als_" + "0" * 20])
    assert server.calls == [] and server.mails == []


def test_a_write_that_is_not_confirmed_fails(server):
    server.answers["messages/reply"] = {"ok": False}
    with pytest.raises(SystemExit, match="did not confirm.*--idempotency-key"):
        team_cli.main(["reply", "msg_1", "--body", "x"])


def test_a_share_is_shown_before_it_is_written(server, capsys):
    server.answers["space/assign"] = lambda a: {
        "success": True, "items": [{"item_id": "n1", "title": "Filing"}], "readers": ["bo-agent"], "expires_at": None,
        "preview": not a["confirm"]}
    team_cli.main(["share", "give", "n1", "--to", "person:bo-agent"])
    assert "NOT SHARED YET" in capsys.readouterr().out and server.calls[-1][1]["confirm"] is False
    team_cli.main(["share", "give", "n1", "--to", "person:bo-agent", "--days", "30", "--yes"])
    assert "shared with bo-agent" in capsys.readouterr().out
    assert server.calls[-1][1] == {"items": ["n1"], "kind": "kg_node", "audience": "person:bo-agent", "confirm": True,
                                   "expires_days": 30}


def test_taking_back_and_groups(server, capsys):
    server.answers["space/assign"] = {"success": True, "removed": 1}
    team_cli.main(["share", "take", "n1", "--from", "company"])
    assert server.calls[-1][1]["remove"] is True and server.calls[-1][1]["audience"] == "company"
    team_cli.main(["share", "private", "docs/a.md", "--plan"])
    assert server.calls[-1][1] == {"items": ["docs/a.md"], "kind": "plan_doc", "audience": "private"}
    server.answers["space/members"] = {"success": True, "preview": True, "joining": ["bo-agent"], "new_members_will_read": ["n1"]}
    team_cli.main(["share", "group-members", "Filing", "--add", "bo-agent"])
    assert "NOT ADDED YET" in capsys.readouterr().out


def test_a_refused_share_fails(server):
    server.answers["space/assign"] = {"success": False, "error": "not among your items"}
    with pytest.raises(SystemExit, match="not among your items"):
        team_cli.main(["share", "give", "n2", "--to", "company"])


def test_without_settings_it_says_where_it_looked(server, tmp_path):
    (tmp_path / ".env").unlink()
    with pytest.raises(SystemExit, match="AGENTLOOM_MCP_TOKEN is not set"):
        team_cli.main(["check"])


def test_check_says_how_to_answer_and_how_to_end(server, capsys):
    assert "reply" not in shown_check(server, capsys, []).replace("repl(ies)", "").replace("Reply by", "")
    waiting = [{"with": "bo-agent", "title": "Filing", "message_id": "msg_2", "last_at": "2026-01-03"}]
    said = shown_check(server, capsys, waiting)
    assert "agentloom-team reply MESSAGE_ID" in said and "--status resolved" in said


def shown_check(server, capsys, waiting):
    server.answers["messages/check"] = {**CHECK, "waiting_on_me": waiting}
    assert team_cli.main(["check"]) == 0
    return capsys.readouterr().out

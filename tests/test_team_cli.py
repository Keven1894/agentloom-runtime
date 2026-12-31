"""agentloom-team: no network, invented people."""

from __future__ import annotations

import io
import json
import smtplib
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
TEXTS = ["--context", "Read docs/plan.md, steps 1 to 4; step 3 is yours.", "--summary", "Please read the plan."]
NOTIFY = ["notify", "--to", "Bo", "--title", "Plan", *TEXTS]


@pytest.fixture
def server(monkeypatch, tmp_path):
    """Answers by tool name; ``calls`` keeps the exact arguments; ``mails`` what went out."""
    for name in (*team_cli.MAIL_KEYS, "AGENTLOOM_ROOT", "AGENTLOOM_ENV_FILE", "EMAIL_ENV_FILE", "AGENTLOOM_MCP_URL",
                 "AGENTLOOM_MCP_TOKEN", "AGENTLOOM_TEAM_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTLOOM_TEAM_OUTBOX", str(tmp_path / "outbox"))
    (tmp_path / ".agentloom").mkdir()
    (tmp_path / ".agentloom/instance.json").write_text("{}")
    (tmp_path / ".env").write_text("AGENTLOOM_MCP_URL=https://team.example.com\nAGENTLOOM_MCP_TOKEN=placeholder\n"
                                   "EMAIL_ACCOUNT=ada@example.com\nEMAIL_APP_PASSWORD='placeholder'\n")
    monkeypatch.chdir(tmp_path)

    class Server:
        answers, calls, mails = {
            "directory/list": {"caller": "ada-agent", "directory": PEOPLE}, "messages/check": CHECK,
            "messages/inbox": {"agent": "ada-agent", "messages": [
                {"message_id": "msg_1", "from_agent": "bo-agent", "to_agent": "ada-agent", "title": "Filing"}]},
            "messages/send": {"ok": True, "message_id": "msg_9"}, "messages/reply": {"ok": True, "message_id": "msg_1"}}, [], []
        mail_fails = None

    Server.calls, Server.mails, Server.answers = [], [], dict(Server.answers)
    Server.wrote = staticmethod(lambda: [c for c in Server.calls if c[0] in ("messages/send", "messages/reply")])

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
            if Server.mail_fails:
                raise Server.mail_fails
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
    with pytest.raises(SystemExit, match=r"not working right now \(HTTP 502\)\. Try again .*same command again") as stop:
        team_cli.main(["reply", "msg_1", *TEXTS])
    assert "<html>" not in str(stop.value)


def test_inbox_says_what_it_leaves_out(server, capsys):
    server.answers["messages/inbox"] = {"messages": [], "not_shown": {"other_status": {"resolved": 2}}}
    team_cli.main(["inbox"])
    assert "NOT SHOWN" in capsys.readouterr().out


@pytest.mark.parametrize("command", [NOTIFY, ["send", *NOTIFY[1:]], ["reply", "msg_1", *TEXTS]], ids=["notify", "send", "reply"])
def test_the_agent_gets_the_hand_off_and_the_person_the_summary(server, monkeypatch, capsys, command):
    order = []
    original = team_cli.Client.send_mail
    monkeypatch.setattr(team_cli.Client, "send_mail", lambda *a: (order.append(len(server.wrote())), original(*a))[1])
    team_cli.main(command)
    ((tool, args),), (mail,) = server.wrote(), server.mails
    assert order == [1]  # the message was written before the email went out
    assert args["body"] == TEXTS[1] and TEXTS[1] not in mail.get_content()
    assert mail["To"] == "bo@example.com" and mail.get_content().startswith("Please read the plan.\n")
    thread = "msg_1" if command[0] == "reply" else "msg_9"
    assert f"\n{thread}\n" in mail.get_content() and "ask your agent to reply" in mail.get_content()
    assert "Ada Example" in mail.get_content() and thread in capsys.readouterr().out
    if command[0] == "reply":
        assert mail["Subject"] == "Re: Filing" and tool == "messages/reply"
    else:
        assert mail["Subject"] == "Plan" and args["to"] == "bo-agent" and args["email_message_id"] == mail["Message-ID"]


@pytest.mark.parametrize("start", [["notify", "--to", "bo"], ["send", "--to", "bo"], ["reply", "msg_1"]], ids=["notify", "send", "reply"])
@pytest.mark.parametrize("texts, says", [
    (["--summary", "Short."], "--context is missing"), (["--context", "Long."], "--summary is missing"),
    (["--body", "Only one text."], "--summary is missing"), (["--context", "Long.", "--summary", "  "], "--summary is missing"),
    (["--context", "Same.", "--summary", "Same. "], "same text"), (["--context", "Long.", "--summary", "x" * 2001], "2001 characters"),
    (["--context", "als_" + "0" * 20, "--summary", "Short."], "access token"),
    (["--context", "Long.", "--summary", "als_" + "0" * 20], "access token")])
def test_without_two_good_texts_nothing_is_sent(server, start, texts, says):
    with pytest.raises(SystemExit, match=says):
        team_cli.main([*start, *texts])
    assert server.calls == [] and server.mails == []


def test_the_texts_can_come_from_files(server, tmp_path):
    (tmp_path / "c.md").write_text("The whole thing: für Bo", encoding="utf-8")
    (tmp_path / "s.md").write_text("Kurz: grün", encoding="utf-8")
    team_cli.main(["notify", "--to", "bo", "--context-file", "c.md", "--summary-file", "s.md"])
    assert server.wrote()[0][1]["body"] == "The whole thing: für Bo" and server.mails[0].get_content().startswith("Kurz: grün")
    for bad, says in ((["--context", "x", "--context-file", "c.md"], "not both"), (["--context-file", "none.md"], "cannot read none.md")):
        with pytest.raises(SystemExit, match=says):
            team_cli.main(["notify", "--to", "bo", "--summary", "y", *bad])


@pytest.mark.parametrize("answer", [urllib.error.URLError("down"), {"ok": False}], ids=["down", "not confirmed"])
def test_without_a_message_there_is_no_email_and_the_same_command_finishes_it(server, answer):
    good, server.answers["messages/send"] = server.answers["messages/send"], answer
    with pytest.raises(SystemExit, match="same command again"):
        team_cli.main(NOTIFY)
    assert server.mails == []
    server.answers["messages/send"] = good
    team_cli.main(NOTIFY)
    first, second = server.wrote()
    assert first == second and len(server.mails) == 1  # one idempotency key: the server writes it once


def test_the_same_command_again_sends_nothing(server, capsys):
    team_cli.main(NOTIFY)
    team_cli.main(NOTIFY)
    assert len(server.wrote()) == len(server.mails) == 1 and "already delivered" in capsys.readouterr().out
    team_cli.main([*NOTIFY[:-1], "Better words."])  # the hand-off is the same one
    assert len(server.wrote()) == len(server.mails) == 1
    team_cli.main(["notify", "--to", "bo", "--title", "Plan", "--context", "Another.", "--summary", "Another one."])
    assert len(server.wrote()) == len(server.mails) == 2


@pytest.mark.parametrize("failure", [smtplib.SMTPAuthenticationError(535, b"no"), TimeoutError("timed out")])
@pytest.mark.parametrize("again", [["resend"], NOTIFY], ids=["resend", "same command"])
def test_a_failed_email_is_marked_and_sent_once_later(server, tmp_path, capsys, failure, again):
    server.mail_fails = failure
    for _ in range(2):
        with pytest.raises(SystemExit) as stop:
            team_cli.main(NOTIFY)
        err = capsys.readouterr().err
        assert stop.value.code == 2 and "HALF DONE" in err and "agentloom-team resend" in err and "msg_9" in err
    notes = [args for tool, args in server.wrote() if tool == "messages/reply"]
    assert len(notes) == 1 and notes[0]["message_id"] == "msg_9" and notes[0]["body"].startswith("[email not sent] Bo Example")
    team_cli.main(["check"])
    assert '!!! The email to bo-agent for "Plan" (msg_9) did not go out' in capsys.readouterr().out
    server.mail_fails, server.calls[:] = None, []
    team_cli.main(again)
    assert len(server.mails) == 1 and "Please read the plan." in server.mails[0].get_content()
    assert server.wrote()[-1][1]["body"].startswith("[email sent]")
    team_cli.main(["resend"])
    team_cli.main(NOTIFY)
    assert len(server.mails) == 1
    (kept,) = (tmp_path / "outbox").iterdir()
    assert "Please read" not in kept.read_text() and kept.stat().st_mode & 0o077 == 0  # the text is gone once it is out


def test_a_title_of_two_lines_does_not_stop_the_email(server):
    server.answers["messages/inbox"]["messages"][0]["title"] = "Two\nlines"
    team_cli.main(["notify", "--to", "bo", "--title", "Two\nlines", *TEXTS])
    team_cli.main(["reply", "msg_1", *TEXTS])
    assert [m["Subject"] for m in server.mails] == ["Two lines", "Re: Two lines"]


def test_another_mail_account_does_not_make_it_another_message(server, tmp_path):
    good, server.answers["messages/send"] = server.answers["messages/send"], urllib.error.URLError("down")
    with pytest.raises(SystemExit):
        team_cli.main(NOTIFY)
    server.answers["messages/send"] = good
    (tmp_path / ".env").write_text((tmp_path / ".env").read_text().replace("ada@example.com", "robot@example.org"))
    team_cli.main(NOTIFY)
    first, second = server.wrote()
    assert first == second and server.mails[0]["Message-ID"] == first[1]["email_message_id"]


def test_an_email_that_waits_belongs_to_its_sender(server, capsys):
    server.mail_fails = OSError("no network")
    with pytest.raises(SystemExit):
        team_cli.main(NOTIFY)
    server.mail_fails = None
    server.answers["directory/list"] = {"caller": "bo-agent", "directory": PEOPLE}
    team_cli.main(["resend"])
    assert server.mails == [] and "no email is waiting" in capsys.readouterr().out


def test_when_the_note_fails_too_it_is_said_and_tried_again(server, capsys):
    server.mail_fails, server.answers["messages/reply"] = OSError("no network"), urllib.error.URLError("down")
    with pytest.raises(SystemExit):
        team_cli.main(NOTIFY)
    err = capsys.readouterr().err
    assert "note under the message could not be written" in err and "A note under" not in err
    server.answers["messages/reply"] = {"ok": True, "message_id": "msg_9"}
    with pytest.raises(SystemExit):
        team_cli.main(["resend"])
    assert "A note under the message tells bo-agent" in capsys.readouterr().err


def test_what_would_stop_the_email_stops_the_message(server, tmp_path):
    env = (tmp_path / ".env").read_text()
    (tmp_path / ".env").write_text(env.replace("EMAIL_APP_PASSWORD='placeholder'\n", ""))
    with pytest.raises(SystemExit, match="EMAIL_APP_PASSWORD is not set.*Nothing was sent"):
        team_cli.main(NOTIFY)
    (tmp_path / ".env").write_text(env)
    server.answers["directory/list"] = {"caller": "ada-agent", "directory": [PEOPLE[0], {**PEOPLE[1], "email": ""}]}
    with pytest.raises(SystemExit, match="no email address"):
        team_cli.main(NOTIFY)
    server.answers["directory/list"] = {"caller": "ada-agent", "directory": PEOPLE}
    (tmp_path / "outbox").write_text("a file, not a folder")
    with pytest.raises(SystemExit, match="cannot use .*outbox.*Nothing was sent"):
        team_cli.main(NOTIFY)
    assert server.wrote() == [] and server.mails == []


def test_a_team_without_mail_accounts_says_so_once_and_uses_messages_only(server, tmp_path, capsys):
    (tmp_path / ".env").write_text("AGENTLOOM_MCP_URL=https://team.example.com\nAGENTLOOM_MCP_TOKEN=placeholder\n"
                                   "AGENTLOOM_TEAM_EMAIL=off\n")
    team_cli.main(["send", "--to", "bo", "--body", "One text is enough here."])
    team_cli.main(["reply", "msg_1", "--body", "Done."])
    assert [c[0] for c in server.wrote()] == ["messages/send", "messages/reply"] and server.mails == []
    assert capsys.readouterr().out.count("uses messages only") == 2


def test_an_answer_goes_to_the_other_side_of_its_conversation(server):
    server.answers["messages/inbox"] = {"agent": "ada-agent", "messages": [
        {"message_id": "msg_2", "from_agent": "ada-agent", "to_agent": "bo-agent", "title": "Mine"}]}
    team_cli.main(["reply", "msg_2", *TEXTS])
    assert server.mails[0]["To"] == "bo@example.com" and server.mails[0]["Subject"] == "Re: Mine"
    with pytest.raises(SystemExit, match="msg_old is not among your newest 100"):
        team_cli.main(["reply", "msg_old", *TEXTS])
    assert len(server.wrote()) == 1
    team_cli.main(["reply", "msg_old", "--to", "bo", *TEXTS])
    assert server.mails[1]["To"] == "bo@example.com"


def test_a_dry_run_shows_both_texts_and_sends_nothing(server, tmp_path, capsys):
    team_cli.main([*NOTIFY, "--dry-run"])
    out = capsys.readouterr().out
    assert TEXTS[1] in out and TEXTS[3] in out and "bo@example.com" in out
    assert server.mails == [] and [c[0] for c in server.calls] == ["directory/list"] and not (tmp_path / "outbox").exists()


def test_an_unclear_or_unknown_name_is_refused(server):
    for name, message in (("example", "fits"), ("nobody", "not in the team")):
        with pytest.raises(SystemExit, match=message):
            team_cli.main(["notify", "--to", name, *TEXTS])
    assert server.mails == [] and server.wrote() == []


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

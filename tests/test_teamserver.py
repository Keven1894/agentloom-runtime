"""The team server (agentloom_runtime.teamserver): settings, registration by email, messages, the web page.

The people are invented. Runs on SQLite, and on MySQL when AGENTLOOM_TEST_MYSQL_URL names a disposable
database.
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import socket
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from agentloom_runtime.db.migrate import apply_migrations
from agentloom_runtime.service.auth import MemoryAuditSink
from agentloom_runtime.service.mcp_http import Unauthorized, client_address, serve
from agentloom_runtime.session import store as sessions
from agentloom_runtime.session.identity import HostContext
from agentloom_runtime.session.tokens import MemoryTokenStore as MemorySessionTokens
from agentloom_runtime.teamserver import config as settings
from agentloom_runtime.teamserver import mail, pages
from agentloom_runtime.teamserver.app import Team
from agentloom_runtime.teamserver.codes import CodeError, network_of
from agentloom_runtime.teamserver.config import ConfigError, Live, Member, parse
from agentloom_runtime.teamserver.web import COOKIE, PENDING, Web, make_handler
from test_team_kg import C1, chunks, conn, db  # noqa: F401 - fixtures

TOML = """
[team]
id = "acme"
name = "Acme <Services>"
contact = "ana"

[server]
domain = "team.example.com"

[mail]
account = "robot@example.com"

[[member]]
id = "ana"
name = "Ana Example"
email = "ana@example.com"

[[member]]  # the second
id = "ben"
name = "Ben Example"
email = "Ben@example.com"

[[member]]
id = "cai"
name = "Cai Example"
email = "cai@example.com"
"""
HOME, CAFE = "203.0.113.7", "198.51.100.9"


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "team.toml"
    p.write_text(TOML)
    return p


@pytest.fixture
def acme(db, conn, path, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    mysql = conn.dialect == "mysql"
    for group in (*(("core",) if mysql else ()), "service", "team", "events", "business", "server", "session"):
        apply_migrations(group, conn=conn)
    if mysql:
        conn.execute("DELETE FROM session_service_tokens")
    for table in ("session_checkpoints", "session_hosts", "agent_sessions",
                  "messages", "message_replies", "message_reads", "team_codes", "team_web_sessions", "service_tokens",
                  "sharing_label", "sharing_member", "sharing_space", "business_mutations", "business_versions"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    box = []
    team = Team(Live(path), connect=db, send=lambda to, subject, body: box.append((to, subject, body)),
                session_tokens=None if mysql else MemorySessionTokens(), audit=MemoryAuditSink(), backup_status=tmp_path / "backup.json")
    team.box = box
    team.clock = Clock()
    team.codes._now = team.clock
    return team


def rpc(team, tool, arguments, token=None):
    return team.service.handle({"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}, token)["result"]


def ok(team, tool, arguments, token=None):
    result = rpc(team, tool, arguments, token)
    assert not result["isError"], result
    return json.loads(result["content"][0]["text"])


def code_in(message):
    return re.search(r"\n    (\d{8})\n", message[2]).group(1)


def enroll(team, who, device="laptop"):
    """The two steps a new computer takes; returns what it gets."""
    started = ok(team, "device/enroll_start", {"agent_id": who, "device": device})
    return ok(team, "device/enroll_finish", {"enroll_id": started["enroll_id"], "code": code_in(team.box[-1])})


def register(team, who, device="laptop"):
    return enroll(team, who, device)["mcp_token"]


# --- the settings file ------------------------------------------------------------------------------------------


def test_the_sample_is_valid():
    config = parse(settings.SAMPLE)
    assert (config.id, config.contact, config.embedding_model) == ("acme", "ana", "keywords")
    assert config.contact_member.email == "ana@example.com"


@pytest.mark.parametrize("old,new,says", [
    ('contact = "ana"', 'contact = "zoe"', "must be the id of a member"),
    ('contact = "ana"', 'contact = "ana"\ncolour = "red"', "no setting 'colour'"),
    ('id = "ben"', 'id = "ana"', "same id"),
    ("Ben@example.com", "ANA@example.com", "same email"),
    ('id = "ben"', 'id = "acme"', "also a member's id"),
    ('id = "acme"', 'id = "Acme"', "lower-case"),
    ('id = "ben"', 'id = "ANA"', "same id"),
    ('id = "ben"', 'id = "ben example"', "at most 64 letters"),
    ("team.example.com", "https://team.example.com/", "not a host name"),
    ('account = "robot@example.com"', 'security = "none"', "only for a relay on this machine"),
    ('account = "robot@example.com"', 'port = "587"', "must be int"),
    ("[mail]", "[mial]", "unknown section"),
    ('contact = "ana"', 'contact = "ana"\ntimezone = "Atlantis"', "not a zone name"),
])
def test_a_mistake_in_the_settings_is_named(old, new, says):
    assert old in TOML
    with pytest.raises(ConfigError, match=re.escape(says)):
        parse(TOML.replace(old, new, 1))


def test_a_machine_without_time_zones_is_named_not_a_crash(monkeypatch):
    def none(name):
        raise ModuleNotFoundError("No module named 'tzdata'")

    monkeypatch.setattr(settings, "ZoneInfo", none)
    with pytest.raises(ConfigError, match="tzdata"):
        parse(TOML)


def test_members_are_added_and_removed_without_touching_the_rest():
    added = settings.with_member(TOML, Member("dee", 'Dee "D" Example', "dee@example.com"))
    assert parse(added).member("dee").name == 'Dee "D" Example'
    assert settings.without_member(added, "dee").strip() == TOML.strip()
    left = settings.without_member(TOML, "ben")
    assert [m.id for m in parse(left).members] == ["ana", "cai"] and "[server]" in left
    for bad in ("ana", "zoe"):  # the contact, and nobody
        with pytest.raises(ConfigError):
            settings.without_member(TOML, bad)
    with pytest.raises(ConfigError):
        settings.with_member(TOML, Member("x\n[server]", "x", "x@example.com"))


def test_a_new_member_needs_no_restart_and_a_broken_file_keeps_the_last_good_one(path):
    live = Live(path)
    path.write_text(settings.with_member(TOML, Member("dee", "Dee", "dee@example.com")))
    assert live().member("dee")
    path.write_text("[team\n")
    assert live().member("dee")
    path.write_bytes(TOML.replace("\n", "\r").encode())  # line ends that `install` accepts are accepted here too
    assert settings.load(path) == parse(TOML) == live()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_corrected_mode_is_noticed_like_a_corrected_text(path):
    live = Live(path)
    path.write_text(settings.without_member(TOML, "ben"))
    path.chmod(0)
    assert live().member("ben")  # it cannot be read, so the service keeps what it has
    path.chmod(0o640)
    assert live().member("ben") is None


def test_a_passing_read_error_does_not_keep_the_old_settings_for_good(path, monkeypatch, capsys):
    live = Live(path)
    path.write_text(settings.without_member(TOML, "ben"))

    def no_more_files(self, encoding=None):
        raise OSError(24, "Too many open files")

    with monkeypatch.context() as m:
        m.setattr(type(path), "read_text", no_more_files)
        assert live().member("ben") and live().member("ben")
    assert capsys.readouterr().out.count("Too many open files") == 1  # said once, not at every request
    assert live().member("ben") is None


@pytest.mark.parametrize("broken", [b"[team\n", TOML.replace("Ana", "Jos\xe9").encode("latin-1"), None],
                         ids=["slip", "not UTF-8", "gone"])
def test_the_last_good_settings_are_for_the_unattended_jobs_and_not_for_a_service(path, broken):
    settings.keep_good(path)
    assert settings.last_good(path).stat().st_mode & 0o777 == 0o600
    path.write_bytes(broken) if broken else path.unlink()
    config, problem = settings.load_or_last_good(path)
    assert config.member("ben") and str(path) in str(problem) and settings.good_file(path) == settings.last_good(path)
    with pytest.raises(ConfigError, match=str(path)):  # the copy may still name somebody who was taken out since
        Live(path)
    settings.last_good(path).unlink()
    with pytest.raises(ConfigError, match=str(path)):
        settings.load_or_last_good(path)


# --- registering a computer ----------------------------------------------------------------------------------------


def test_a_computer_is_registered_with_the_emailed_code(acme):
    started = ok(acme, "device/enroll_start", {"agent_id": "ben", "device": "Work-Laptop"})
    assert [m[0] for m in acme.box] == ["Ben@example.com"]
    out = ok(acme, "device/enroll_finish", {"enroll_id": started["enroll_id"], "code": code_in(acme.box[0])})
    assert (out["agent_id"], out["device"]) == ("ben", "work-laptop")
    assert (out["mcp_url"], out["session_url"]) == ("https://team.example.com/mcp", "https://team.example.com/session")
    assert acme.devices._session.list("ben")[0].note == "device:work-laptop"
    assert {m[0] for m in acme.box[1:]} == {"ana@example.com", "Ben@example.com"}  # both are told
    assert not any(out[k] in str(acme.box) for k in ("mcp_token", "session_token"))
    listed = ok(acme, "device/list", {}, out["mcp_token"])
    assert listed["agent_id"] == "ben" and listed["devices"][0]["this_computer"] is True


def test_an_agent_with_an_id_of_another_shape_can_join(acme, path):
    """The member's id is the id of an instance that may exist already: ``agentloom init`` allows these."""
    path.write_text(TOML.replace('id = "ben"', 'id = "Lab_Agent.2"'))
    token = register(acme, "Lab_Agent.2")
    assert ok(acme, "device/list", {}, token)["agent_id"] == "Lab_Agent.2"
    assert sync(acme, token, "b1")["success"] and found(acme, token) == {("Lab_Agent.2", "b1")}
    assert register(acme, "lab_agent.2") and len(acme.devices.of("Lab_Agent.2")) == 1


def test_an_unknown_name_gets_the_same_answer_and_no_mail(acme):
    known = ok(acme, "device/enroll_start", {"agent_id": "ben", "device": "a1"})
    unknown = ok(acme, "device/enroll_start", {"agent_id": "zoe", "device": "a1"})
    assert known["message"].replace("ben", "zoe") == unknown["message"] and known.keys() == unknown.keys()
    assert len(acme.box) == 1
    for _ in range(5):
        assert rpc(acme, "device/enroll_finish", {"enroll_id": unknown["enroll_id"], "code": "00000000"})["isError"]


def test_a_code_works_once_for_fifteen_minutes_and_five_tries(acme):
    def start():
        out = acme.devices.start("ben@example.com", "x1", CAFE)
        return out["enroll_id"], code_in(acme.box[-1])

    eid, code = start()
    acme.devices.finish(eid, f" {code[:4]} {code[4:]} ")
    with pytest.raises(CodeError, match="used"):
        acme.devices.finish(eid, code)
    eid, code = start()
    acme.clock.t += 15 * 60
    with pytest.raises(CodeError, match="expired"):
        acme.devices.finish(eid, code)
    eid, code = start()
    wrong = "0" * 8 if code != "0" * 8 else "1" * 8
    for left in (4, 3, 2, 1):
        with pytest.raises(CodeError, match=f"{left} attempt"):
            acme.devices.finish(eid, wrong)
    with pytest.raises(CodeError):
        acme.devices.finish(eid, wrong)
    with pytest.raises(CodeError):
        acme.devices.finish(eid, code)


def test_requests_are_limited_per_network_and_a_stranger_cannot_lock_a_member_out(acme):
    for n in range(4):
        acme.devices.start("ben", f"x{n}", CAFE)
    with pytest.raises(CodeError, match="too many"):
        acme.devices.start("ben", "x9", CAFE)
    acme.devices.start("ben", "x9", HOME)
    for n in range(6):
        acme.devices.start(f"nobody{n}", "x1", CAFE)
    with pytest.raises(CodeError, match="too many"):
        acme.devices.start("cai", "x1", CAFE)


def test_registering_a_name_again_replaces_its_tokens(acme):
    first, other = register(acme, "ben"), register(acme, "ben", "desktop")
    second = register(acme, "ben")
    with pytest.raises(Exception):
        ok(acme, "device/list", {}, first)
    assert [d["device"] for d in ok(acme, "device/list", {}, second)["devices"]] == ["desktop", "laptop"]
    assert ok(acme, "device/revoke", {"device": "laptop"}, other)["revoked"] == 2
    with pytest.raises(Exception):
        ok(acme, "device/list", {}, second)


def test_without_a_token_only_registration_is_open(acme):
    for name in acme.service.tools:
        if name.startswith("device/enroll"):
            continue
        result = rpc(acme, name, {})
        assert result["isError"] and "PermissionDenied" in result["content"][0]["text"], name
    assert not any(t.scopes & {"admin"} for t in acme.service.tools.values())


def test_leaving_the_settings_file_ends_access_at_once(acme, path):
    token = register(acme, "ben")
    ok(acme, "messages/check", {}, token)
    path.write_text(settings.without_member(TOML, "ben"))
    with pytest.raises(Exception) as exc:
        ok(acme, "messages/check", {}, token)
    assert type(exc.value).__name__ == "Unauthorized"
    assert acme.devices.strangers() == {"ben": 2}


def test_a_computer_is_told_before_its_access_ends(acme, path):
    path.write_text(TOML.replace('domain = "team.example.com"', 'domain = "team.example.com"\ndevice_days = 10'))
    token = register(acme, "ben")
    notice = ok(acme, "messages/check", {}, token)["notices"]
    assert len(notice) == 1 and "--device laptop" in notice[0]


# --- messages ------------------------------------------------------------------------------------------------------------


def test_a_message_is_new_until_seen_and_an_answer_that_closes_the_thread_is_not_lost(acme):
    ana, ben, cai = (register(acme, who) for who in ("ana", "ben", "cai"))
    sent = ok(acme, "messages/send", {"to": "Ben Example", "title": "Friday", "body": "Can you cover Friday?"}, ana)
    got = ok(acme, "messages/check", {}, ben)
    assert got["new"][0]["body"] == "Can you cover Friday?" and len(got["waiting_on_me"]) == 1
    ok(acme, "messages/mark_seen", {"seen_keys": [got["new"][0]["seen_key"]]}, ben)
    assert ok(acme, "messages/check", {}, ben)["new"] == []
    ok(acme, "messages/reply", {"message_id": sent["message_id"], "body": "Yes.", "status": "resolved"}, ben)
    assert ok(acme, "messages/inbox", {"box": "all"}, ana)["not_shown"]["other_status"] == {"resolved": 1}
    back = ok(acme, "messages/check", {}, ana)
    assert back["new"][0]["replies"][0]["body"] == "Yes." and back["waiting_on_me"] == back["waiting_on_them"] == []
    ok(acme, "messages/mark_seen", {"seen_keys": [back["new"][0]["seen_key"]]}, ana)
    ok(acme, "messages/mark_seen", {"seen_keys": [f"{sent['message_id']}:0"]}, ana)  # a mark never moves back
    assert ok(acme, "messages/check", {}, ana)["new"] == []

    assert ok(acme, "messages/check", {}, cai)["counts"]["threads"] == 0
    for tool, args in (("messages/reply", {"message_id": sent["message_id"], "body": "hi"}),
                       ("messages/mark_seen", {"seen_keys": [f"{sent['message_id']}:0"]})):
        assert rpc(acme, tool, args, cai)["isError"]


def test_the_command_against_this_server(acme, monkeypatch, tmp_path, capsys):
    """``agentloom-team`` on two computers and the real tools; only the mail server is invented."""
    from agentloom_runtime.service import team_cli

    tokens, mails, broken = {who: register(acme, who) for who in ("ana", "ben")}, [], []

    def urlopen(request, timeout):
        sent = json.loads(request.data)
        if sent["params"]["name"] in broken:
            raise urllib.error.URLError("down")
        return io.BytesIO(json.dumps(acme.service.handle(sent, request.headers["Authorization"].split()[1])).encode())

    def send_mail(self, to, subject, text, message_id):
        if "mail" in broken:
            raise OSError("no network")
        mails.append((to, subject, text))

    monkeypatch.setattr(team_cli.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(team_cli.Client, "send_mail", send_mail)
    monkeypatch.setenv("AGENTLOOM_TEAM_OUTBOX", str(tmp_path / "outbox"))
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    for name, value in (("AGENTLOOM_MCP_URL", "https://team.example.com"), ("EMAIL_ACCOUNT", "robot@example.com"),
                        ("EMAIL_APP_PASSWORD", "placeholder")):
        monkeypatch.setenv(name, value)

    def run(who, *argv, fails=False):
        monkeypatch.setenv("AGENTLOOM_MCP_TOKEN", tokens[who])
        if fails:
            with pytest.raises(SystemExit):
                team_cli.main(list(argv))
        else:
            team_cli.main(list(argv))
        return capsys.readouterr().out

    notify = ("notify", "--to", "ben", "--title", "Friday", "--context", "Shift 8 to 12, gate code in item 4.", "--summary", "Can you cover Friday?")
    broken.append("messages/send")
    run("ana", *notify, fails=True)
    assert mails == [] and "0 new message(s)" in run("ben", "check")  # neither half
    broken[:] = ["mail"]
    run("ana", *notify, fails=True)
    got = run("ben", "check")
    assert "Shift 8 to 12" in got and "[email not sent] Ben Example" in got and mails == []
    broken.clear()
    run("ana", "resend")
    run("ana", *notify)
    got = run("ben", "check")
    assert len(mails) == 1 and got.count("Shift 8 to 12") == 1 and got.count("[email sent]") == 1
    mid = re.search(r"^(msg_\w+)$", mails[0][2], re.M).group(1)
    assert mails[0][0].lower() == "ben@example.com" and mid in got  # the email leads to the message
    run("ben", "reply", mid, "--status", "resolved", "--context", "Yes; I have the code.", "--summary", "Yes, I can.")
    assert mails[1][:2] == ("ana@example.com", "Re: Friday") and mails[1][2].startswith("Yes, I can.")
    got = run("ana", "check")
    assert "Yes; I have the code." in got and "status=resolved" in got and "0 waiting on you, 0 waiting on them" in got


def test_a_repeated_send_is_one_message_and_a_credential_is_refused(acme):
    ana = register(acme, "ana")
    args = {"to": "ben", "body": "once", "idempotency_key": "6f1c1f0a-3f0e-4c57-8f4e-0a3f4f6a9b10"}
    assert ok(acme, "messages/send", args, ana)["message_id"] == ok(acme, "messages/send", args, ana)["message_id"]
    assert ok(acme, "messages/inbox", {"box": "sent"}, ana)["count"] == 1
    secret = "sk-" + "a1B2" * 8
    refused = rpc(acme, "messages/send", {"to": "ben", "body": f"key: {secret}"}, ana)
    assert refused["isError"] and secret not in refused["content"][0]["text"]
    assert rpc(acme, "messages/send", {"to": "example", "body": "hi"}, ana)["isError"]  # fits three people


def test_an_exact_id_beats_part_of_a_name():
    from agentloom_runtime.teamserver.messages import find_member

    config = parse(TOML + """
[[member]]
id = "ana-b"
name = "ben"
email = "anab@example.com"
""")
    assert find_member(config, "ana").id == "ana" and find_member(config, "ben").id == "ben"  # somebody is called "ben", too
    assert find_member(config, "ANAB@example.com").id == "ana-b" and find_member(config, "Cai Example").id == "cai"
    with pytest.raises(ValueError, match="fits ana, ana-b"):
        find_member(config, "an")


# --- knowledge ------------------------------------------------------------------------------------------------------------


def sync(acme, token, *ids, body="the pump at the north dock"):
    return ok(acme, "kg/sync", {"chunks": chunks(*ids, body=body), "commit_sha": C1}, token)


def found(acme, token, query="north dock pump"):
    return {(r["instance_id"], r["node_id"]) for r in ok(acme, "kg/search", {"query": query, "top_k": 20}, token)["results"]}


def test_search_works_by_words_without_a_provider_and_shows_only_what_may_be_read(acme):
    ana, ben, cai = (register(acme, who) for who in ("ana", "ben", "cai"))
    assert sync(acme, ana, "a1", "a2")["success"]
    sync(acme, ben, "b1", body="价格表在共享盘里")
    assert found(acme, ana) == {("ana", "a1"), ("ana", "a2")}
    assert found(acme, ben) == found(acme, cai) == set()
    assert found(acme, ben, "共享盘 价格表") == {("ben", "b1")}
    give = {"items": ["a1"], "audience": "person:ben"}
    assert ok(acme, "space/assign", give, ana)["preview"] is True and found(acme, ben) == set()
    ok(acme, "space/assign", {**give, "confirm": True}, ana)
    assert found(acme, ben) == {("ana", "a1")} and found(acme, cai) == set()
    ok(acme, "space/assign", {"items": ["a1"], "audience": "private"}, ana)
    assert found(acme, ben) == set()
    assert not ok(acme, "space/assign", {"items": ["b1"], "audience": "company", "confirm": True}, ana)["success"]
    status = ok(acme, "team/status", {}, ana)
    assert status["search"] == "words" and status["last_sync"] and status["backup"]["state"] is None


def test_changing_the_search_mode_never_looks_like_nothing_found(acme, monkeypatch):
    """Between the new setting and ``reindex`` there are no vectors to compare the question with."""
    from agentloom_runtime.kg import team as knowledge
    from agentloom_runtime.memory import embedding_provider

    ana, asked = register(acme, "ana"), []
    assert sync(acme, ana, "a1")["success"]
    monkeypatch.setattr(embedding_provider, "embed_query", lambda text, model=None: asked.append(model) or [1.0, 0.0])
    monkeypatch.setenv("EMBEDDING_MODEL", "the-old-one")
    object.__setattr__(acme.settings, "embedding_model", "m")
    assert found(acme, ana) == {("ana", "a1")} and asked == ["m"]
    conn = acme.connect()
    knowledge.reindex(conn, "m", embed=lambda texts, model: [[1.0, 0.0] for _ in texts])
    conn.close()
    assert found(acme, ana, "something else entirely") == {("ana", "a1")}  # by meaning now, as this stand-in sees it


# --- the web page ------------------------------------------------------------------------------------------------------------


class Browser:
    def __init__(self, acme, address=HOME):
        self.web, self.jar, self.address, self.acme = Web(acme, now=acme.clock), {}, address, acme

    def __call__(self, method, url, **form):
        path, _, query = url.partition("?")
        from agentloom_runtime.teamserver.web import first_values
        reply = self.web.handle(method, path, first_values(query), form, dict(self.jar), self.address, "Mobile iPhone")
        for one in reply.cookies:
            assert "Secure; HttpOnly; SameSite=Strict" in one and "Path=/" in one
            name, _, value = one.partition(";")[0].partition("=")
            self.jar[name] = value
            if "Max-Age=0" in one:
                self.jar.pop(name)
        return reply

    def sign_in(self, email, stay=""):
        assert self("POST", "/login", email=email, stay=stay).to == "/code"
        assert self("POST", "/code", code=code_in(self.acme.box[-1])).to == "/"
        return self


def test_signing_in_needs_the_code_in_the_browser_that_asked(acme):
    one, two = Browser(acme), Browser(acme, CAFE)
    assert one("GET", "/").to == "/login"
    one("POST", "/login", email="ana@example.com")
    code = code_in(acme.box[-1])
    two("POST", "/login", email="nobody@example.com")
    assert len(acme.box) == 1
    assert two("POST", "/code", code=code).status == 400
    pending = one.jar[PENDING].split(".")
    two.jar[PENDING] = ".".join([pending[0], "guess", "1"])  # the code's id is not enough
    assert two("POST", "/code", code=code).status == 400
    assert one("POST", "/code", code=code).to == "/"
    home = one("GET", "/")
    assert "Ana Example" in home.body and "Acme &lt;Services&gt;" in home.body and "<Services>" not in home.body


def test_a_browser_session_ends_by_time_by_sign_out_and_by_leaving(acme, path):
    shared, phone = Browser(acme).sign_in("ben@example.com"), Browser(acme).sign_in("ben@example.com", stay="1")
    acme.clock.t += 2 * 3600 + 1
    assert shared("GET", "/").to == "/login" and phone("GET", "/").status == 200
    acme.clock.t += 20 * 86400
    assert phone("GET", "/").status == 200
    third = Browser(acme).sign_in("ben@example.com")
    phone("POST", "/logout", all="1")
    assert third("GET", "/").to == "/login"
    fourth = Browser(acme).sign_in("ben@example.com")
    path.write_text(settings.without_member(TOML, "ben"))
    assert fourth("GET", "/").to == "/login"


def test_two_people_see_only_their_own_things(acme):
    token = register(acme, "ana")
    sync(acme, token, "a1")
    ana, ben, cai = (Browser(acme).sign_in(f"{who}@example.com") for who in ("ana", "ben", "cai"))
    assert "north dock" in ana("GET", "/search?q=north+dock").body
    assert "Nothing found" in ben("GET", "/search?q=north+dock").body
    preview = ana("POST", "/share", item="a1", audience="person:ben")
    assert "Ben Example" in preview.body and "north dock" in preview.body
    assert "Nothing found" in ben("GET", "/search?q=north+dock").body
    assert ana("POST", "/share", item="a1", audience="person:ben", yes="1").to == "/sharing"
    ben.web.team.spaces.invalidate()
    found_it = ben("GET", "/search?q=north+dock").body
    assert "from Ana Example · shared with you" in found_it and "Nothing found" in cai("GET", "/search?q=north+dock").body
    assert "yours · shared with Ben Example" in ana("GET", "/search?q=north+dock").body
    url = re.search(r'href="(/item\?[^"]+)"', found_it).group(1).replace("&amp;", "&")
    assert "north dock" in ben("GET", url).body and ana("GET", url).status == 200 and cai("GET", url).status == 404
    assert "from Ana Example · shared with you" in ben("GET", "/sharing").body and ">Ben Example<" in ana("GET", "/sharing").body
    assert ben("POST", "/share", item="a1", audience="company", yes="1").status == 400  # not Ben's to pass on

    assert ana("POST", "/send", to="ben", title="<b>Friday</b>", body="Cover?", key="").to == "/messages"
    listed = ben("GET", "/messages").body
    assert "&lt;b&gt;Friday" in listed and "<b>Friday" not in listed
    url = re.search(r'href="(/thread\?id=[^"]+)"', listed).group(1)
    assert "Cover?" in ben("GET", url).body and cai("GET", url).status == 404
    mid = url.partition("=")[2]
    assert cai("POST", "/reply", id=mid, body="me too").status == 404
    assert ben("POST", "/reply", id=mid, body="Yes", done="1", key="").status == 303
    assert "Friday" in ana("GET", "/").body
    assert "laptop" in ana("GET", "/computers").body and "laptop" not in ben("GET", "/computers").body
    ben("POST", "/revoke", device="laptop")
    assert ok(acme, "device/list", {}, token)["devices"]  # Ben cannot stop Ana's computer
    ana("POST", "/revoke", device="laptop")
    with pytest.raises(Exception):
        ok(acme, "device/list", {}, token)


def test_two_groups_of_one_name_can_both_be_shared_with(acme):
    token, ben = register(acme, "ana"), register(acme, "ben")
    sync(acme, token, "a1")
    mine = ok(acme, "space/create", {"name": "Field", "members": ["cai"]}, token)["space_id"]
    his = ok(acme, "space/create", {"name": "field", "members": ["ana"]}, ben)["space_id"]
    ana = Browser(acme).sign_in("ana@example.com")
    page = ana("GET", "/sharing").body
    assert "Group: Field (made by ana)" in page and "Group: field (made by ben)" in page
    for group in (mine, his):
        assert f'value="group:{group}"' in page
        assert ana("POST", "/share", item="a1", audience=f"group:{group}", yes="1").to == "/sharing"
    page = ana("GET", "/sharing").body
    assert page.count("Take back") == 2 and "group Field (made by ana)" in page
    assert ana("POST", "/unshare", item="a1", audience=f"group:{mine}").to == "/sharing"
    assert ana("GET", "/sharing").body.count("Take back") == 1


def test_a_refused_reply_keeps_what_was_typed(acme):
    token = register(acme, "ben")
    mid = ok(acme, "messages/send", {"to": "ana", "body": "hello"}, token)["message_id"]
    ana, secret = Browser(acme).sign_in("ana@example.com"), "sk-" + "a1B2" * 8
    refused = ana("POST", "/reply", id=mid, body=f"a long answer, key {secret}", done="1", key="")
    assert refused.status == 400 and f"a long answer, key {secret}</textarea>" in refused.body and " checked>" in refused.body
    assert " checked>" not in ana("GET", f"/thread?id={mid}").body


def test_a_change_from_another_site_is_refused_and_the_headers_are_strict(acme):
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Web(acme, now=acme.clock)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a):
            return None

    opener = urllib.request.build_opener(Stay)

    def post(origin):
        request = urllib.request.Request(base + "/login", data=b"email=ana%40example.com",
                                         headers={"Origin": origin} if origin else {})
        try:
            return opener.open(request).status
        except urllib.error.HTTPError as exc:
            return exc.code

    try:
        assert [post("https://evil.example"), post(None), post("https://team.example.com")] == [403, 403, 303]
        assert len(acme.box) == 1
        answer = opener.open(base + "/login")
        assert "default-src 'none'" in answer.headers["Content-Security-Policy"]
        assert answer.headers["Cache-Control"] == "no-store" and "<script" not in answer.read().decode()

        jar = "; ".join(f"{k}={v}" for k, v in Browser(acme).sign_in("ana@example.com").jar.items())

        def send(text):
            from urllib.parse import urlencode
            request = urllib.request.Request(base + "/send", data=urlencode({"to": "ben", "body": text, "key": ""}).encode(),
                                             headers={"Origin": "https://team.example.com", "Cookie": jar})
            try:
                return opener.open(request).status, ""
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode()

        assert send("长" * 20_000)[0] == 303  # as long as a message may be, in any language
        status, page = send("长" * 20_001)
        assert status == 400 and "longer than 20000" in page and "长长长" in page
        status, page = send("x" * 1_000_000)
        assert status == 413 and "at most 20,000 characters" in page
    finally:
        server.shutdown()
        server.server_close()


# --- the network, and mail ----------------------------------------------------------------------------------------------------


def test_the_callers_network_comes_from_our_own_proxy_only():
    assert client_address("127.0.0.1", "1.2.3.4, 203.0.113.7") == HOME
    assert client_address("198.51.100.9", "203.0.113.7") == CAFE
    assert network_of("203.0.113.7") == "203.0.113.0/24" == network_of("::ffff:203.0.113.200")
    assert network_of("2001:db8:1:2::1") == "2001:db8:1::/48" and network_of("nonsense") == "unknown"


def test_the_tool_service_passes_the_network_on(acme):
    server = serve(acme.service, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "device/enroll_start", "arguments": {"agent_id": "ben", "device": "x1"}}}
    try:
        for n in range(5):
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/mcp", json.dumps(body).encode(),
                                             {"Content-Type": "application/json", "X-Forwarded-For": f"1.1.1.{n}, {CAFE}"})
            answer = json.loads(urllib.request.urlopen(request).read())["result"]
            assert answer["isError"] is (n == 4)  # a made-up first entry does not help
    finally:
        server.shutdown()
        server.server_close()


def test_mail_errors_do_not_quote_the_login(monkeypatch):
    import smtplib

    class Fake:
        def __init__(self, *a, **k): ...
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, context): ...
        def login(self, user, password):
            raise smtplib.SMTPAuthenticationError(535, f"bad {user} {password}".encode())

    monkeypatch.setattr(smtplib, "SMTP", Fake)
    config = parse(TOML)
    monkeypatch.delenv(mail.PASSWORD_ENV, raising=False)
    with pytest.raises(mail.MailError, match="set-secret"):
        mail.send(config, "ana@example.com", "s", "b")
    monkeypatch.setenv(mail.PASSWORD_ENV, "hunter2-hunter2")
    with pytest.raises(mail.MailError) as exc:
        mail.send(config, "ana@example.com", "s", "b")
    assert "hunter2" not in str(exc.value) and "535" in str(exc.value) and "app password" in str(exc.value)

    for raised, says, blocked in ((TimeoutError("timed out"), "timed out", True), (OSError(101, "Network is unreachable"), "unreachable", True),
                                  (socket.gaierror(-2, "Name or service not known"), "not known", False)):
        def connect(*a, _raised=raised, **k):
            raise _raised
        monkeypatch.setattr(mail.smtplib, "SMTP", connect)
        with pytest.raises(mail.MailError, match=says) as exc:
            mail.send(config, "ana@example.com", "s", "b")
        assert ("block outgoing mail" in str(exc.value)) is blocked


def test_every_time_on_the_page_is_in_the_teams_zone():
    moment, zone = datetime(2026, 7, 1, 23, 30), ZoneInfo("Asia/Tokyo")  # what a database gives: this machine's zone
    assert pages.when(moment, zone) == pages.when(str(moment), zone) == pages.when(moment.timestamp(), zone)
    assert pages.when("2026-07-01T23:30:00.123456+00:00", zone) == pages.when("2026-07-01T23:30:00Z", zone) == "Jul 02, 2026 08:30"
    assert pages.when(None, zone) == "never"


def test_every_value_on_a_page_is_escaped():
    evil = "<img src=x onerror=1>\"'"
    text = pages.results(evil, [{"instance_id": evil, "topic": evil, "node_id": evil, "audience": [evil], "excerpt": evil}], "me", {})
    text += pages.item({"instance_id": evil, "item_id": evil, "audience": [evil, f"person:{evil}"], "text": evil,
                        "truncated": False}, "me", {evil: evil})
    text += pages.sharing({"spaces": [], "shared_with_me": [{"owner": evil, "item_id": evil, "audience": [evil]}], "shared_by_me": [
        {"item_id": evil, "audience": f"person:{evil}", "audience_id": evil, "expires_at": None}]}, [], [], "me", {(evil, evil): evil})
    assert "<img" not in text and "&lt;img" in text and "onerror=1&gt;&quot;" in text
    assert "<img" not in pages.page(evil, "", team=evil, who=evil)


def test_an_id_is_not_quietly_given_to_somebody_else(acme, path, monkeypatch, capsys):
    """Messages and work sessions stay after a member leaves; whoever has the id later could read them."""
    from agentloom_runtime.teamserver import cli, host

    conn = acme.connect()
    apply_migrations("session", conn=conn)
    conn.close()
    monkeypatch.setenv(settings.PATH_ENV, str(path))
    monkeypatch.setattr(cli, "_team", lambda config: acme)
    monkeypatch.setattr(host, "installed_version", lambda: "0.13.0")
    ana, cai = register(acme, "ana"), register(acme, "cai")
    ok(acme, "messages/send", {"to": "cai", "body": "hello", "idempotency_key": "6f1b1c1e-0000-4000-8000-000000000001"}, ana)
    assert cli.main(["member", "remove", "cai"]) == 0
    with pytest.raises(Unauthorized):
        rpc(acme, "messages/check", {}, cai)
    add = ["member", "add", "cai", "--name", "Cara Other", "--email", "cara@example.com"]
    assert cli.main(add) == 2 and "has messages under this id" in " ".join(capsys.readouterr().err.split())
    assert Live(path)().member("cai") is None
    assert cli.main([*add, "--same-person"]) == 0
    assert cli.main(["member", "add", "dee", "--name", "Dee", "--email", "dee@example.com"]) == 0

    # Ben was taken out by hand, without `member remove`: his computer and his knowledge are still there
    sync(acme, register(acme, "ben"), "b1")
    path.write_text(settings.without_member(path.read_text(), "ben"))
    assert cli.main(["member", "add", "ben", "--name", "Ben Other", "--email", "other@example.com"]) == 2
    said = capsys.readouterr().err
    assert "signed in" in said and "knowledge" in said and "messages" not in said
    assert cli.main(["member", "remove", "ben"]) == 0 and "1 piece(s) of knowledge" in capsys.readouterr().out
    assert cli.main(["member", "add", "ben", "--name", "Ben Other", "--email", "other@example.com"]) == 0


def test_a_mistyped_name_is_not_reported_as_done(acme, path, monkeypatch, capsys):
    from agentloom_runtime.teamserver import cli, host

    conn = acme.connect()
    apply_migrations("session", conn=conn)
    conn.close()
    monkeypatch.setenv(settings.PATH_ENV, str(path))
    monkeypatch.setattr(cli, "_team", lambda config: acme)
    monkeypatch.setattr(host, "installed_version", lambda: "0.13.0")
    register(acme, "ben", "laptop"), register(acme, "ben", "phone")
    ben = Browser(acme).sign_in("ben@example.com", stay="1")
    for wrong in (["remove", "bem"], ["revoke", "bem"], ["revoke", "ben", "labtop"]):
        assert cli.main(["member", *wrong]) == 2
        assert "there are: " in capsys.readouterr().err
    assert cli.main(["member", "revoke", "ben", ""]) == 2 and "is empty" in capsys.readouterr().err  # "$DEVICE", unset
    assert len(acme.devices.of("ben")) == 2 and ben("GET", "/").status == 200
    assert cli.main(["member", "revoke", "ben", "laptop"]) == 0 and "web page stays signed in" in capsys.readouterr().out
    assert [d["device"] for d in acme.devices.of("ben")] == ["phone"] and ben("GET", "/").status == 200
    assert cli.main(["member", "revoke", "ben"]) == 0
    assert "stopped: phone; 1 browser(s) signed out" in capsys.readouterr().out
    assert not acme.devices.of("ben") and ben("GET", "/").to == "/login"


def test_code_requests_at_the_same_moment_are_counted_too(acme):
    from concurrent.futures import ThreadPoolExecutor

    from agentloom_runtime.teamserver.codes import PER_MEMBER_NETWORK

    if acme.connect().dialect != "mysql":
        pytest.skip("SQLite takes one writer at a time")

    def ask(n):
        try:
            return acme.codes.start("device", "ana", f"pc-{n}", "203.0.113.0/24", known=True)
        except CodeError:
            return None

    with ThreadPoolExecutor(12) as pool:
        assert sum(x is not None for x in pool.map(ask, range(24))) == PER_MEMBER_NETWORK


def test_everybody_at_once(acme, db):  # noqa: F811
    """On the first morning the whole team registers, writes and shares in the same minute."""
    from concurrent.futures import ThreadPoolExecutor

    from agentloom_runtime.teamserver import codes

    if acme.connect().dialect != "mysql":
        pytest.skip("SQLite takes one writer at a time")
    codes_were = codes.PER_NETWORK, codes.PER_MEMBER_NETWORK, codes.PER_MEMBER
    codes.PER_NETWORK = codes.PER_MEMBER_NETWORK = codes.PER_MEMBER = 1000
    people = ("ana", "ben", "cai")
    try:
        def morning(n):
            who, device = people[n % 3], f"pc-{n}"
            started = ok(acme, "device/enroll_start", {"agent_id": who, "device": device})
            sent = next(m for m in list(acme.box) if f'"{device}"' in m[2] and "code" in m[1])
            token = ok(acme, "device/enroll_finish", {"enroll_id": started["enroll_id"], "code": code_in(sent)})["mcp_token"]
            ok(acme, "messages/send", {"to": people[(n + 1) % 3], "body": f"hello {n}", "idempotency_key": str(uuid.uuid4())}, token)
            assert ok(acme, "space/create", {"name": f"group-{n}", "members": [people[(n + 1) % 3]]}, token)["success"]
            return ok(acme, "messages/check", {}, token)

        with ThreadPoolExecutor(12) as pool:
            assert len(list(pool.map(morning, range(36)))) == 36
    finally:
        codes.PER_NETWORK, codes.PER_MEMBER_NETWORK, codes.PER_MEMBER = codes_were
    assert sum(len(acme.devices.of(p)) for p in people) == 36


def test_the_phone_shows_titles_and_the_whole_item(acme):
    token = register(acme, "ana")
    long = "Concept: Repair handbook\n\n" + "Step by step. " * 300
    parts = [{"chunk_id": f"kg:handbook{end}", "source_file": "g.json", "node_id": "knowledge:domain:handbook", "node_type": "concept",
              "topic": "Repair handbook", "content": text} for end, text in (
        ("", long), ("#0001", "Concept: Repair handbook\n\nThe spare key hangs behind the blue cabinet."))]
    assert ok(acme, "kg/sync", {"chunks": parts, "commit_sha": "c" * 40}, token)["success"]
    ana = Browser(acme).sign_in("ana@example.com")
    assert ">Repair handbook</option>" in ana("GET", "/sharing").body
    preview = ana("POST", "/share", item="knowledge:domain:handbook", audience="company").body
    assert "blue cabinet" in preview, "what is agreed to is shown whole"
    ana("POST", "/share", item="knowledge:domain:handbook", audience="company", yes="1")
    ben = Browser(acme).sign_in("ben@example.com")
    page = ben("GET", "/sharing").body
    assert ">Repair handbook</a>" in page and "everyone in the team" in page
    hits = ben("GET", "/search?q=spare+key").body
    assert hits.count("Repair handbook</a>") == 1 and "blue cabinet" in hits
    whole = ben("GET", "/item?of=ana&id=knowledge%3Adomain%3Ahandbook").body
    assert "<h1>Repair handbook</h1>" in whole and whole.count("Concept:") == 0 and "blue cabinet" in whole
    for url in ("/item", "/item?of=ana&id=zz", "/item?of=zoe&id=knowledge%3Adomain%3Ahandbook"):
        assert ben("GET", url).status == 404
    assert "only the beginning" not in whole
    assert ok(acme, "kg/sync", {"chunks": [{**parts[0], "content": long * 2}], "commit_sha": "d" * 40, "expected_last_commit": "c" * 40},
              token)["success"]
    assert "only the beginning" in ben("GET", "/item?of=ana&id=knowledge%3Adomain%3Ahandbook").body, "sent by an older AgentLoom"


def test_a_large_request_is_read_only_from_a_member(acme, path, monkeypatch):
    from agentloom_runtime.service import mcp_http

    token, size = register(acme, "ben"), mcp_http.MAX_BODY + 1
    assert acme.service.max_body(size, token) == mcp_http.MAX_BODY_KNOWN_CALLER
    assert acme.service.max_body(size, None) == acme.service.max_body(100, "als_nobody_nothing") == mcp_http.MAX_BODY
    left = type("Settings", (), {"member": lambda self, who: None})()
    monkeypatch.setattr(acme.service, "config", lambda: left)  # taken out of the settings, the token still there
    with pytest.raises(Unauthorized):
        acme.service.max_body(size, token)


def test_the_phone_lists_names_that_differ_only_in_capitals(acme):
    token = register(acme, "ana")
    chunks = [{"chunk_id": f"{g}:{n}", "source_file": "g.json", "node_id": n, "topic": f"{t} plan", "content": f"{t} plan\n\nText {t}."}
              for g, n, t in (("a", "x:Plan", "Summer"), ("b", "x:plan", "Winter"))]
    assert ok(acme, "kg/sync", {"chunks": chunks, "commit_sha": "c" * 40}, token)["success"]
    ana = Browser(acme).sign_in("ana@example.com")
    listed = ana("GET", "/sharing").body
    assert ">Summer plan</option>" in listed and ">Winter plan</option>" in listed
    preview = ana("POST", "/share", item="x:Plan", audience="company").body
    assert "Text Summer." in preview and "Winter" not in preview


# --- where work stopped ------------------------------------------------------------------------------------------------------

FRIDAY = "2026-03-06T23:00:00+00:00"  # when the work stopped; the server hears of it later


def save(who, lane, text, title=None, token=None, late=False, repo="agent", operator=None, **more):
    """What a computer's agent does when its person stops for the day; returns the session's id."""
    host = HostContext("host-7.example", "editor", "/work")
    session, _ = sessions.open_session(who, operator or who, f"git.example.com/{who}/{repo}", title=title, lane=lane, host=host)
    before = None if late else next(iter(sessions.list_checkpoints(session.session_id, 1)), None)
    sessions.checkpoint(session.session_id, next_action=text, host=host, source_token_id=token, check_previous=True,
                        event_id=str(uuid.uuid4()), occurred_at=FRIDAY,
                        expected_checkpoint_id=before and before["checkpoint_id"], **more)
    return session.session_id


def put_aside(acme, session_id, when, end=sessions.park_session):
    end(session_id)
    conn = acme.connect()
    conn.execute("UPDATE agent_sessions SET updated_at = ? WHERE session_id = ?", [when, session_id])
    conn.commit()
    conn.close()


def test_the_phone_shows_where_work_stopped_and_only_to_its_owner(acme):
    laptop = enroll(acme, "ana")
    ana, ben = (Browser(acme).sign_in(f"{who}@example.com") for who in ("ana", "ben"))
    for page in (ana("GET", "/").body, ana("GET", "/work").body):
        assert "Nothing yet. When your agent saves where you stopped" in page
    save("ana", "dev/laptop", "Count the pumps", token=laptop["session_token_id"])
    mine = save("ana", "dev/laptop", "Send <b>the</b> price list to Ben", token=laptop["session_token_id"],
                open_plan_path="docs/plan/prices.md", decisions=["Two decimals & no cents"])
    his = save("ben", "dev/desk", "Order flour")

    home = ana("GET", "/").body
    assert "Send &lt;b&gt;the&lt;/b&gt; price list to Ben" in home and "<b>the" not in home
    assert "Count the pumps" not in home and "Order flour" not in home, "the last one of each line, and her own"
    computer = "laptop" if acme.connect().dialect == "mysql" else "host-7.example"  # without a table of tokens: what it calls itself
    assert f"{pages.when(FRIDAY, ZoneInfo(acme.config().timezone))} on {computer}</p>" in home
    assert f'href="/work?id={mine}">agent · laptop</a>' in home
    whole = ana("GET", f"/work?id={mine}").body
    assert whole.index("price list") < whole.index("Count the pumps") and "In progress · git.example.com/ana/agent" in whole
    assert "Plan: docs/plan/prices.md" in whole and "<li>Two decimals &amp; no cents</li>" in whole
    assert "To continue on another computer" in whole and "agentloom-session resume --lane dev/laptop</code>" in whole

    assert "price list" not in ben("GET", "/").body + ben("GET", "/work").body and "Order flour" in ben("GET", "/").body
    refused, unknown = ben("GET", f"/work?id={mine}"), ben("GET", "/work?id=nothing-like-it")
    assert refused.status == unknown.status == 404 and refused.body == unknown.body, "asking does not tell which"
    assert ana("GET", f"/work?id={his}").status == 404 and Browser(acme)("GET", f"/work?id={mine}").to == "/login"
    looked = [(e["agent"], e["reason"]) for e in acme.service.policy.audit.entries if e["tool"] == "web/work"]
    assert ("ana", "ok") in looked and ("ben", "not_yours") in looked and "price" not in str(acme.service.policy.audit.entries)


def test_each_line_of_work_is_listed_once_and_a_cut_list_says_so(acme, monkeypatch):
    from agentloom_runtime.teamserver import web

    ana = Browser(acme).sign_in("ana@example.com")
    put_aside(acme, save("ana", "Prices", "Old prices"), "2036-01-01 00:00:00")
    save("ana", "prices", "New prices")  # the lane was taken up again
    put_aside(acme, save("ana", "pump", "Pump: last", title="The pump"), "2036-03-02 00:00:00")
    put_aside(acme, save("ana", "pump", "Pump: first", title="The pump"), "2036-03-01 00:00:00")
    assert sessions.resume("ana", "ana", "git.example.com/ana/agent", lane="pump").checkpoint["next_action"] == "Pump: last"
    over = save("ana", "pump", "Pack the bag")
    put_aside(acme, over, "2036-03-03 00:00:00", sessions.close_session)  # over, though it is the newest of its lane
    assert "agentloom-session resume" not in ana("GET", f"/work?id={over}").body
    empty, _ = sessions.open_session("ana", "ana", "git.example.com/ana/other", lane="dev/desk")
    conn = acme.connect()  # to the database "Ana" and "ana" are one name
    conn.execute("UPDATE agent_sessions SET agent_id = 'Ana' WHERE session_id = ?", [save("ana", "old", "Of somebody before her")])
    conn.commit()
    conn.close()
    page = ana("GET", "/work").body
    going_on, _, parked = page.partition("<h2>Parked</h2>")
    assert "New prices" in going_on and "Pump: last" in parked and ">agent · The pump</a>" in parked
    assert not [old for old in ("Old prices", "Pump: first", "Pack the bag", "somebody before her") if old in page]
    assert "nothing saved yet" in going_on and "Nothing saved yet" in ana("GET", f"/work?id={empty.session_id}").body
    assert "Pump" not in ana("GET", "/").body and "All your work" in ana("GET", "/").body
    assert "are shown" not in page
    monkeypatch.setattr(web, "LANES", 2)
    cut = ana("GET", "/work").body
    assert "Only 2 are shown" in cut and "New prices" in cut and "Pump" not in cut, "what is in progress comes first, whatever its date"

    long = save("ana", "prices", "word " * 200)
    assert ana("GET", "/").body.count("word") < 60 and ana("GET", "/work").body.count("word") == 200
    monkeypatch.setattr(web, "CHECKPOINTS", 1)
    assert "The last 1." in ana("GET", f"/work?id={long}").body and "New prices" not in ana("GET", f"/work?id={long}").body


def test_two_repositories_on_one_computer_can_be_told_apart_and_the_command_finds_the_work(acme):
    ana = Browser(acme).sign_in("ana@example.com")
    for repo, operator in (("agent", None), ("shop", None), ("shop", "a.smith")):
        save("ana", "dev/laptop", f"Go on in {repo}", repo=repo, operator=operator)
    page = ana("GET", "/").body
    assert page.count(">agent · laptop</a>") == page.count(">shop · laptop</a>") == page.count(">shop · laptop (a.smith)</a>") == 1
    whole = ana("GET", f"/work?id={save('ana', 'price list', 'Round them', operator='a.smith')}").body
    assert "To continue on a computer" in whole
    assert whole.count(html.escape("--lane 'price list' --operator a.smith") + "</code>") == 2
    local, _ = sessions.open_session("ana", "ana", "local:diary", lane="default")
    assert ">diary · default</a>" in ana("GET", "/work").body


def test_a_checkpoint_that_came_too_late_is_not_shown_as_the_last(acme):
    """Two computers saved from the same point; the store keeps the second, but it is not where the work is."""
    ana = Browser(acme).sign_in("ana@example.com")
    mine = save("ana", "prices", "What counts")
    save("ana", "prices", "Came too late", late=True)
    sessions.checkpoint(mine, payload=dict(sessions.AUTO_CHECKPOINT_PAYLOAD), next_action="What counts")
    for url in ("/", "/work", f"/work?id={mine}"):
        body = ana("GET", url).body
        assert "What counts" in body and "Came too late" not in body and "saved automatically" in body, url

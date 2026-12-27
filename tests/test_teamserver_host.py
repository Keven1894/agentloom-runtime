"""The team server's machine side: backups and their warnings, the files it writes, the hourly look, members.

``mysql`` and ``mysqldump`` are stand-ins on PATH that keep "databases" as files.
"""

from __future__ import annotations

import gzip
import json
from datetime import date, timedelta

import pytest

from agentloom_runtime.kg import team as knowledge
from agentloom_runtime.teamserver import backup, cli, host
from agentloom_runtime.teamserver import config as settings
from agentloom_runtime.teamserver.config import parse
from test_team_kg import C1, SETTINGS, chunks, conn, db, fake_embed  # noqa: F401 - fixtures
from test_teamserver import TOML

MYSQL = """#!/bin/bash
# databases are files: one "table rows" line per table
here="$(dirname "$0")/dbs"; mkdir -p "$here"
db="${!#}"; case "$db" in -B|root) db=;; esac
if [ "$1" != -u ]; then exit 9; fi
input="$(cat)"
case "$input" in
  *information_schema*) name="$(sed -n "s/.*TABLE_SCHEMA = '\\([a-z_]*\\)'.*/\\1/p" <<<"$input")"; [ -f "$here/$name" ] && cut -d' ' -f1 "$here/$name" ;;
  *"UNION ALL"*|"SELECT '"*) tr ' ' '\\t' < "$here/$db" ;;
  "DROP DATABASE IF EXISTS"*CREATE*) : > "$here/agentloom_team_restore_test" ;;
  "DROP DATABASE IF EXISTS"*) rm -f "$here/agentloom_team_restore_test" ;;
  *) grep -v '^--' <<<"$input" > "$here/$db" ;;
esac
exit 0
"""
DUMP = """#!/bin/bash
here="$(dirname "$0")"
[ -f "$here/dump_fails" ] && { echo "Got error: 2013 Lost connection" >&2; exit 2; }
echo "-- MySQL dump"; cat "$here/dbs/agentloom_team"
[ -f "$here/dump_short" ] || echo "-- Dump completed on 2027-01-15"
"""


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def box(tmp_path, monkeypatch):
    for name, text in (("mysql", MYSQL), ("mysqldump", DUMP)):
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o755)
    (tmp_path / "dbs").mkdir()
    (tmp_path / "dbs/agentloom_team").write_text("messages 4\nteam_codes 2\n")
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    return tmp_path


@pytest.fixture
def work(box):
    sent = []
    b = backup.Backups(parse(TOML), lambda *m: sent.append(m), directory=box / "store", status_file=box / "backup.json",
                       now=Clock())
    b.sent = sent
    return b


def test_a_backup_is_verified_stored_and_restored_once_a_week(work):
    status = work.run()
    assert status["state"] == "ok" and status["last_restore_test"] == status["last_good"] == int(work.now.t)
    [path] = backup.files(work.directory)
    assert path.stat().st_mode & 0o077 == 0 and work.directory.stat().st_mode & 0o077 == 0
    assert b"messages 4" in gzip.decompress(path.read_bytes()) and work.sent == []
    work.now.t += 86400
    assert work.run()["last_restore_test"] == int(work.now.t) - 86400
    work.now.t += 6 * 86400
    assert work.run()["last_restore_test"] == int(work.now.t)


@pytest.mark.parametrize("flag,says", [("dump_fails", "Lost connection"), ("dump_short", "not complete")])
def test_a_failed_backup_is_mailed_and_keeps_the_last_good_one_on_record(work, box, flag, says):
    work.run()
    good = work.status()["last_good"]
    (box / flag).touch()
    work.now.t += 86400
    with pytest.raises(backup.BackupError, match=says):
        work.run()
    status = work.status()
    assert (status["state"], status["last_good"]) == ("failed", good) and says in status["error"]
    [(to, _subject, body)] = work.sent
    assert to == "ana@example.com" and says in body
    assert len(backup.files(work.directory)) == 1
    (box / flag).unlink()
    work.now.t += 86400
    assert work.run()["state"] == "ok" and not list(work.directory.glob("*.part"))


def test_a_restore_that_loses_rows_and_a_failed_copy_are_told(work, box):
    path = work.dump()
    note = json.loads((path.parent / f"{path.name}.json").read_text())
    note["rows_before"]["messages"] = note["rows_after"]["messages"] = 9
    (path.parent / f"{path.name}.json").write_text(json.dumps(note))
    with pytest.raises(backup.BackupError, match="messages has 4 rows; the live one had 9 to 9"):
        work.restore_test(path)
    assert not (box / "dbs/agentloom_team_restore_test").exists()
    path.write_bytes(path.read_bytes()[:-9])
    with pytest.raises(backup.BackupError, match="cannot be unpacked"):
        work.restore_test(path)

    config = parse(TOML + '\n[backup]\ncopy_command = ["cp", "{file}", "' + str(box / "nowhere/x") + '"]\n')
    other = backup.Backups(config, lambda *m: work.sent.append(m), directory=box / "b2", status_file=box / "b2.json",
                           now=work.now)
    with pytest.raises(backup.BackupError, match="cp failed"):
        other.run()
    assert other.status()["state"] == "copy_failed" and other.status()["last_good"] and len(work.sent) == 1


def test_the_copy_elsewhere_can_rebuild_the_server(work, box, monkeypatch):
    settings_file, away = box / "team.toml", box / "away"
    settings_file.write_text(TOML)
    away.mkdir()
    monkeypatch.setenv(settings.PATH_ENV, str(settings_file))
    config = parse(TOML + f'\n[backup]\ncopy_command = ["cp", "{{file}}", "{away}"]\n')
    other = backup.Backups(config, lambda *m: None, directory=box / "b2", status_file=box / "b2.json", now=work.now)
    other.run()
    assert {p.suffix for p in away.iterdir()} == {".gz", ".toml"}
    backup.verify(next(away.glob("*.gz")))


def test_a_mail_failure_does_not_hide_the_backup_failure(work, box):
    def broken(*_):
        raise RuntimeError("no mail")
    work.send = broken
    (box / "dump_fails").touch()
    with pytest.raises(backup.BackupError, match="Lost connection"):
        work.run()
    assert work.status()["state"] == "failed"


def test_what_is_kept(work):
    today = date(2027, 6, 30)
    names = [f"acme-{today - timedelta(days=n)}-031500.sql.gz" for n in range(400)]
    kept = backup.to_keep(names, 14, 8, 12)
    assert set(names[:14]) <= kept and len(kept) <= 14 + 8 + 12
    assert len({n[5:12] for n in kept}) == 12  # a file in each of twelve months
    assert backup.to_keep(names[300:302], 14, 8, 12) == set(names[300:302])  # old files stay when nothing newer exists
    work.directory.mkdir()
    for name in [*names, "notes.sql.gz", "other-2020-01-01-000000.sql.gz"]:
        (work.directory / name).write_text("")
    work.prune()
    left = {p.name for p in work.directory.iterdir()}
    assert left == kept | {"notes.sql.gz", "other-2020-01-01-000000.sql.gz"}  # not ours to delete


def test_the_files_of_the_server():
    config = parse(TOML.replace('domain = "team.example.com"', 'domain = "team.example.com"\ntls = "internal"\nport_base = 9100'))
    files = {p.name: text for p, text in host.rendered(config).items()}
    site = files["agentloom-team.caddy"]
    assert "tls internal" in site and "handle_path /session/*" in site
    assert [f"127.0.0.1:{p}" in site for p in (9100, 9101, 9102)] == [True] * 3
    session = files["agentloom-team-session.service"]
    assert all(flag in session for flag in ("--private-sessions", "--guarded-agent *", "--device-lane-agent *", "--port 9101"))
    assert all("NoNewPrivileges=yes" in files[f"{s}.service"] and "User=agentloom-team" in files[f"{s}.service"] for s in host.SERVICES)
    assert "America/New_York" in files["agentloom-team-backup.timer"]
    assert not any("PASSWORD" in text for text in files.values())
    quiet = host.rendered(parse(TOML.replace('domain = "team.example.com"', 'domain = "team.example.com"\nweb = false')))
    assert not any(p.name == "agentloom-team-web.service" for p in quiet) and len(quiet) == len(files) - 1


def test_secrets_are_kept_private_and_checked(tmp_path):
    path = tmp_path / "server.env"
    host.write_env({"B": "2", "A": "x=y"}, path)
    assert path.stat().st_mode & 0o777 == 0o600 and host.read_env(path) == {"A": "x=y", "B": "2"}
    with pytest.raises(host.HostError, match="A has a space"):
        host.write_env({"A": "one two"}, path)
    assert host.read_env(path) == {"A": "x=y", "B": "2"}


def test_only_a_newer_version_is_an_upgrade(monkeypatch):
    monkeypatch.setattr(host.os, "geteuid", lambda: 0)
    monkeypatch.setattr(host, "installed_version", lambda: "0.13.0")
    for version, says in (("0.12.9", "not newer"), ("0.13.0", "not newer"), ("latest", "name a version")):
        with pytest.raises(host.HostError, match=says):
            host.upgrade(version, None, lambda: pytest.fail("must not back up"))
    assert host.version_key("0.13.0") > host.version_key("0.9.10") > host.version_key("nonsense")


def test_the_hourly_look_mails_a_lasting_problem_once_a_day(tmp_path):
    config, sent, clock = parse(TOML), [], Clock()
    state = {"bad": True}

    def look():
        return [host.Finding("FAIL" if state["bad"] else "ok", "disk", "1 GB free of 40"), host.Finding("warn", "backup copy", "-")]

    def tick():
        clock.t += 3600
        return host.watch(config, lambda *m: sent.append(m), memory=tmp_path / "watch.json", look=look, now=clock)

    tick()
    assert sent == []  # once can be a restart
    tick()
    assert len(sent) == 1 and "disk: 1 GB" in sent[0][2] and "backup copy" not in sent[0][2]
    for _ in range(22):
        tick()
    assert len(sent) == 1
    tick(), tick()
    assert len(sent) == 2
    state["bad"] = False
    tick()
    state["bad"] = True
    tick()
    assert len(sent) == 2


def test_backup_findings_name_an_old_and_a_failed_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "STATE_DIR", tmp_path)
    monkeypatch.setattr(host, "DIRECTORY", tmp_path)
    config = parse(TOML)

    def first(**status):
        (tmp_path / "backup.json").write_text(json.dumps(status))
        return host.backup_findings(config, now=1_000_000)[0]

    assert first().state == "FAIL" and "none yet" in first().text
    assert "50 hours old" in first(state="ok", last_good=1_000_000 - 50 * 3600).text
    assert first(state="copy_failed", error="x", last_good=999_000).state == "FAIL"
    assert first(state="ok", last_good=999_000).state == "ok"


def test_changing_the_search_mode_moves_every_row(conn):  # noqa: F811
    knowledge.sync_instance(conn, "ben", chunks("b1", "b2"), settings=SETTINGS, commit_sha=C1, embed=fake_embed)
    assert knowledge.reindex(conn, knowledge.KEYWORDS) == 2 and knowledge.reindex(conn, knowledge.KEYWORDS) == 0
    words = knowledge.TeamSettings(owner_instance="owner-inst", embedding_model=knowledge.KEYWORDS)
    again = knowledge.sync_instance(conn, "ben", chunks("b1", "b2"), settings=words, commit_sha=C1, expected_last_commit=C1)
    assert again.summary["unchanged"] == 2
    with pytest.raises(RuntimeError, match="1 vectors for 2 rows"):
        knowledge.reindex(conn, "m", embed=lambda texts, model: [[1.0]])
    assert knowledge.reindex(conn, "m", embed=fake_embed) == 2


def test_members_from_the_command_line(tmp_path, monkeypatch, capsys):
    path = tmp_path / "team.toml"
    path.write_text(TOML)
    path.chmod(0o640)
    monkeypatch.setenv(settings.PATH_ENV, str(path))
    assert cli.main(["member", "add", "dee", "--name", "Dee Example", "--email", "dee@example.com"]) == 0
    assert "--name dee --team-of" in capsys.readouterr().out and settings.load(path).member("dee")
    assert path.stat().st_mode & 0o777 == 0o640
    before = path.read_text()
    assert cli.main(["member", "add", "eli", "--name", "Eli", "--email", "not-an-address"]) == 2
    assert cli.main(["member", "remove", "ana"]) == 2  # the contact
    assert "contact" in capsys.readouterr().err and path.read_text() == before
    assert cli.main(["init"]) == 2 and path.read_text() == before

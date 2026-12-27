"""``agentloom-team-server``: set up and look after a team's server. Run it on the server, as root.

    agentloom-team-server init                      write a settings file to edit
    agentloom-team-server set-secret NAME           EMAIL_APP_PASSWORD or OPENAI_API_KEY; asks, shows nothing
    agentloom-team-server install                   put everything in place; run it again after changing settings
    agentloom-team-server check                     what works and what does not
    agentloom-team-server test-mail                 a message to the team's contact

    agentloom-team-server member list | add ID --name N --email E | remove ID | revoke ID [DEVICE]
    agentloom-team-server backup | restore-test | restore FILE --yes
    agentloom-team-server upgrade VERSION           backs up first; goes back if the new version does not answer
    agentloom-team-server reindex                   after changing [search] embedding_model

Members register their own computers; no token is ever handed over by an administrator.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from agentloom_runtime.kg import team as knowledge
from agentloom_runtime.teamserver import backup as backups
from agentloom_runtime.teamserver import config as settings
from agentloom_runtime.teamserver import host, mail
from agentloom_runtime.teamserver.config import ConfigError, Member, TeamConfig


def _team(config: TeamConfig) -> Any:
    """The server's own objects, for commands that change its data."""
    from agentloom_runtime.teamserver.app import Team

    host.use_env()
    return Team(lambda: config)


def _backups(config: TeamConfig) -> backups.Backups:
    host.use_env()
    return backups.Backups(config, lambda to, subject, body: mail.send(config, to, subject, body))


def _replace(path: Path, text: str) -> None:
    """Change the settings file in one step, keeping its owner and mode; the services read it at any time."""
    st = path.stat()
    new = path.with_name(path.name + ".new")
    new.write_text(text, encoding="utf-8")
    if os.geteuid() == 0:
        os.chown(new, st.st_uid, st.st_gid)
    new.chmod(st.st_mode & 0o777)
    new.replace(path)


def cmd_init(a: argparse.Namespace) -> int:
    path = settings.config_path()
    if path.exists():
        raise ConfigError(f"{path} exists already; edit it")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(settings.SAMPLE, encoding="utf-8")
    print(f"Wrote {path}. Put in your company, domain and people, then run:\n"
          f"  agentloom-team-server set-secret {mail.PASSWORD_ENV}\n  agentloom-team-server install")
    return 0


def cmd_set_secret(a: argparse.Namespace) -> int:
    value = (getpass.getpass(f"{a.name} (not shown): ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if a.name == mail.PASSWORD_ENV:
        value = value.replace(" ", "")  # Google shows an app password in groups of four
    if not value:
        raise ConfigError("nothing was entered; nothing changed")
    host.write_env({**host.read_env(), a.name: value})
    print(f"{a.name} is set." + (" Run: agentloom-team-server install" if host.installed_version() else ""))
    return 0


def cmd_install(a: argparse.Namespace) -> int:
    config = settings.load()
    host.install(config)
    if not (host.STATE_DIR / "backup.json").exists():
        print("making the first backup ...")
        _backups(config).run()
    return cmd_check(a)


def cmd_check(a: argparse.Namespace) -> int:
    config = settings.load()
    host.use_env()
    found = host.check(config, lambda: _team(config).devices.strangers())
    for f in found:
        print(f"[{f.state:<4}] {f.label:<24} {f.text}")
    bad = sum(f.state == "FAIL" for f in found)
    print(f"\n{bad} problem(s)." if bad else f"\nReady. Members sign in at {config.url} and register their computers with "
          f"{config.url} as the server address.")
    return 1 if bad else 0


def cmd_test_mail(a: argparse.Namespace) -> int:
    config = settings.load()
    host.use_env()
    to = config.contact_member
    mail.send(config, to.email, f"{config.name}: test message",
              f"The server at {config.url} can send mail. Nothing to do.\n")
    print(f"the mail server took a message for {to.id}; ask {to.name} whether it arrived, and not as spam")
    return 0


def _left_behind(config: TeamConfig, member_id: str) -> bool:
    conn = _team(config).connect()
    try:
        return any(conn.execute(sql, [member_id] * sql.count("?")).fetchone() for sql in (
            "SELECT id FROM messages WHERE reporter = ? OR recipient = ? LIMIT 1",
            "SELECT session_id FROM agent_sessions WHERE agent_id = ? LIMIT 1"))
    finally:
        conn.close()


def cmd_member(a: argparse.Namespace) -> int:
    path = settings.config_path()
    config = settings.load(path)
    if a.what == "list":
        devices = _team(config).devices
        for m in config.members:
            names = ", ".join(d["device"] for d in devices.of(m.id)) or "no computer yet"
            print(f"{m.id:<20} {m.name:<28} {m.email:<36} {names}")
        return 0
    if a.what == "add":
        if not a.same_person and config.member(a.id) is None and host.installed_version() and _left_behind(config, a.id):
            raise ConfigError(f"{a.id} was a member before, and their messages and work sessions are still here; whoever has "
                              "this id can read them. The same person coming back? Add --same-person. Somebody else? "
                              "Choose another id")
        _replace(path, settings.with_member(path.read_text(encoding="utf-8"), Member(a.id, a.name.strip(), a.email.strip())))
        print(f"{a.id} is a member now and can sign in at {config.url}. On {a.name}'s computer:\n"
              f"  1. no agent there yet? agentloom init . --name {a.id} --team-of {config.id} --service-url {config.url}\n"
              f"  2. in the agent's folder: python3 scripts/enroll_device.py --device <a short name for the computer>")
        return 0
    if a.what == "revoke":
        n = _team(config).devices.revoke(a.id, a.device)
        print(f"ended {n} token(s) of {a.id}" + (f" on {a.device}" if a.device else " on every computer"))
        return 0
    text = path.read_text(encoding="utf-8")
    changed = settings.without_member(text, a.id) if config.member(a.id) else None  # checked before anything is written
    if changed:
        _replace(path, changed)
        config = settings.load(path)
    server = _team(config)
    tokens = server.devices.revoke(a.id)
    conn = server.connect()
    try:
        rows = knowledge.remove_instance(conn, a.id)
        conn.execute("DELETE FROM team_web_sessions WHERE member = ?", [a.id])
        conn.commit()
    finally:
        conn.close()
    labels = server.spaces.forget(a.id, actor=config.id)
    print(f"{a.id} is out: {tokens} token(s) ended, knowledge and shares removed ({rows}, {labels}). Their messages stay in "
          "their colleagues' threads, and their work sessions stay in the database, readable by nobody.")
    return 0


def cmd_backup(a: argparse.Namespace) -> int:
    status = _backups(settings.load()).run()
    print(f"backup ok: {status['file']}, {status['bytes'] // 1024} KB")
    return 0


def cmd_restore_test(a: argparse.Namespace) -> int:
    rows = _backups(settings.load()).restore_test()
    print(f"the newest backup restores: {len(rows)} tables, {sum(rows.values())} rows")
    return 0


def cmd_restore(a: argparse.Namespace) -> int:
    config, path = settings.load(), Path(a.file)
    work = _backups(config)
    if not path.is_file() and (work.directory / a.file).is_file():
        path = work.directory / a.file
    if not path.is_file():
        raise backups.BackupError(f"no such file; there are: {', '.join(p.name for p in backups.files(work.directory)) or 'none'}")
    backups.verify(path)
    if not a.yes:
        print(f"This replaces everything on the server with {path.name}. "
              + ("The present state is NOT kept. " if a.discard_present else "A backup of the present state is made first. ")
              + "Nothing has changed yet; run it again with --yes.")
        return 1
    names = host.services(config)
    host.run("systemctl", "stop", *names)
    try:
        ended, kept = ({}, None) if a.discard_present else (backups.ended_tokens(work.database), work.dump())
        backups.mysql(f"DROP DATABASE IF EXISTS {work.database}; CREATE DATABASE {work.database} "
                      "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
        backups.load(path, work.database)
        host.apply_pending()  # the file may be from an earlier version
        backups.end_tokens(work.database, ended)
    finally:
        host.run("systemctl", "start", *names)
    print(f"restored {path.name}; "
          + (f"the state before is in {kept.name}\nComputers stopped since then stay stopped." if kept else
             "the state before was not kept.\nCOMPUTERS STOPPED SINCE THEN WORK AGAIN: look at `member list` and stop them "
             "with `member revoke ID DEVICE`.")
          + " Everyone signs in to the web page again. Knowledge, messages and shares are as they were then: a share "
            "taken back later is live again until its owner takes it back.")
    return 0 if all(host.answers(config).values()) else 1


def cmd_upgrade(a: argparse.Namespace) -> int:
    host.upgrade(a.version, a.source, lambda: _backups(settings.load()).run())
    return 0


def cmd_watch(a: argparse.Namespace) -> int:
    config = settings.load()
    host.use_env()
    bad = host.watch(config, lambda to, subject, body: mail.send(config, to, subject, body))
    for f in bad:
        print(f"{f.label}: {f.text}")
    return 1 if bad else 0


def cmd_reindex(a: argparse.Namespace) -> int:
    config = settings.load()
    host.use_env()
    from agentloom_runtime.db import connect

    conn = connect()
    try:
        n = knowledge.reindex(conn, config.embedding_model)
    finally:
        conn.close()
    host.run("systemctl", "restart", *host.services(config))
    print(f"{n} item(s) indexed for search by " + ("words" if config.embedding_model == knowledge.KEYWORDS else "meaning"))
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="agentloom-team-server", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("init", cmd_init), ("install", cmd_install), ("check", cmd_check), ("test-mail", cmd_test_mail),
                     ("backup", cmd_backup), ("restore-test", cmd_restore_test), ("watch", cmd_watch), ("reindex", cmd_reindex)):
        sub.add_parser(name).set_defaults(fn=fn)
    p = sub.add_parser("set-secret")
    p.add_argument("name", choices=host.SECRETS)
    p.set_defaults(fn=cmd_set_secret)
    p = sub.add_parser("restore")
    p.add_argument("file")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--discard-present", action="store_true", help="when the present database cannot be read any more")
    p.set_defaults(fn=cmd_restore)
    p = sub.add_parser("upgrade")
    p.add_argument("version")
    p.add_argument("--source", help="a file or address to take the package from (default: its release on GitHub)")
    p.set_defaults(fn=cmd_upgrade)
    member = sub.add_parser("member")
    member.set_defaults(fn=cmd_member)
    what = member.add_subparsers(dest="what", required=True)
    what.add_parser("list")
    p = what.add_parser("add")
    p.add_argument("id")
    p.add_argument("--name", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--same-person", action="store_true", help="the id was used before, by this person")
    what.add_parser("remove").add_argument("id")
    p = what.add_parser("revoke")
    p.add_argument("id")
    p.add_argument("device", nargs="?")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    a = parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # in order with what the programs it starts print, also in a pipe
    try:
        return a.fn(a)
    except (ConfigError, host.HostError, backups.BackupError, mail.MailError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except PermissionError as exc:
        print(f"error: {exc.filename or exc}: run this as root (sudo)", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

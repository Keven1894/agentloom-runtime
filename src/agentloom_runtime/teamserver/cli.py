"""``agentloom-team-server``: set up and look after a team's server. Run it on the server, as root.

    agentloom-team-server init                      write a settings file to edit
    agentloom-team-server set-secret NAME           EMAIL_APP_PASSWORD or OPENAI_API_KEY; asks, shows nothing
    agentloom-team-server install                   put everything in place; run it again after changing settings
    agentloom-team-server check                     what works and what does not
    agentloom-team-server test-mail                 a message to the team's contact

    agentloom-team-server member list | add ID --name N --email E | invite ID | remove ID | revoke ID [DEVICE]
    agentloom-team-server backup | restore-test | restore FILE --yes
    agentloom-team-server upgrade VERSION           backs up first; goes back if the new version does not answer
    agentloom-team-server reindex                   after changing [search] embedding_model; also applies the settings

Members register their own computers; no token is ever handed over by an administrator.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from agentloom_runtime.kg import spaces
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
    try:
        settings.keep_good(path)
    except (OSError, ConfigError) as exc:  # what the command does next, such as ending somebody's access, matters more
        print(f"warning: no copy of the settings could be kept: {exc}", file=sys.stderr)


def cmd_init(a: argparse.Namespace) -> int:
    path = settings.config_path()
    if path.exists():
        raise ConfigError(f"{path} exists already; edit it")
    kept = settings.last_good(path)
    if kept.is_file():
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(kept.stat().st_mtime))
        raise ConfigError(f"{path} is gone, but this server had settings, and {kept} is a copy of {when}. It lets everyone in "
                          f"who was a member then. So look at its members first; then: cp {kept} {path} && "
                          "agentloom-team-server install")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(settings.SAMPLE, encoding="utf-8")
    print(f"Wrote {path}. Put in your company, domain and people, then run:\n"
          f"  agentloom-team-server set-secret {mail.PASSWORD_ENV}\n  agentloom-team-server install")
    return 0


def cmd_set_secret(a: argparse.Namespace) -> int:
    value = (getpass.getpass(f"{a.name} (not shown): ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if a.name == mail.PASSWORD_ENV and re.fullmatch(r"[a-z]{4}(\s+[a-z]{4}){3}", value):
        value = "".join(value.split())  # Google shows an app password in groups of four, with spaces of another kind
    if not value:
        raise ConfigError("nothing was entered; nothing changed")
    host.write_env({**host.read_env(), a.name: value})
    print(f"{a.name} is set." + (" Run: agentloom-team-server install" if host.installed_version() else ""))
    return 0


def cmd_install(a: argparse.Namespace) -> int:
    config = settings.load()
    host.install(config)
    settings.keep_good()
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


def _on_record(config: TeamConfig, member_id: str) -> dict[str, int]:
    """What the server holds under this id. The last two stay when a member leaves."""
    counted = {
        "computers and browsers signed in": (("SELECT COUNT(*) AS n FROM team_web_sessions WHERE member = ?", 1),),
        "knowledge": ((f"SELECT COUNT(*) AS n FROM {knowledge.TEAM_TABLE} WHERE instance_id = ?", 1),
                      (f"SELECT COUNT(*) AS n FROM {knowledge.STATE_TABLE} WHERE instance_id = ?", 1)),
        "shares and groups": (
            (f"SELECT COUNT(*) AS n FROM {spaces.LABEL_TABLE} WHERE owner_instance = ? OR (audience_kind = 'person' AND audience_id = ?)", 2),
            (f"SELECT COUNT(*) AS n FROM {spaces.MEMBER_TABLE} WHERE member_instance = ?", 1)),
        "messages": (("SELECT COUNT(*) AS n FROM messages WHERE reporter = ? OR recipient = ?", 2),),
        "work sessions": (("SELECT COUNT(*) AS n FROM agent_sessions WHERE agent_id = ?", 1),),
    }
    server = _team(config)
    conn = server.connect()
    try:
        out = {what: sum(int(conn.execute(sql, [member_id] * times).fetchone()["n"]) for sql, times in queries)
               for what, queries in counted.items()}
    finally:
        conn.close()
    out["computers and browsers signed in"] += sum(len(d["token_ids"]) for d in server.devices.of(member_id))
    return {what: n for what, n in out.items() if n}


STAYS = {"messages", "work sessions"}
MANUAL = "https://keven1894.github.io/AgentLoom/manual/08-working-as-a-team/#2-join-a-team"


def _invitation(config: TeamConfig, member: Member) -> str:
    return (f"Send this to {member.name}:\n\n"
            f"  You are in the team {config.name}. On your phone: {config.url} (sign in with {member.email})\n"
            f"  On your computer: {MANUAL}\n"
            f"  Your member id is {member.id}, the team's id is {config.id}, the server is {config.url}. The two commands for you:\n"
            f"    agentloom init . --name {member.id} --team-of {config.id} --service-url {config.url} --pack general\n"
            f"    python3 scripts/enroll_device.py --device <a short name for the computer>    (Windows: py -3 ...)")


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
        found = {} if a.same_person or config.member(a.id) or not host.installed_version() else _on_record(config, a.id)
        if found:
            raise ConfigError(f"{a.id} was a member before: the server still has {', '.join(found)} under this id, and whoever "
                              "has the id gets them. The same person coming back? Add --same-person. Somebody else? "
                              "Choose another id")
        member = Member(a.id, a.name.strip(), a.email.strip())
        _replace(path, settings.with_member(path.read_text(encoding="utf-8"), member))
        print(f"{a.id} is a member now. {_invitation(config, member)}")
        return 0
    if a.what == "invite" and config.member(a.id):
        print(_invitation(config, config.member(a.id)))
        return 0
    if config.member(a.id) is None and (a.what == "invite" or not _on_record(config, a.id).keys() - STAYS):
        raise ConfigError(f"there is no member {a.id}; there are: {', '.join(m.id for m in config.members)}")
    server = _team(config)
    if a.what == "revoke":
        if a.device is not None and not a.device.strip():
            raise ConfigError("the name of the computer is empty; leave it out to stop all of them")
        has = [d["device"] for d in server.devices.of(a.id)]
        if a.device and a.device not in has:
            raise ConfigError(f"{a.id} has no computer {a.device}; there are: {', '.join(has) or 'none'}")
        server.devices.revoke(a.id, a.device)
        browsers = 0 if a.device else _sign_out(server, a.id)
        print(f"stopped: {a.device or ', '.join(has) or 'no computer was registered'}"
              + ("" if a.device else f"; {browsers} browser(s) signed out of the web page")
              + ("\nThe web page stays signed in; to end that too: member revoke " + a.id if a.device else ""))
        return 0
    text = path.read_text(encoding="utf-8")
    if config.member(a.id):
        _replace(path, settings.without_member(text, a.id))  # refuses before anything is written
        config = settings.load(path)
        server = _team(config)
    tokens, browsers = server.devices.revoke(a.id), _sign_out(server, a.id)
    conn = server.connect()
    try:
        rows = knowledge.remove_instance(conn, a.id)["rows_deleted"]
    finally:
        conn.close()
    labels = server.spaces.forget(a.id, actor=config.id)
    print(f"{a.id} is out. Ended: {tokens} token(s) and {browsers} browser(s). Removed: {rows} piece(s) of knowledge, "
          f"{labels['labels_deleted']} share(s), {labels['spaces_deleted']} group(s). Their messages stay in their colleagues' "
          "threads, and their work sessions stay in the database, readable by nobody.")
    return 0


def _sign_out(server: Any, member_id: str) -> int:
    """End a member's sessions on the web page."""
    conn = server.connect()
    try:
        n = conn.execute("SELECT COUNT(*) AS n FROM team_web_sessions WHERE member = ? AND revoked_at IS NULL",
                         [member_id]).fetchone()["n"]
        conn.execute("DELETE FROM team_web_sessions WHERE member = ?", [member_id])
        conn.commit()
        return int(n)
    finally:
        conn.close()


def _stopped(*_: Any) -> None:
    raise backups.Stopped("it was stopped before it was done: it ran for hours, or the machine was shut down")


def cmd_backup(a: argparse.Namespace) -> int:
    config, problem = settings.load_or_last_good()
    before = signal.signal(signal.SIGTERM, _stopped)  # the timer's limit: told like every other failure
    try:
        status = _backups(config).run()
    finally:
        signal.signal(signal.SIGTERM, before)
    print(f"backup ok: {status['file']}, {status['bytes'] // 1024} KB")
    if problem:
        raise ConfigError(f"{problem}. The backup was made with the last good settings")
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
    if work.half.exists() and not a.discard_present:
        last = work.half.read_text(encoding="utf-8").strip()
        raise backups.BackupError("an earlier restore broke off, so there is no whole state to keep: add --discard-present"
                                  + (f". The last whole state is in {last}" if last else ""))
    if not a.yes:
        print(f"This replaces everything on the server with {path.name}. "
              + ("The present state is NOT kept. " if a.discard_present else "A backup of the present state is made first. ")
              + "Nothing has changed yet; run it again with --yes.")
        return 1
    print(f"loading {path.name} into a database of its own first ...")
    holds = backups.try_load(path)  # while everything still runs: a file that does not load changes nothing
    print(f"it holds {holds.get(knowledge.TEAM_TABLE, 0)} piece(s) of knowledge, {holds.get('messages', 0)} message(s) and "
          f"{holds.get('agent_sessions', 0)} work session(s)")
    names, kept = host.services(config), None
    try:
        host.run("systemctl", "stop", *names)
        ended = {} if a.discard_present else backups.ended_tokens(work.database)
        kept = None if a.discard_present else work.dump()
        work.replace(path, host.apply_pending, ended, kept)
    finally:
        if not work.half.exists():
            host.run("systemctl", "start", *names)
    print(f"restored {path.name}; "
          + (f"the state before is in {kept.name}\nComputers stopped since then stay stopped." if kept else
             "the state before was not kept.\nCOMPUTERS STOPPED SINCE THEN WORK AGAIN: look at `member list` and stop them "
             "with `member revoke ID DEVICE`.")
          + " Everyone signs in to the web page again. Knowledge, messages and shares are as they were then: a share "
            "taken back later is live again until its owner takes it back.")
    return 0 if all(host.answers(config).values()) else 1


def cmd_upgrade(a: argparse.Namespace) -> int:
    return host.upgrade(a.version, a.source, lambda: _backups(settings.load()).run())


def cmd_watch(a: argparse.Namespace) -> int:
    config, problem = settings.load_or_last_good()
    found: list[host.Finding] = []
    if problem:
        found.append(host.settings_not_read(problem))
    else:
        host.attempt(found, "settings copy", settings.keep_good)
        host.attempt(found, "settings", lambda: host.settings_unreadable(settings.config_path()))
    host.use_env()
    bad = host.watch(config, lambda to, subject, body: mail.send(config, to, subject, body), also=found)
    for f in bad:
        print(f"{f.label}: {f.text}")
    return 1 if bad else 0


def cmd_reindex(a: argparse.Namespace) -> int:
    config = settings.load()
    by_words = config.embedding_model == knowledge.KEYWORDS
    host.use_env()
    problem = None if by_words else host.model_problem(config)
    if problem:
        raise ConfigError(f"nothing was changed, because search by meaning would not work. {problem}")
    host.install(config)  # the services search with the new setting; by words until the rows have their vectors
    settings.keep_good()
    from agentloom_runtime.db import connect

    conn = connect()
    try:
        n = knowledge.reindex(conn, config.embedding_model)
    except Exception as exc:  # noqa: BLE001 - the provider's own errors: a wrong key, no credit, no network
        raise ConfigError(f"nothing was indexed, and search goes on by words. {type(exc).__name__}: {str(exc)[:300]}") from None
    finally:
        conn.close()
    print(f"{n} item(s) indexed for search by " + ("words" if by_words else "meaning"))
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
    what.add_parser("invite", help="print what a member needs to begin, once more").add_argument("id")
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

"""The settings file of a team server, ``/etc/agentloom-team/team.toml``. It holds no secret.

Secrets (the mail password, an embedding key, the database password) are in ``server.env`` beside it,
readable by root only. An unknown key is an error: a misspelt setting must not be ignored quietly.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

from agentloom_runtime.kg.team import KEYWORDS

DEFAULT_PATH = Path("/etc/agentloom-team/team.toml")
PATH_ENV = "AGENTLOOM_TEAM_CONFIG"

_ID = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
_MEMBER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_EMAIL = re.compile(r"^[^@\s,;<>\"']+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")
LOOPBACK = ("localhost", "127.0.0.1", "::1")


class ConfigError(ValueError):
    """The settings file cannot be used; the message says what to change."""


@dataclass(frozen=True)
class Member:
    id: str
    name: str
    email: str


@dataclass(frozen=True)
class Mail:
    account: str = ""
    server: str = "smtp.gmail.com"
    port: int = 587
    security: str = "starttls"  # starttls | tls | none (none: a relay on this machine only)
    sender: str = ""            # the From address, when it differs from the account


@dataclass(frozen=True)
class Backup:
    keep_daily: int = 14
    keep_weekly: int = 8
    keep_monthly: int = 12
    copy_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class TeamConfig:
    id: str
    name: str
    domain: str
    contact: str
    members: tuple[Member, ...]
    timezone: str = "America/New_York"
    tls: str = "auto"  # auto (a public certificate) | internal (a private network)
    web: bool = True
    device_days: int = 180
    embedding_model: str = KEYWORDS
    port_base: int = 8840
    mail: Mail = field(default_factory=Mail)
    backup: Backup = field(default_factory=Backup)

    def member(self, member_id: Optional[str]) -> Optional[Member]:
        return next((m for m in self.members if m.id == member_id), None)

    def member_by_email(self, email: str) -> Optional[Member]:
        wanted = (email or "").strip().lower()
        return next((m for m in self.members if m.email.lower() == wanted), None) if wanted else None

    @property
    def contact_member(self) -> Member:
        found = self.member(self.contact)
        assert found is not None  # checked by parse()
        return found

    @property
    def url(self) -> str:
        return f"https://{self.domain}"

    @property
    def ports(self) -> dict[str, int]:
        return {"mcp": self.port_base, "session": self.port_base + 1, "web": self.port_base + 2}


_SECTIONS: Mapping[str, Mapping[str, type]] = {
    "team": {"id": str, "name": str, "contact": str, "timezone": str},
    "server": {"domain": str, "tls": str, "web": bool, "device_days": int, "port_base": int},
    "search": {"embedding_model": str},
    "mail": {"account": str, "server": str, "port": int, "security": str, "sender": str},
    "backup": {"keep_daily": int, "keep_weekly": int, "keep_monthly": int, "copy_command": list},
}
_MEMBER = {"id": str, "name": str, "email": str}


def _typed(where: str, given: Any, allowed: Mapping[str, type]) -> dict[str, Any]:
    if not isinstance(given, dict):
        raise ConfigError(f"[{where}] must be a table")
    for key, value in given.items():
        if key not in allowed:
            raise ConfigError(f"[{where}] has no setting {key!r}; it has: {', '.join(allowed)}")
        if not isinstance(value, allowed[key]) or (allowed[key] is int and isinstance(value, bool)):
            raise ConfigError(f"[{where}] {key} must be {allowed[key].__name__}, not {value!r}")
    return dict(given)


def parse(text: str) -> TeamConfig:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"not valid TOML: {exc}") from None
    unknown = set(raw) - set(_SECTIONS) - {"member"}
    if unknown:
        raise ConfigError(f"unknown section(s): {', '.join(sorted(unknown))}")
    part = {name: _typed(name, raw.get(name, {}), allowed) for name, allowed in _SECTIONS.items()}
    team, server = part["team"], part["server"]
    for name, section, keys in (("team", team, ("id", "name", "contact")), ("server", server, ("domain",))):
        for key in keys:
            if not str(section.get(key, "")).strip():
                raise ConfigError(f"[{name}] {key} is required")

    if not _ID.match(team["id"]):
        raise ConfigError(f"[team] id {team['id']!r}: 2-40 lower-case letters, digits and '-', starting with a letter")
    if not _DOMAIN.match(server["domain"]):
        raise ConfigError(f"[server] domain {server['domain']!r} is not a host name such as team.example.com")
    members = []
    if not isinstance(raw.get("member", []), list):
        raise ConfigError("members are written as [[member]], with two brackets")
    for given in raw.get("member", []):
        one = _typed("[member]", given, _MEMBER)
        for key in _MEMBER:
            if not str(one.get(key, "")).strip():
                raise ConfigError(f"a [[member]] has no {key}")
        if not _MEMBER_ID.match(one["id"]):  # any id an instance can have: the two must be the same
            raise ConfigError(f"member id {one['id']!r}: at most 64 letters, digits, '.', '_' and '-', starting with a letter or digit")
        if not _EMAIL.match(one["email"]):
            raise ConfigError(f"member {one['id']}: {one['email']!r} is not an email address")
        members.append(Member(one["id"], one["name"].strip(), one["email"].strip()))
    if not members:
        raise ConfigError("add at least one [[member]] with id, name and email")
    # the database does not tell "Ana" from "ana"
    for what, values in (("id", [m.id.lower() for m in members]), ("email", [m.email.lower() for m in members])):
        twice = sorted({v for v in values if values.count(v) > 1})
        if twice:
            raise ConfigError(f"two members have the same {what}: {', '.join(twice)}")
    if team["id"] in {m.id.lower() for m in members}:
        raise ConfigError(f"[team] id {team['id']!r} is also a member's id; the team needs one of its own")
    if team["contact"] not in {m.id for m in members}:
        raise ConfigError(f"[team] contact {team['contact']!r} must be the id of a member")
    zone = team.get("timezone", "America/New_York")
    try:
        ZoneInfo(zone)
    except Exception:  # noqa: BLE001 - several error types, one meaning
        raise ConfigError(f"[team] timezone {zone!r} is not a zone name such as America/New_York, or this machine has no "
                          "time zones (the package tzdata)") from None
    if server.get("tls", "auto") not in ("auto", "internal"):
        raise ConfigError("[server] tls must be \"auto\" or \"internal\"")
    if not 1 <= server.get("device_days", 180) <= 730:
        raise ConfigError("[server] device_days must be 1 to 730")
    if not 1024 <= server.get("port_base", 8840) <= 65000:
        raise ConfigError("[server] port_base must be 1024 to 65000")
    mail = Mail(**part["mail"])
    if mail.security not in ("starttls", "tls", "none"):
        raise ConfigError("[mail] security must be \"starttls\", \"tls\" or \"none\"")
    if mail.security == "none" and mail.server not in LOOPBACK:
        raise ConfigError("[mail] security \"none\" is only for a relay on this machine; use \"starttls\" or \"tls\"")
    backup = dict(part["backup"])
    command = backup.pop("copy_command", [])
    if not all(isinstance(x, str) and x for x in command) or (command and not any("{file}" in x for x in command)):
        raise ConfigError("[backup] copy_command is a list of words, one of them with {file}")
    if any(v < 1 for v in backup.values()):
        raise ConfigError("[backup] keep_* must be at least 1")
    model = part["search"].get("embedding_model", KEYWORDS).strip() or KEYWORDS
    return TeamConfig(
        id=team["id"], name=team["name"].strip(), domain=server["domain"], contact=team["contact"],
        members=tuple(members), timezone=team.get("timezone", "America/New_York"), tls=server.get("tls", "auto"),
        web=server.get("web", True), device_days=server.get("device_days", 180), embedding_model=model,
        port_base=server.get("port_base", 8840), mail=mail, backup=Backup(copy_command=tuple(command), **backup))


def config_path(explicit: Optional[os.PathLike | str] = None) -> Path:
    return Path(explicit or os.environ.get(PATH_ENV) or DEFAULT_PATH)


def load(path: Optional[os.PathLike | str] = None) -> TeamConfig:
    where = config_path(path)
    try:
        return parse(where.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{where} does not exist; make one with: agentloom-team-server init") from None
    except UnicodeDecodeError:
        raise ConfigError(f"{where} is not saved as UTF-8") from None
    except ConfigError as exc:
        raise ConfigError(f"{where}: {exc}") from None


def last_good(path: Optional[os.PathLike | str] = None) -> Path:
    where = config_path(path)
    return where.parent / "last-good" / where.name


def load_or_last_good(path: Optional[os.PathLike | str] = None) -> tuple[TeamConfig, Optional[Exception]]:
    """For root's own jobs: the settings or, while they cannot be read, the last ones that could, and what is wrong.

    A slip of the pen must not stop the backups. The services do not start from this copy: it can be older than
    what they last had, and may still name somebody who was taken out since.
    """
    try:
        return load(path), None
    except (OSError, ConfigError) as exc:
        try:
            return load(last_good(path)), exc
        except (OSError, ConfigError):
            raise exc from None


def good_file(path: Optional[os.PathLike | str] = None) -> Path:
    """The settings file or, while it cannot be read, its last good copy."""
    try:
        load(path)
    except (OSError, ConfigError):
        return last_good(path)
    return config_path(path)


def keep_good(path: Optional[os.PathLike | str] = None) -> None:
    """Keep a copy of settings that can be read, for root only. Root's commands do this, by hand and by timer."""
    where, copy = config_path(path), last_good(path)
    text = where.read_text(encoding="utf-8")
    parse(text)
    copy.parent.mkdir(mode=0o700, exist_ok=True)
    if not copy.is_file() or copy.read_text(encoding="utf-8") != text:
        fd, new = tempfile.mkstemp(dir=copy.parent)  # a name of its own (the timer may do the same just now), mode 600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(new, copy)
        except BaseException:
            os.unlink(new)
            raise


class Live:
    """The settings as they are now: read again when the file changes, so a new member needs no restart.

    A file that has become invalid keeps the settings a service has; the hourly check tells the contact.
    """

    def __init__(self, path: Optional[os.PathLike | str] = None):
        self.path = config_path(path)
        self._lock = threading.Lock()
        self._stamp: Any = None
        self._said = ""
        self._config = load(self.path)

    def __call__(self) -> TeamConfig:
        with self._lock:
            problem = ""
            try:
                st = self.path.stat()
                stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
                if stamp != self._stamp:
                    text = self.path.read_text(encoding="utf-8")  # if this fails (a mode, a passing error), the next request
                    self._stamp = stamp                           # tries again; what was read is not parsed twice
                    self._config = parse(text)
            except (OSError, UnicodeDecodeError, ConfigError) as exc:
                problem = f"{self.path}: {exc}"
            if problem and problem != self._said:
                print(f"[team-server] keeping the earlier settings: {problem}", flush=True)
            self._said = problem
            return self._config


# --- changing the members ------------------------------------------------------------------------------

def _quote(text: str) -> str:
    if any(ord(c) < 32 for c in text):
        raise ConfigError("control characters are not allowed")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def member_block(member: Member) -> str:
    return (f"\n[[member]]\nid = {_quote(member.id)}\nname = {_quote(member.name)}\n"
            f"email = {_quote(member.email)}\n")


def with_member(text: str, member: Member) -> str:
    """The file's text with one more member; comments and order stay as they were."""
    changed = text.rstrip("\n") + "\n" + member_block(member)
    parse(changed)
    return changed


def without_member(text: str, member_id: str) -> str:
    """The file's text without one ``[[member]]`` block."""
    lines = text.splitlines(keepends=True)
    heads = [i for i, line in enumerate(lines) if re.match(r"\s*\[", line)]
    for n, start in enumerate(heads):
        if not re.match(r"\s*\[\[\s*member\s*\]\]", lines[start]):
            continue
        end = heads[n + 1] if n + 1 < len(heads) else len(lines)
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1  # blank lines and comments before the next section belong to it
        block = tomllib.loads("".join(lines[start:end]))["member"][0]
        if block.get("id") == member_id:
            changed = "".join(lines[:start] + lines[end:])
            parse(changed)
            return changed
    raise ConfigError(f"no member {member_id!r}")


SAMPLE = """\
# The settings of your AgentLoom team server. No passwords here: those are set with
#   agentloom-team-server set-secret EMAIL_APP_PASSWORD
# After a change: agentloom-team-server install   (adding a member needs no install)

[team]
id = "acme"                       # short name, lower case; not a person's id
name = "Acme Services"
contact = "ana"                   # the member who hears about new computers and failed backups
timezone = "America/New_York"

[server]
domain = "team.example.com"       # its DNS A record must point at this machine
# tls = "internal"                # only for a private network without public DNS
# device_days = 180               # a computer's access ends after this many days; registering again renews it

[mail]                            # sends sign-in codes and warnings
account = "robot@example.com"
server = "smtp.gmail.com"
port = 587

[search]
# Without this line search matches words, and no text leaves the server.
# embedding_model = "text-embedding-3-small"   # by meaning; needs OPENAI_API_KEY and sends text to OpenAI

[backup]
# Each night's file stays on this machine unless you copy it elsewhere. It holds everyone's knowledge and
# messages, so the other place must be private. This file is copied with it. For example:
# copy_command = ["rclone", "copy", "{file}", "remote:acme-backups"]

[[member]]
id = "ana"
name = "Ana Example"
email = "ana@example.com"

[[member]]
id = "ben"
name = "Ben Example"
email = "ben@example.com"
"""

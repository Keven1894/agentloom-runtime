"""The machine: which files and services a team server consists of, and how they are put in place.

Ubuntu 24.04 or later. ``install`` can be run again at any time: it writes only what differs, keeps
existing passwords, and restarts only what changed. It never installs an older version over a newer one, and
it touches no file it does not own, except one ``import`` line in the Caddyfile. Each version has its own
folder under ``/opt/agentloom-team/versions`` and ``current`` points at one of them; when a new version does
not answer, ``current`` goes back to the one before.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from agentloom_runtime import __version__ as VERSION
from agentloom_runtime.kg.team import KEYWORDS, TEAM_TABLE
from agentloom_runtime.teamserver import mail
from agentloom_runtime.teamserver.app import STATE_DIR, read_json
from agentloom_runtime.teamserver.backup import DATABASE, DIRECTORY, HALF, files, mysql
from agentloom_runtime.teamserver.config import DEFAULT_PATH, TeamConfig

USER = "agentloom-team"
ETC = DEFAULT_PATH.parent
ENV_FILE = ETC / "server.env"
OPT = Path("/opt/agentloom-team")
CURRENT = OPT / "current"
COMMAND = Path("/usr/local/bin/agentloom-team-server")
CADDYFILE = Path("/etc/caddy/Caddyfile")
CADDY_SITE = Path("/etc/caddy/agentloom-team.caddy")
UNITS = Path("/etc/systemd/system")
SERVICES = ("agentloom-team-mcp", "agentloom-team-session", "agentloom-team-web")
TIMERS = ("agentloom-team-backup.timer", "agentloom-team-watch.timer")
LONGEST_LOOK = 60  # seconds, for each part of the hourly check
NO_CERTIFICATE = "ALERT_INTERNAL_ERROR"  # how Caddy refuses a name while it has no certificate for it
MODEL_KEY = "OPENAI_API_KEY"
SECRETS = (mail.PASSWORD_ENV, MODEL_KEY)
APPLIED = STATE_DIR / "applied.json"  # what each service was last started with, and answered
PACKAGES = ("mysql-server", "caddy")
SOURCE = "https://github.com/Keven1894/agentloom-runtime/archive/refs/tags/v{version}.tar.gz"
STALE_HOURS = 36


class HostError(RuntimeError):
    """The machine is not as expected; the message says what to do."""


def version_key(version: str) -> tuple[int, ...]:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", version or "")
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def run(*command: str, check: bool = True, **kw: Any) -> subprocess.CompletedProcess:
    done = subprocess.run(command, capture_output=True, text=True, **kw)
    if check and done.returncode != 0:
        raise HostError(f"{' '.join(command[:4])} failed: {(done.stderr or done.stdout).strip()[-500:]}")
    return done


def _apt(*words: str, say: Callable[[str], None], longest: float = 1200) -> None:
    """``apt-get``. A new machine installs updates of its own in its first minutes, and only one can at a time."""
    env, deadline, told = {**os.environ, "DEBIAN_FRONTEND": "noninteractive", "LC_ALL": "C.UTF-8"}, time.time() + longest, False
    while True:
        try:
            run("apt-get", *words, env=env)
            return
        except HostError as exc:
            if "Could not get lock" not in str(exc) or time.time() >= deadline:
                raise
        if not told:
            say("  this machine is installing updates of its own; waiting until it is done ...")
            told = True
        time.sleep(5)


# --- secrets ------------------------------------------------------------------------------------------------------

def read_env(path: Optional[Path] = None) -> dict[str, str]:
    path, out = path or ENV_FILE, {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                out[key.strip()] = value.strip()
    return out


def write_env(values: Mapping[str, str], path: Optional[Path] = None) -> None:
    path = path or ENV_FILE
    for key, value in values.items():
        if any(c in value for c in "\n\r\"'\\ \t") or not value.isascii():
            raise HostError(f"{key} has a space, a quote, a backslash, a line break or a letter that is not plain ASCII; "
                            "a key or an app password has none")
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_suffix(".new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        fh.write("# Secrets of the team server; readable by root only. Set with: agentloom-team-server set-secret NAME\n")
        fh.writelines(f"{k}={v}\n" for k, v in sorted(values.items()))
    new.replace(path)


def database_env(password: str) -> dict[str, str]:
    return {"AGENTLOOM_DB_DRIVER": "mysql", "AGENTLOOM_DB_HOST": "127.0.0.1", "AGENTLOOM_DB_PORT": "3306",
            "AGENTLOOM_DB_NAME": DATABASE, "AGENTLOOM_DB_USER": "agentloom_team", "AGENTLOOM_DB_PASSWORD": password,
            "AGENTLOOM_ENV_FILE": "/dev/null"}


def services_env(config: TeamConfig, values: Mapping[str, str], password: str) -> dict[str, str]:
    """What ``server.env`` holds for these settings: the secrets that were set, the database, the search model."""
    model = {"EMBEDDING_MODEL": config.embedding_model} if config.embedding_model != KEYWORDS else {}
    return {k: v for k, v in values.items() if k in SECRETS} | database_env(password) | model


def use_env() -> None:
    """Give this process what the services get, for commands that read the database, send mail or try a key.

    Exactly that: a key in the administrator's own shell is not one the services have.
    """
    for key in SECRETS:
        os.environ.pop(key, None)
    if ENV_FILE.is_file():
        os.environ.update(read_env())


# --- the files ------------------------------------------------------------------------------------------------------------

_HARDENED = """NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
CapabilityBoundingSet=
UMask=0077"""


def _service(what: str, command: str, by_words: bool) -> str:
    # Wants, not Requires: with Requires, an unattended MySQL upgrade stops the service and leaves it stopped.
    # Searching by words means that no text leaves the server: the services do not even get the key.
    without = f"UnsetEnvironment={MODEL_KEY}\n" if by_words else ""
    return f"""[Unit]
Description=AgentLoom team server: {what}
After=network.target mysql.service
Wants=mysql.service
ConditionPathExists=!{STATE_DIR / HALF}

[Service]
User={USER}
Group={USER}
EnvironmentFile={ENV_FILE}
Environment=PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
{without}WorkingDirectory=/
ExecStart={CURRENT}/bin/{command}
Restart=always
RestartSec=3
{_HARDENED}

[Install]
WantedBy=multi-user.target
"""


def _job(what: str, command: str, longest: str) -> str:
    # Without a limit a job that hangs is never over, and its timer never starts another.
    return f"""[Unit]
Description=AgentLoom team server: {what}
After=network-online.target mysql.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart={COMMAND} {command}
TimeoutStartSec={longest}
Nice=10
"""


def _timer(what: str, schedule: str) -> str:
    return f"""[Unit]
Description=AgentLoom team server: {what}

[Timer]
{schedule}
Persistent=true

[Install]
WantedBy=timers.target
"""


def caddy_site(config: TeamConfig) -> str:
    ports = config.ports
    tls = "    tls internal\n" if config.tls == "internal" else ""
    web = (f"    handle {{\n        reverse_proxy 127.0.0.1:{ports['web']}\n    }}\n" if config.web else
           "    handle {\n        respond \"No page here.\" 404\n    }\n")
    return f"""# Written by agentloom-team-server install; change team.toml instead.
{config.domain} {{
{tls}    encode gzip
    handle /mcp {{
        reverse_proxy 127.0.0.1:{ports['mcp']}
    }}
    handle /health {{
        reverse_proxy 127.0.0.1:{ports['mcp']}
    }}
    handle_path /session/* {{
        reverse_proxy 127.0.0.1:{ports['session']}
    }}
{web}}}
"""


def rendered(config: TeamConfig) -> dict[Path, str]:
    """Every file ``install`` owns, apart from the secrets."""
    zone, by_words = config.timezone, config.embedding_model == KEYWORDS
    out = {
        UNITS / "agentloom-team-mcp.service": _service(
            "knowledge, sharing, messages", "python -m agentloom_runtime.teamserver.app", by_words),
        UNITS / "agentloom-team-session.service": _service(
            "work sessions", f"agentloom-session-service --host 127.0.0.1 --port {config.ports['session']} "
                             "--private-sessions --guarded-agent * --device-lane-agent *", by_words),
        UNITS / "agentloom-team-web.service": _service(
            "web page", "python -m agentloom_runtime.teamserver.web", by_words),
        UNITS / "agentloom-team-backup.service": _job("nightly backup", "backup", "6h"),
        UNITS / "agentloom-team-backup.timer": _timer(
            "nightly backup", f"OnCalendar=*-*-* 03:15:00 {zone}\nRandomizedDelaySec=10m"),
        UNITS / "agentloom-team-watch.service": _job("hourly check", "watch", "15min"),
        UNITS / "agentloom-team-watch.timer": _timer("hourly check", "OnCalendar=hourly\nRandomizedDelaySec=5m"),
        CADDY_SITE: caddy_site(config),
    }
    if not config.web:
        out.pop(UNITS / "agentloom-team-web.service")
    return out


def services(config: TeamConfig) -> tuple[str, ...]:
    return SERVICES if config.web else SERVICES[:2]


def write_if_changed(path: Path, text: str, mode: int = 0o644) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(path.name + ".new")
    new.write_text(text, encoding="utf-8")
    new.chmod(mode)
    new.replace(path)
    return True


# --- installing ---------------------------------------------------------------------------------------------------------------

def installed_version() -> Optional[str]:
    """The version ``current`` points at, or None on a new machine."""
    python = CURRENT / "bin" / "python"
    if not python.exists():
        return None
    done = run(str(python), "-c", "import agentloom_runtime as a; print(a.__version__)", check=False, cwd="/")
    return done.stdout.strip() or None


def preflight(config: TeamConfig) -> None:
    if os.geteuid() != 0:
        raise HostError("run this as root (sudo)")
    system = Path("/etc/os-release").read_text(encoding="utf-8") if Path("/etc/os-release").is_file() else ""
    release = re.search(r'^VERSION_ID="?(\d+)\.', system, re.M)
    if not re.search(r"^ID=ubuntu$", system, re.M) or not release or int(release.group(1)) < 24 or not shutil.which("systemctl"):
        raise HostError("this needs Ubuntu 24.04 or later, with systemd")
    here = Path(sys.prefix)
    if OPT / "versions" not in here.parents:
        raise HostError(f"install the package into {OPT}/versions/<version> first (see the manual); it is running from {here}")
    if (STATE_DIR / HALF).exists():
        raise HostError("a restore broke off and the database is incomplete; first run: "
                        "agentloom-team-server restore FILE --yes --discard-present")
    now = installed_version()
    if now and version_key(now) > version_key(VERSION):
        raise HostError(f"version {now} is installed; this is {VERSION}. An older version is never put over a newer one")
    ours = {s for s in SERVICES if (UNITS / f"{s}.service").is_file()}
    for name, port in config.ports.items():
        if f"agentloom-team-{name}" not in ours:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    raise HostError(f"port {port} is already used by another program; set [server] port_base in team.toml")


def _database(password: str) -> None:
    write_if_changed(Path("/etc/mysql/mysql.conf.d/90-agentloom-team.cnf"),
                     "[mysqld]\nbind-address = 127.0.0.1\nmysqlx-bind-address = 127.0.0.1\nmax_allowed_packet = 64M\n") and (
        run("systemctl", "restart", "mysql"))
    for _ in range(30):
        if run("mysqladmin", "-u", "root", "ping", check=False).returncode == 0:
            break
        time.sleep(1)
    assert re.fullmatch(r"[0-9a-f]{40,}", password)  # made here, so it needs no quoting
    mysql(f"CREATE DATABASE IF NOT EXISTS {DATABASE} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;"
          f"CREATE USER IF NOT EXISTS 'agentloom_team'@'127.0.0.1' IDENTIFIED BY '{password}';"
          f"ALTER USER 'agentloom_team'@'127.0.0.1' IDENTIFIED BY '{password}';"
          f"GRANT ALL PRIVILEGES ON {DATABASE}.* TO 'agentloom_team'@'127.0.0.1';")


def _swap(say: Callable[[str], None]) -> None:
    """A small machine without swap can lose MySQL to a single large request."""
    info = Path("/proc/meminfo").read_text()
    total, swap = (int(re.search(rf"^{k}:\s+(\d+)", info, re.M).group(1)) for k in ("MemTotal", "SwapTotal"))
    if total >= 4 * 1024 * 1024 or swap or Path("/swapfile").exists():
        return
    for command in (("fallocate", "-l", "2G", "/swapfile"), ("chmod", "600", "/swapfile"), ("mkswap", "/swapfile"),
                    ("swapon", "/swapfile")):
        if run(*command, check=False).returncode != 0:
            Path("/swapfile").unlink(missing_ok=True)
            say("  no swap could be added; watch the memory on a machine this small")
            return
    with Path("/etc/fstab").open("a") as fh:
        fh.write("/swapfile none swap sw 0 0\n")


def apply_pending() -> list[str]:
    from agentloom_runtime.db import connect
    from agentloom_runtime.db.migrate import apply_migrations, pending

    conn = connect()
    try:
        names = [m.filename for m in pending(conn=conn)]
        if names:
            apply_migrations(conn=conn)
        return names
    finally:
        conn.close()


def answers(config: TeamConfig, seconds: float = 40) -> dict[str, bool]:
    """Whether each service answers on this machine, waiting for a start to finish."""
    urls = {"agentloom-team-mcp": f"http://127.0.0.1:{config.ports['mcp']}/health",
            "agentloom-team-session": f"http://127.0.0.1:{config.ports['session']}/v1/health",
            "agentloom-team-web": f"http://127.0.0.1:{config.ports['web']}/healthz"}
    out, deadline = {name: False for name in services(config)}, time.time() + seconds
    while True:
        for name, good in out.items():
            if not good:
                try:
                    with urllib.request.urlopen(urls[name], timeout=3) as reply:
                        out[name] = reply.status == 200
                except OSError:
                    pass
        if all(out.values()) or time.time() >= deadline:
            return out
        time.sleep(1)


def _point(target: Path) -> None:
    link = CURRENT.with_name("current.new")
    link.unlink(missing_ok=True)
    link.symlink_to(target)
    link.replace(CURRENT)


def _wanted(config: TeamConfig, version: Path, env: Mapping[str, str]) -> dict[str, str]:
    """A digest per service of what it should be running with, and one for the web server. No secret can be
    read back from it."""
    files = rendered(config)

    def digest(*parts: str) -> str:
        return hashlib.sha256("\0".join(parts).encode()).hexdigest()

    secrets_ = json.dumps(dict(env), sort_keys=True)
    return {name: digest(str(version), files[UNITS / f"{name}.service"], secrets_) for name in services(config)} | {
        "caddy": digest(files[CADDY_SITE])}


def _put_back(before: Mapping[Path, Optional[str]]) -> None:
    for path, text in before.items():
        if text is None:
            path.unlink(missing_ok=True)
        elif not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")  # in place: the Caddyfile keeps its owner and mode


def install(config: TeamConfig, say: Callable[[str], None] = print) -> None:
    """Put this version and these settings in place.

    What a service was last started with is noted only when everything answered. So after an attempt that
    broke off half-way the next one restarts what it has to, whatever is already on disk.
    """
    preflight(config)
    first = installed_version() is None
    missing = [p for p in PACKAGES if run("dpkg-query", "-W", "-f=${Status}", p, check=False).stdout != "install ok installed"]
    if missing:
        say(f"installing {', '.join(missing)} ...")
        _apt("update", "-qq", say=say)
        _apt("install", "-y", "-qq", "--no-install-recommends", *missing, say=say)
    _swap(say)

    if run("id", "-u", USER, check=False).returncode != 0:
        run("useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", USER)
    group = pwd.getpwnam(USER).pw_gid
    ETC.chmod(0o755)
    os.chown(DEFAULT_PATH, 0, group)
    DEFAULT_PATH.chmod(0o640)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.chmod(0o755)

    values = read_env()
    password = values.get("AGENTLOOM_DB_PASSWORD") or secrets.token_hex(24)
    env = services_env(config, values, password)
    if env != values:
        write_env(env)
    os.environ.update(env)
    _database(password)
    applied = apply_pending()
    say(f"database ready{f', {len(applied)} schema steps applied' if applied else ''}")

    here, before = Path(sys.prefix).resolve(), CURRENT.resolve() if CURRENT.exists() else None
    switched, web_unit = before != here, UNITS / "agentloom-team-web.service"
    texts = rendered(config)
    old = {path: path.read_text(encoding="utf-8") if path.is_file() else None
           for path in {*texts, web_unit, CADDYFILE}}
    done, wanted = read_json(APPLIED) or {}, _wanted(config, here, env)
    changed = [path for path, text in texts.items() if write_if_changed(path, text)]
    changed += _site(old)
    if switched:
        _point(here)
    if not COMMAND.is_symlink() or os.readlink(COMMAND) != str(CURRENT / "bin/agentloom-team-server"):
        COMMAND.unlink(missing_ok=True)
        COMMAND.symlink_to(CURRENT / "bin/agentloom-team-server")
    if not config.web and web_unit.is_file():
        run("systemctl", "disable", "--now", "agentloom-team-web")
        web_unit.unlink()
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "-q", *services(config), *TIMERS)
    run("systemctl", "start", *TIMERS)
    restarted = [name for name in services(config) if done.get(name) != wanted[name] or UNITS / f"{name}.service" in changed]
    APPLIED.unlink(missing_ok=True)  # from here until everything answers, nothing is certain
    for name in services(config):
        run("systemctl", "restart" if name in restarted else "start", name)

    good = answers(config)
    if not all(good.values()):
        bad = ", ".join(n for n, ok in good.items() if not ok)
        if before is not None and switched:
            for name in SERVICES:  # one that this version was the first to have must not go on running
                if old.get(UNITS / f"{name}.service") is None and name in services(config):
                    run("systemctl", "disable", "--now", name, check=False)
            _put_back(old)
            if values and values != env:
                write_env(values)
            _point(before)
            run("systemctl", "daemon-reload")
            names = [n for n in SERVICES if old.get(UNITS / f"{n}.service") is not None]
            run("systemctl", "enable", "-q", *names, check=False)
            run("systemctl", "restart", *names, check=False)
            write_if_changed(APPLIED, json.dumps(done, indent=1) + "\n", 0o600)
            raise HostError(f"{bad} did not answer with {VERSION}; the server is back on the version before, with its "
                            f"settings. See: journalctl -u {bad.split(',')[0]} -n 50")
        raise HostError(f"{bad} did not answer. See: journalctl -u {bad.split(',')[0]} -n 50")
    fresh = done.get("caddy") != wanted["caddy"] or bool({CADDY_SITE, CADDYFILE} & set(changed))
    if fresh:
        run("systemctl", "enable", "-q", "caddy")
        run("systemctl", "reload-or-restart", "caddy")
    write_if_changed(APPLIED, json.dumps(wanted, indent=1) + "\n", 0o600)
    what = "installed" if first else "switched to" if switched else "up to date:"
    notes = [f"{len(changed)} file(s) written"] if changed else []
    if restarted and not switched:
        notes.append(f"{len(restarted)} service(s) restarted")
    say(f"{what} version {VERSION}" + (f", {', '.join(notes)}" if notes else "" if switched else ", nothing had changed"))
    await_certificate(config, fresh, say)


def await_certificate(config: TeamConfig, fresh: bool, say: Callable[[str], None] = print, seconds: float = 90) -> None:
    """The web server asks for the public certificate when it first sees the domain, and it takes a moment to come.

    After a request that failed Caddy waits longer and longer before the next one. So unless it has only now read
    the settings (``fresh``) it is started anew and asks at once: the ports may have been opened since.
    """
    def missing() -> bool:
        try:
            certificate_days(config.domain)
        except OSError as exc:
            return NO_CERTIFICATE in str(exc)  # otherwise there is no name or nobody answers, and waiting is of no use
        return False

    if config.tls == "internal" or not missing():
        return
    say(f"waiting for the certificate of {config.domain} ...")
    if not fresh:
        run("systemctl", "restart", "caddy")
    deadline = time.time() + seconds
    while missing() and time.time() < deadline:
        time.sleep(2)


def _site(old: Mapping[Path, Optional[str]]) -> list[Path]:
    """Name our site in the Caddyfile and have Caddy read it all before anything is started or switched."""
    line, text = f"import {CADDY_SITE}", old[CADDYFILE] or ""
    added = line not in text.splitlines()
    if added:
        CADDYFILE.with_name("Caddyfile.before-agentloom-team").write_text(text, encoding="utf-8")
        CADDYFILE.write_text(text.rstrip("\n") + f"\n\n{line}\n", encoding="utf-8")
    try:
        run("caddy", "validate", "--config", str(CADDYFILE), "--adapter", "caddyfile")
    except HostError as exc:
        _put_back(old)
        raise HostError(f"the web server does not accept the settings, so the services were left as they were. {exc}") from None
    return [CADDYFILE] if added else []


# --- upgrading --------------------------------------------------------------------------------------------------------------------

def upgrade(version: str, source: Optional[str], backup: Callable[[], Any], say: Callable[[str], None] = print) -> int:
    """Put another version beside the current one, back up, and let the new version install itself.

    Returns 0, or 1 when the version is in place and its check found a problem.
    """
    if os.geteuid() != 0:
        raise HostError("run this as root (sudo)")
    now = installed_version()
    if now is None:
        raise HostError("nothing is installed yet; run: agentloom-team-server install")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise HostError("name a version such as 0.14.0")
    if version_key(version) <= version_key(now):
        raise HostError(f"version {now} is installed; {version} is not newer")
    folder = OPT / "versions" / version
    if folder.exists():
        shutil.rmtree(folder)  # left by an attempt that did not finish: it is newer than what runs
    if source and Path(source).is_file():
        source = Path(source).resolve().as_uri()  # pip takes an address here, not a path
    say(f"fetching {version} ...")
    run(sys.executable, "-m", "venv", str(folder))
    try:
        run(str(folder / "bin/pip"), "install", "-q", "--disable-pip-version-check",
            f"agentloom-runtime[server] @ {source or SOURCE.format(version=version)}")
        got = run(str(folder / "bin/python"), "-c", "import agentloom_runtime as a; print(a.__version__)", cwd="/").stdout.strip()
        if got != version:
            raise HostError(f"the package is version {got}, not {version}")
    except HostError:
        shutil.rmtree(folder)
        raise
    say("backing up first ...")
    backup()
    done, running = subprocess.run([str(folder / "bin/agentloom-team-server"), "install"]), installed_version()
    if running != version:
        raise HostError(f"version {version} was not put in place; {running} is running")
    if done.returncode != 0:
        say(f"version {version} is in place. What the check found is above.")
    return int(done.returncode != 0)


# --- checking ------------------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Finding:
    state: str  # ok | warn | FAIL
    label: str
    text: str


def within(seconds: float, look: Callable[[], Any]) -> Any:
    """``look()``, or TimeoutError. A look that hangs ends with the program: its thread is a daemon."""
    done: list[tuple[Any, Optional[BaseException]]] = []

    def go() -> None:
        try:
            done.append((look(), None))
        except BaseException as exc:  # noqa: BLE001 - raised again below
            done.append((None, exc))

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    thread.join(seconds)
    if not done:
        raise TimeoutError(f"no answer within {seconds:.0f} seconds")
    found, error = done[0]
    if error:
        raise error
    return found


def attempt(out: list[Finding], label: str, look: Callable[[], Finding | list[Finding] | None],
            seconds: Optional[float] = None) -> None:
    """Add what one look finds; a look that breaks or hangs is a finding too, and must not hide the others."""
    try:
        found = within(seconds, look) if seconds else look()
    except Exception as exc:  # noqa: BLE001
        found = Finding("FAIL", label, f"{type(exc).__name__}: {str(exc)[:200]}")
    out += found if isinstance(found, list) else [found] if found else []


def _half_restored() -> Optional[Finding]:
    return Finding("FAIL", "database", "a restore broke off, so it is incomplete and the services do not start; run: "
                   "agentloom-team-server restore FILE --yes --discard-present") if (STATE_DIR / HALF).exists() else None


def schema_finding() -> Finding:
    """With the services' own account and address, as they reach it. It only reads: an empty database into which a look
    put a table would pass for something worth a backup."""
    from agentloom_runtime.db import connect
    from agentloom_runtime.db.migrate import inspect_migrations

    try:
        conn = connect()
    except Exception as exc:  # noqa: BLE001 - it is down, refuses the password, has no connection left
        return Finding("FAIL", "database", f"does not answer: {str(exc)[:160]}; see: journalctl -u mysql -n 50")
    try:
        left = [s.migration.filename for s in inspect_migrations(conn).states if s.state != "applied"]
    finally:
        conn.close()
    return (Finding("FAIL", "database", f"not applied or changed: {', '.join(left[:4])}; run install") if left else
            Finding("ok", "database", "schema is current"))


def settings_not_read(why: Any) -> Finding:
    return Finding("FAIL", "settings", f"{why}. Until that is corrected, nothing that was changed applies; the services go on "
                   "with what they have, but do not start again after a restart")


def settings_unreadable(path: Path) -> Optional[Finding]:
    """Whether the services can read the settings file; root always can."""
    try:
        st, user = path.stat(), pwd.getpwnam(USER)
    except KeyError:
        return None  # nothing is installed yet
    bit = 0o400 if st.st_uid == user.pw_uid else 0o040 if st.st_gid == user.pw_gid else 0o004
    return None if st.st_mode & bit else settings_not_read(
        f"{path} cannot be read by the services (mode {st.st_mode & 0o777:03o}); run: agentloom-team-server install")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> None:
        return None  # it becomes an HTTPError; our own server never sends one here

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def domain_finding(config: TeamConfig) -> Finding:
    """The way members come in: the name, the certificate, the web server.

    Whoever answers there may be a stranger, and the finding goes into a mail that people trust. So nothing of the
    answer is repeated: only its number, or a name of the shape our own have.
    """
    try:
        found = sorted({a[4][0] for a in socket.getaddrinfo(config.domain, 443, proto=socket.IPPROTO_TCP)})
    except OSError:
        return Finding("FAIL", "domain", f"{config.domain} has no DNS record; point an A record at this machine")
    ours = config.tls == "internal"  # our own authority; Caddy keeps its certificate here, and renews ours every few hours
    try:
        context = ssl.create_default_context(
            cafile="/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt" if ours else None)
        opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))
        with opener.open(f"{config.url}/health", timeout=15) as reply:
            said = reply.read(65536)
        left, whole = (1, 1) if ours else certificate_days(config.domain)
    except Exception as exc:  # noqa: BLE001 - an answer can be broken in many ways
        why = (f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else
               str(getattr(exc, "reason", exc))[:120] if isinstance(exc, OSError) else type(exc).__name__)
        why = "there is no certificate for it yet" if NO_CERTIFICATE in why else why
        own = (f" (says /etc/hosts; the public record: dig +short {config.domain} @1.1.1.1)"
               if all(ipaddress.ip_address(a).is_loopback for a in found) else "")
        return Finding("FAIL", "domain", f"{config.domain} is {', '.join(found)}{own}, but https does not work: {why}. "
                       "Does caddy run, and are ports 80 and 443 open to everyone? See: journalctl -u caddy -n 50")
    try:
        name = str(json.loads(said)["service"])
    except (ValueError, TypeError, KeyError):
        name = ""
    if name != f"{config.id}-team":
        name = name if re.fullmatch(r"[a-z][a-z0-9-]{1,39}-team", name) else "another web server"
        return Finding("FAIL", "domain", f"{config.domain} is {', '.join(found)}, and what answers there is {name}")
    if left < whole / 6:  # Caddy renews when a third is left, however short the certificate
        return Finding("FAIL", "domain", f"the certificate ends in {left:.0f} day(s) and was not renewed. Are ports 80 and 443 "
                       "open to everyone? See: journalctl -u caddy -n 50")
    return Finding("ok", "domain", f"{config.url} answers")


def certificate_days(domain: str) -> tuple[float, float]:
    """For how many days the certificate is still good, and for how many it was made."""
    with socket.create_connection((domain, 443), timeout=15) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=domain) as secure:
            start, end = (ssl.cert_time_to_seconds(secure.getpeercert()[k]) for k in ("notBefore", "notAfter"))
    return (end - time.time()) / 86400, (end - start) / 86400


def check(config: TeamConfig, strangers: Callable[[], dict[str, int]]) -> list[Finding]:
    """What works and what does not, from this machine and from its public address."""
    out: list[Finding] = []

    def add(good: bool, label: str, fine: str, bad: str, state: str = "FAIL") -> None:
        out.append(Finding("ok" if good else state, label, fine if good else bad))

    version = installed_version()
    add(version == VERSION, "version", f"{version}", f"installed {version}, this command is {VERSION}")
    for name, good in answers(config, seconds=0).items():
        add(good, name, "answers", f"does not answer; see: journalctl -u {name} -n 50")
    values = read_env()
    wanted = _wanted(config, CURRENT.resolve(), services_env(config, values, values.get("AGENTLOOM_DB_PASSWORD", "")))
    drift = [str(p) for p, text in rendered(config).items() if not p.is_file() or p.read_text(encoding="utf-8") != text]
    unreadable = settings_unreadable(DEFAULT_PATH)
    if unreadable:
        out.append(unreadable)
    else:
        add(not drift and read_json(APPLIED) == wanted, "settings", "applied",
            "team.toml or a secret changed since the last install; run: agentloom-team-server install", "warn")

    attempt(out, "database", lambda: _half_restored() or schema_finding())
    attempt(out, "domain", lambda: domain_finding(config))
    ready = bool(values.get(mail.PASSWORD_ENV)) or config.mail.security == "none"
    add(ready, "mail", "configured; test it with: agentloom-team-server test-mail",
        f"no password, so nobody can sign in; run: agentloom-team-server set-secret {mail.PASSWORD_ENV}")

    def search() -> None:
        from agentloom_runtime.db import connect
        conn = connect()
        try:
            other = conn.execute(f"SELECT COUNT(*) AS n FROM {TEAM_TABLE} WHERE embedding_model <> ?",
                                 [config.embedding_model]).fetchone()["n"]
        finally:
            conn.close()
        if other:
            add(False, "search", "", f"{other} item(s) are indexed for another search mode; run: agentloom-team-server reindex")
        elif config.embedding_model == KEYWORDS:
            add(True, "search", "by words; no text leaves this server", "")
        else:
            why = model_problem(config)
            add(why is None, "search", f"by meaning, {config.embedding_model}; text is sent to OpenAI",
                f"by words for now, and new knowledge is refused. {why}")

    attempt(out, "search", search)
    attempt(out, "backup", lambda: backup_findings(config))
    timers = [t for t in TIMERS if run("systemctl", "is-active", t, check=False).stdout.strip() != "active"]
    add(not timers, "schedule", "backup and hourly check are scheduled", f"not running: {', '.join(timers)}")
    attempt(out, "access", lambda: add(not strangers(), "access", "every live token belongs to a member",
                                  "tokens of people who are not in team.toml: " + ", ".join(sorted(strangers()))
                                  + "; run: agentloom-team-server member remove <id>"))
    return out


def model_problem(config: TeamConfig) -> Optional[str]:
    """Why search by meaning would not work, found out by embedding one word; None when it works."""
    if not os.environ.get(MODEL_KEY):
        return f"{MODEL_KEY} is not set; run: agentloom-team-server set-secret {MODEL_KEY}"
    from agentloom_runtime.memory.embedding_provider import embed_texts

    try:
        return None if embed_texts(["test"], model=config.embedding_model) else "the provider returned nothing"
    except Exception as exc:  # noqa: BLE001 - a wrong key, a misspelt model, no credit, no network
        return f"{type(exc).__name__}: {str(exc)[:200]}"


def backup_findings(config: TeamConfig, now: Optional[float] = None) -> list[Finding]:
    now, status, out = now or time.time(), read_json(STATE_DIR / "backup.json") or {}, []
    good = status.get("last_good")
    hours = int((now - good) / 3600) if good else None
    if hours is None:
        out.append(Finding("FAIL", "backup", "none yet; run: agentloom-team-server backup"))
    elif hours > STALE_HOURS:
        out.append(Finding("FAIL", "backup", f"the last good one is {hours} hours old"))
    elif status.get("state") != "ok":
        out.append(Finding("FAIL", "backup", f"{status.get('state')}: {status.get('error')}"))
    else:
        out.append(Finding("ok", "backup", f"{hours} hours old, {len(files(DIRECTORY))} kept, restore tested "
                           + (time.strftime("%Y-%m-%d", time.localtime(status["last_restore_test"]))
                              if status.get("last_restore_test") else "never")))
    if not config.backup.copy_command:
        out.append(Finding("warn", "backup copy", "backups are only on this machine; set [backup] copy_command"))
    disk = shutil.disk_usage("/var")
    if disk.free < disk.total * 0.1:
        out.append(Finding("FAIL", "disk", f"{disk.free // 2**30} GB free of {disk.total // 2**30}"))
    return out


def watch(config: TeamConfig, send: Callable[[str, str, str], None], *, memory: Path = STATE_DIR / "watch.json",
          look: Optional[Callable[[], Iterable[Finding]]] = None, now: Callable[[], float] = time.time,
          also: Iterable[Finding] = ()) -> list[Finding]:
    """The hourly look. A problem seen twice in a row is mailed to the contact, at most once a day each."""
    if look is None:
        def look() -> Iterable[Finding]:
            out: list[Finding] = []
            for label, one in (
                    ("services", lambda: [Finding("ok" if good else "FAIL", name, "" if good else "does not answer")
                                          for name, good in answers(config, seconds=20).items()]),
                    ("database", lambda: _half_restored() or schema_finding()),
                    ("domain", lambda: domain_finding(config)),
                    ("backup", lambda: backup_findings(config))):
                attempt(out, label, one, seconds=LONGEST_LOOK)
            return out
    bad = {f.label: f for f in [*look(), *also] if f.state == "FAIL"}
    known = read_json(memory) or {}
    fresh = {label: known.get(label) or {"seen": 0, "mailed": 0} for label in bad}
    due = []
    for label, entry in fresh.items():
        entry["seen"] += 1
        if entry["seen"] >= 2 and now() - entry["mailed"] >= 86400:
            due.append(bad[label])
    if due:
        send(config.contact_member.email, f"{config.name}: the server needs attention",
             "".join(f"- {f.label}: {f.text}\n" for f in due) + "\nOn the server, run: sudo agentloom-team-server check\n")
        for f in due:
            fresh[f.label]["mailed"] = int(now())
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text(json.dumps(fresh) + "\n", encoding="utf-8")
    return list(bad.values())

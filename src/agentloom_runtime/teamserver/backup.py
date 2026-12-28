"""The nightly backup: dump, verify, keep, copy away, test a restore, and tell someone when it fails.

Runs as root on the server (``agentloom-team-server backup``), where MySQL lets root in without a password.
A backup nobody has restored is a guess, so every week the newest file is loaded into a scratch database and
its rows are compared with what the live database held around the dump. Every outcome is written to
``backup.json``, which the web page shows, and every failure is mailed to the team's contact.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from agentloom_runtime.teamserver.app import BACKUP_STATUS, read_json
from agentloom_runtime.teamserver.config import TeamConfig, good_file

DIRECTORY = Path("/var/backups/agentloom-team")
DATABASE = "agentloom_team"
SCRATCH = "agentloom_team_restore_test"
HALF = "restore-broke-off"  # next to the status file, while the database holds no whole state
TEST_EVERY = 7 * 86400
END = b"-- Dump completed"
_FILE = re.compile(r"^(?P<team>[a-z][a-z0-9-]*)-(?P<day>\d{4}-\d{2}-\d{2})-\d{6}\.sql\.gz$")


class BackupError(RuntimeError):
    """Shown to the administrator and mailed; it names a step, never data."""


class Stopped(BaseException):
    """The job is ended from outside. Not an Exception: no step may take it for a failure of its own and go on."""


def _run(command: list[str], **kw: Any) -> subprocess.CompletedProcess:
    try:
        done = subprocess.run(command, stderr=subprocess.PIPE, **kw)
    except FileNotFoundError:
        raise BackupError(f"{command[0]} is not installed") from None
    except subprocess.TimeoutExpired as exc:
        raise BackupError(f"{command[0]} gave no answer within {exc.timeout:.0f} seconds") from None
    if done.returncode != 0:
        raise BackupError(f"{command[0]} failed ({done.returncode}): {done.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return done


def mysql(sql: str, database: Optional[str] = None) -> list[list[str]]:
    done = _run(["mysql", "-u", "root", "-N", "-B", *([database] if database else [])],
                input=sql.encode(), stdout=subprocess.PIPE)
    return [line.split("\t") for line in done.stdout.decode("utf-8").splitlines()]


def counts(database: str) -> dict[str, int]:
    """Rows of every table, counted (the server's own estimate is too rough to compare)."""
    tables = [r[0] for r in mysql("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_TYPE = 'BASE TABLE' "
                                  f"AND TABLE_SCHEMA = '{database}' ORDER BY 1")]
    if not tables:
        return {}
    return {name: int(n) for name, n in mysql(
        " UNION ALL ".join(f"SELECT '{t}', COUNT(*) FROM `{t}`" for t in tables), database)}


TOKEN_TABLES = ("service_tokens", "session_service_tokens")


def ended_tokens(database: str) -> dict[str, list[str]]:
    """Every token somebody ended, by table. An older backup would bring them back to life."""
    return {table: [i for (i,) in mysql(f"SELECT token_id FROM {table} WHERE revoked_at IS NOT NULL", database)]
            for table in TOKEN_TABLES}


def end_tokens(database: str, ended: dict[str, list[str]]) -> None:
    """End these tokens again after a restore, and sign every browser out."""
    sql = [f"UPDATE team_web_sessions SET revoked_at = {int(time.time())} WHERE revoked_at IS NULL"]
    for table, ids in ended.items():
        assert table in TOKEN_TABLES and all(re.fullmatch(r"[A-Za-z0-9_-]+", i) for i in ids)
        if ids:
            sql.append(f"UPDATE {table} SET revoked_at = CURRENT_TIMESTAMP WHERE revoked_at IS NULL AND token_id IN ("
                       + ", ".join(f"'{i}'" for i in ids) + ")")
    mysql("; ".join(sql), database)


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()


def verify(path: Path) -> None:
    """The file unpacks, reaches mysqldump's last line, and still has the checksum it was stored with."""
    tail = b""
    try:
        with gzip.open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                tail = (tail + block)[-400:]
    except (OSError, EOFError):
        raise BackupError(f"{path.name} cannot be unpacked") from None
    if END not in tail:
        raise BackupError(f"{path.name} is not complete")
    note = Path(f"{path}.json")
    if note.is_file() and (read_json(note) or {}).get("sha256") != _digest(path):
        raise BackupError(f"{path.name} has changed since it was stored")


def files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.glob("*.sql.gz") if _FILE.match(p.name)) if directory.is_dir() else []


def to_keep(names: list[str], daily: int, weekly: int, monthly: int) -> set[str]:
    """The ten newest files, and the newest of each of the last days, weeks and months that have one.

    The ten matter on a busy day: the backup made before an upgrade must outlive the next one.
    """
    newest = sorted(names, reverse=True)
    keep = set(newest[:10])
    for size, period in ((daily, lambda d: d.isoformat()), (weekly, lambda d: d.isocalendar()[:2]),
                         (monthly, lambda d: (d.year, d.month))):
        seen: set[Any] = set()
        for name in newest:
            key = period(datetime.strptime(_FILE.match(name)["day"], "%Y-%m-%d").date())
            if key not in seen and len(seen) < size:
                seen.add(key)
                keep.add(name)
    return keep


class Backups:
    def __init__(self, config: TeamConfig, send: Callable[[str, str, str], None], *, directory: Path = DIRECTORY,
                 status_file: Path = BACKUP_STATUS, database: str = DATABASE, now: Callable[[], float] = time.time):
        self.config, self.send, self.directory, self.status_file = config, send, directory, status_file
        self.database, self.now, self.half = database, now, status_file.with_name(HALF)

    def status(self) -> dict[str, Any]:
        return read_json(self.status_file) or {}

    def _write(self, **changes: Any) -> dict[str, Any]:
        status = {**self.status(), **changes}
        self.status_file.parent.mkdir(parents=True, exist_ok=True)
        new = self.status_file.with_suffix(".new")
        new.write_text(json.dumps(status, indent=1) + "\n", encoding="utf-8")
        new.chmod(0o644)  # times, sizes and error text; the web page reads it
        new.replace(self.status_file)
        return status

    def _failed(self, state: str, exc: Exception) -> None:
        status = self._write(state=state, at=int(self.now()), error=str(exc)[:500])
        good = status.get("last_good")
        when = datetime.fromtimestamp(good).strftime("%Y-%m-%d %H:%M") if good else "never"
        try:
            self.send(self.config.contact_member.email, f"{self.config.name}: the server's backup needs attention",
                      f"What happened: {exc}\n\nLast good backup: {when}\n\nOn the server, run:\n"
                      "    sudo agentloom-team-server check\n    sudo agentloom-team-server backup\n")
        except Exception as mail_exc:  # noqa: BLE001 - the status file and the exit code still say it
            print(f"the warning could not be mailed: {mail_exc}", flush=True)

    def dump(self) -> Path:
        if self.half.exists():
            raise BackupError("a restore broke off and the database is incomplete, so there is nothing to back up; restore a file")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        for left in self.directory.glob("*.part"):
            left.unlink()
        stamp = datetime.fromtimestamp(self.now()).strftime("%Y-%m-%d-%H%M%S")
        final = self.directory / f"{self.config.id}-{stamp}.sql.gz"
        part = final.with_suffix(".part")
        before = counts(self.database)
        if not before:
            raise BackupError(f"the database {self.database} has no tables")
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as out:
                proc = subprocess.Popen(["mysqldump", "-u", "root", "--single-transaction", "--quick", "--hex-blob",
                                         "--routines", "--triggers", "--no-tablespaces", self.database],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                shutil.copyfileobj(proc.stdout, out, 1 << 20)
                error = proc.stderr.read().decode("utf-8", "replace").strip()
                if proc.wait() != 0:
                    part.unlink()
                    raise BackupError(f"mysqldump failed: {error[-300:]}")
        verify(part)
        note = Path(f"{final}.json")
        note.write_text(json.dumps({"sha256": _digest(part), "rows_before": before, "rows_after": counts(self.database)},
                                   sort_keys=True) + "\n", encoding="utf-8")
        note.chmod(0o600)
        part.replace(final)
        return final

    def mine(self) -> list[Path]:
        """Files this program named, of this team, oldest first; anything else in the directory is left alone."""
        return [p for p in files(self.directory) if _FILE.match(p.name)["team"] == self.config.id]

    def prune(self) -> list[str]:
        mine = [p.name for p in self.mine()]
        b = self.config.backup
        gone = sorted(set(mine) - to_keep(mine, b.keep_daily, b.keep_weekly, b.keep_monthly))
        for name in gone:
            (self.directory / name).unlink()
            (self.directory / f"{name}.json").unlink(missing_ok=True)
        return gone

    def copy_away(self, path: Path) -> None:
        """The backup and the settings file: together they rebuild the server on another machine."""
        for file in (path, good_file()):  # a broken settings file must not replace the good one there
            if self.config.backup.copy_command and file.is_file():
                _run([word.replace("{file}", str(file)) for word in self.config.backup.copy_command],
                     stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=3600)

    def replace(self, path: Path, migrate: Callable[[], Any], ended: dict[str, list[str]], kept: Optional[Path]) -> None:
        """Put the contents of ``path`` in the database; if that breaks off, put ``kept`` back.

        While the database holds no whole state, the file ``half`` exists. The services do not start then, not
        even after a reboot, and no backup is made.
        """
        def fill(file: Path, finish: Callable[[], Any]) -> None:
            empty(self.database)
            load(file, self.database)
            finish()
            self.half.unlink()

        def migrate_and_end() -> None:
            migrate()  # the file may be from an earlier version
            end_tokens(self.database, ended)

        self.half.parent.mkdir(parents=True, exist_ok=True)
        self.half.write_text(f"{kept.name if kept else ''}\n", encoding="utf-8")
        try:
            fill(path, migrate_and_end)
        except BaseException as exc:
            why = f"{path.name} was not restored: {str(exc) or type(exc).__name__}."
            stopped = "The database is incomplete, so the services stay stopped until a restore succeeds"
            if kept is None:
                raise BackupError(f"{why} {stopped}: agentloom-team-server restore FILE --yes --discard-present") from exc
            try:
                fill(kept, lambda: None)
            except BaseException as again:
                raise BackupError(f"{why} Putting the state before back failed too: {again}. {stopped}. That state is in {kept}; "
                                  f"when the cause is gone: agentloom-team-server restore {kept.name} --yes --discard-present") from exc
            raise BackupError(f"{why} The state before is back; nothing was lost") from exc

    def restore_test(self, path: Optional[Path] = None) -> dict[str, int]:
        """Load a backup into a scratch database and compare it with what was counted around the dump."""
        path = path or next(reversed(self.mine()), None)
        if path is None:
            raise BackupError("there is no backup to test")
        got, note = try_load(path), read_json(Path(f"{path}.json")) or {}
        before, after = note.get("rows_before", {}), note.get("rows_after", {})
        for table in before.keys() | got.keys():
            low, high = sorted((before.get(table, -1), after.get(table, -1)))
            if not low <= got.get(table, -2) <= high:
                raise BackupError(f"the restored table {table} has {got.get(table, 'no')} rows; the live one had {low} to {high}")
        self._write(last_restore_test=int(self.now()), restore_tested_file=path.name)
        return got

    def run(self) -> dict[str, Any]:
        """The nightly job. Raises after writing the status and mailing the contact."""
        failed: list[tuple[str, Exception]] = []
        try:
            return self._steps(failed)
        except Stopped as exc:  # at once: in a minute and a half systemd kills what is left
            problem = BackupError("; ".join(str(e) for e in (*(e for _, e in failed), exc)))
            self._failed("stopped", problem)
            raise problem from None

    def _steps(self, failed: list[tuple[str, Exception]]) -> dict[str, Any]:
        try:
            path = self.dump()
        except Exception as exc:
            failed.append(("failed", exc))
            self._failed("failed", exc)
            raise
        self._write(state="ok", at=int(self.now()), last_good=int(self.now()), file=path.name, bytes=path.stat().st_size,
                    error=None)
        for state, step in (("copy_failed", lambda: self.copy_away(path)),
                            ("restore_test_failed", lambda: self._test_if_due(path)), ("prune_failed", self.prune)):
            try:
                step()  # each on its own: a copy that fails every night must not end the restore tests
            except Exception as exc:  # noqa: BLE001 - reported together below
                failed.append((state, exc))
        if failed:
            problem = failed[0][1] if len(failed) == 1 else BackupError("; ".join(str(exc) for _, exc in failed))
            self._failed(failed[0][0], problem)
            raise problem
        return self.status()

    def _test_if_due(self, path: Path) -> None:
        if self.now() - (self.status().get("last_restore_test") or 0) >= TEST_EVERY - 3600:
            self.restore_test(path)


def try_load(path: Path) -> dict[str, int]:
    """The rows per table of a backup, loaded into a database of its own that is dropped again."""
    verify(path)
    try:
        empty(SCRATCH)
        load(path, SCRATCH)
        got = counts(SCRATCH)
    except Stopped:
        raise  # no time to tidy up, and perhaps no database that answers; the next test begins with an empty one
    except BaseException:
        mysql(f"DROP DATABASE IF EXISTS {SCRATCH}")
        raise
    mysql(f"DROP DATABASE IF EXISTS {SCRATCH}")
    if not got:
        raise BackupError(f"{path.name} holds no tables")
    return got


def empty(database: str) -> None:
    mysql(f"DROP DATABASE IF EXISTS {database}; CREATE DATABASE {database} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")


def load(path: Path, database: str) -> None:
    """Load a dump into ``database``."""
    proc = subprocess.Popen(["mysql", "-u", "root", database], stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with gzip.open(path, "rb") as fh:
            shutil.copyfileobj(fh, proc.stdin, 1 << 20)
        proc.stdin.close()
    except BrokenPipeError:
        pass
    error = proc.stderr.read().decode("utf-8", "replace").strip()
    if proc.wait() != 0:
        raise BackupError(f"loading {path.name} failed: {error[-300:]}")

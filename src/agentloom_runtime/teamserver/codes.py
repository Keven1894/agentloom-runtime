"""Codes sent by email. A member's mailbox is what proves who is asking.

``start`` answers the same way whether or not the name belongs to a member, and keeps a row either way,
so requests are counted per network. ``finish`` allows five tries, once, within 15 minutes, for the same
purpose and the same subject (a device name, or the browser that asked).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import time
from typing import Any, Callable, Optional

from agentloom_runtime.db import dialect

TABLE = "team_codes"
LOCK = "agentloom_team_codes"
SECONDS = 15 * 60
TRIES = 5
PER_NETWORK = 10          # requests from one network in 15 minutes
PER_MEMBER_NETWORK = 4    # for one name from one network in an hour
PER_MEMBER = 20           # for one name from everywhere in an hour: a limit on mail, not on guessing
KEEP_SECONDS = 30 * 86400


class CodeError(ValueError):
    """Shown to the person: what to do next, never whether a name exists."""


def network_of(address: str) -> str:
    """The /24 (IPv4) or /48 (IPv6) an address is in."""
    try:
        ip = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return "unknown"
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ipaddress.ip_network(f"{ip}/{24 if ip.version == 4 else 48}", strict=False))


def _digest(code_id: str, code: str) -> str:
    return hashlib.sha256(f"{code_id}:{code}".encode()).hexdigest()


class Codes:
    def __init__(self, connect: Callable[[], Any], now: Callable[[], float] = time.time):
        self._connect, self._now = connect, now

    def start(self, kind: str, name: str, subject: str, network: str, *, known: bool) -> tuple[str, str]:
        """``(code id, code)``. The caller mails the code, and only when ``known``."""
        now, name = int(self._now()), name.strip().lower()[:191]
        conn = self._connect()
        mysql = dialect.of(conn) != dialect.SQLITE
        try:
            # One at a time: requests that count together would each see room for one more.
            if not mysql:
                conn.execute("BEGIN IMMEDIATE")
            elif not conn.execute("SELECT GET_LOCK(?, 10) AS got", [LOCK]).fetchone()["got"]:
                raise CodeError("the server is busy; try again in a minute")

            def count(where: str, params: list[Any]) -> int:
                return int(conn.execute(f"SELECT COUNT(*) AS n FROM {TABLE} WHERE {where}", params).fetchone()["n"])

            if (count("network = ? AND created_at > ?", [network, now - 15 * 60]) >= PER_NETWORK
                    or count("member = ? AND network = ? AND created_at > ?", [name, network, now - 3600])
                    >= PER_MEMBER_NETWORK
                    or count("member = ? AND created_at > ?", [name, now - 3600]) >= PER_MEMBER):
                raise CodeError("too many codes were asked for; wait an hour and try again")
            code_id, code = secrets.token_hex(16), f"{secrets.randbelow(10 ** 8):08d}"
            conn.execute(f"INSERT INTO {TABLE} (code_id, kind, member, subject, code_sha256, network, mailed, "
                         "attempts, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                         [code_id, kind, name, subject, _digest(code_id, code), network, int(known), now, now + SECONDS])
            conn.commit()
        except BaseException:
            conn.rollback()
            conn.close()  # which also gives the lock back
            raise
        try:
            if mysql:
                conn.execute("SELECT RELEASE_LOCK(?) AS gone", [LOCK]).fetchone()
            self._prune(conn, now)
            return code_id, code
        finally:
            conn.close()

    def _prune(self, conn: Any, now: int) -> None:
        """On its own: in one transaction with the insert, two people asking at once deadlock on MySQL."""
        try:
            conn.execute(f"DELETE FROM {TABLE} WHERE created_at < ?", [now - KEEP_SECONDS])
            conn.commit()
        except Exception:  # noqa: BLE001 - old rows can wait for the next request; the code must not
            conn.rollback()

    def finish(self, kind: str, code_id: str, code: str, subject: Optional[str] = None) -> tuple[str, str]:
        """``(member, subject)`` for the right code, which is then used up."""
        now, code = int(self._now()), "".join((code or "").split())
        again = "this code is wrong, used or expired; ask for a new one"
        conn = self._connect()
        try:
            lock = ""
            if dialect.of(conn) == dialect.SQLITE:
                conn.execute("BEGIN IMMEDIATE")
            else:
                lock = " FOR UPDATE"  # two answers at once must not both pass
            row = conn.execute(f"SELECT member, subject, code_sha256, mailed, attempts, expires_at, used_at FROM {TABLE} "
                               f"WHERE code_id = ? AND kind = ?{lock}", [str(code_id or ""), kind]).fetchone()
            if (row is None or row["used_at"] is not None or int(row["expires_at"]) <= now
                    or int(row["attempts"]) >= TRIES
                    or (subject is not None and not hmac.compare_digest(str(row["subject"]), subject))):
                raise CodeError(again)
            if not int(row["mailed"]) or not hmac.compare_digest(row["code_sha256"], _digest(code_id, code)):
                conn.execute(f"UPDATE {TABLE} SET attempts = attempts + 1 WHERE code_id = ?", [code_id])
                conn.commit()
                left = TRIES - int(row["attempts"]) - 1
                raise CodeError(f"wrong code; {left} attempt(s) left" if left > 0 else again)
            conn.execute(f"UPDATE {TABLE} SET used_at = ? WHERE code_id = ?", [now, code_id])
            conn.commit()
            return row["member"], row["subject"]
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

"""Personal tokens and the audit trail for the session service.

A token is the only credential a remote session client holds. It replaces the
database username and password, so it must be cheap to issue and to take away:

* Format ``als_<token_id>_<secret>``. The fixed prefix lets secret scanners
  recognize a leaked token; the token id lets the service find the row without
  storing the secret.
* Only ``sha256(secret)`` is stored. The plaintext is shown once, at issue.
* A token names exactly one agent. The service derives the caller's agent from
  the token and never from anything the client sends.
* Scopes: ``agent`` (its own sessions only) and ``admin`` (every session,
  plus maintenance operations).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional, Protocol

from agentloom_runtime.db import connect

TOKEN_PREFIX = "als"
SCOPE_AGENT = "agent"
SCOPE_ADMIN = "admin"
KNOWN_SCOPES = frozenset({SCOPE_AGENT, SCOPE_ADMIN})
DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")


def parse_device_id(note: Optional[str]) -> Optional[str]:
    """The stable device key of a token whose note reads ``device:<id>``, else None.

    The note is written by the operator when the token is issued, so the device
    comes from the server's token table, never from anything the client sends.
    """
    text = (note or "").strip()
    if not text.lower().startswith("device:"):
        return None
    rest = text[len("device:"):].split()
    candidate = rest[0].lower() if rest else ""
    return candidate if DEVICE_ID_RE.fullmatch(candidate) else None


@dataclass(frozen=True)
class Principal:
    """Who is calling, as established by the service from the token."""

    token_id: str
    agent_id: str
    scopes: frozenset = field(default_factory=lambda: frozenset({SCOPE_AGENT}))
    device_id: Optional[str] = None

    @property
    def is_admin(self) -> bool:
        return SCOPE_ADMIN in self.scopes


def new_token() -> tuple[str, str, str]:
    """Return ``(plaintext, token_id, secret_sha256)``."""
    token_id = secrets.token_hex(6)
    secret = secrets.token_hex(32)
    return f"{TOKEN_PREFIX}_{token_id}_{secret}", token_id, _digest(secret)


def parse_token(token: str) -> Optional[tuple[str, str]]:
    """Split a presented token into ``(token_id, secret)``, or None if malformed."""
    parts = (token or "").strip().split("_")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _scopes_from_text(text: Optional[str]) -> frozenset:
    found = {s.strip() for s in (text or "").split(",") if s.strip()}
    return frozenset(found & KNOWN_SCOPES) or frozenset({SCOPE_AGENT})


@dataclass
class TokenRow:
    token_id: str
    agent_id: str
    secret_sha256: str
    scopes: frozenset
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    note: Optional[str] = None
    # The store's clock when the row was read. Expiry is judged against this,
    # never against the clock of whichever process happens to verify.
    clock: Optional[datetime] = None

    def public(self) -> dict[str, Any]:
        """Everything except the digest, for listings."""
        return {
            "token_id": self.token_id,
            "agent_id": self.agent_id,
            "scopes": sorted(self.scopes),
            "created_at": _iso(self.created_at),
            "expires_at": _iso(self.expires_at),
            "revoked_at": _iso(self.revoked_at),
            "last_used_at": _iso(self.last_used_at),
            "note": self.note,
        }


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def check_token(row: Optional[TokenRow], secret: str, now: datetime) -> tuple[Optional[Principal], str]:
    """Pure verification, shared by every token store.

    Returns ``(principal, "")`` on success, else ``(None, reason)``. Reasons are
    for the audit log; the client only ever sees "invalid token".
    """
    if row is None:
        return None, "unknown_token"
    if not hmac.compare_digest(row.secret_sha256, _digest(secret)):
        return None, "bad_secret"
    if row.revoked_at is not None:
        return None, "revoked"
    if row.expires_at is not None and row.expires_at <= now:
        return None, "expired"
    return Principal(token_id=row.token_id, agent_id=row.agent_id, scopes=row.scopes,
                     device_id=parse_device_id(row.note)), ""


class TokenStore(Protocol):
    def get(self, token_id: str) -> Optional[TokenRow]: ...
    def issue(
        self,
        agent_id: str,
        scopes: frozenset,
        expires_at: Optional[datetime] = None,
        note: Optional[str] = None,
        expires_days: Optional[int] = None,
    ) -> tuple[str, TokenRow]: ...
    def revoke(self, token_id: str) -> bool: ...
    def list(self, agent_id: Optional[str] = None) -> list[TokenRow]: ...
    def touch(self, token_id: str) -> None: ...


def verify(store: TokenStore, token: str, now: Optional[datetime] = None) -> tuple[Optional[Principal], str]:
    parsed = parse_token(token)
    if parsed is None:
        return None, "malformed"
    token_id, secret = parsed
    row = store.get(token_id)
    # One clock for every time column: the store's. The service, the admin CLI
    # and the database can sit in different time zones.
    clock = now or (row.clock if row is not None and row.clock is not None else datetime.now())
    principal, reason = check_token(row, secret, clock)
    if principal is not None:
        try:
            store.touch(token_id)
        except Exception:  # noqa: BLE001 - last-used bookkeeping must not fail a call
            pass
    return principal, reason


class MemoryTokenStore:
    """In-process store for tests and for a single-user development service."""

    def __init__(self) -> None:
        self.rows: dict[str, TokenRow] = {}

    def get(self, token_id: str) -> Optional[TokenRow]:
        return self.rows.get(token_id)

    def issue(self, agent_id, scopes=frozenset({SCOPE_AGENT}), expires_at=None, note=None, expires_days=None):
        plaintext, token_id, digest = new_token()
        if expires_days:
            expires_at = datetime.now() + timedelta(days=expires_days)
        row = TokenRow(token_id, agent_id, digest, frozenset(scopes), datetime.now(), expires_at, None, None, note)
        self.rows[token_id] = row
        return plaintext, row

    def revoke(self, token_id: str) -> bool:
        row = self.rows.get(token_id)
        if row is None or row.revoked_at is not None:
            return False
        row.revoked_at = datetime.now()
        return True

    def list(self, agent_id: Optional[str] = None) -> list[TokenRow]:
        return [r for r in self.rows.values() if agent_id is None or r.agent_id == agent_id]

    def touch(self, token_id: str) -> None:
        row = self.rows.get(token_id)
        if row is not None:
            row.last_used_at = datetime.now()


_TOKEN_COLUMNS = (
    "token_id, agent_id, secret_sha256, scopes, created_at, expires_at, "
    "revoked_at, last_used_at, note"
)


def _row(r: Any) -> TokenRow:
    return TokenRow(
        token_id=r["token_id"],
        agent_id=r["agent_id"],
        secret_sha256=r["secret_sha256"],
        scopes=_scopes_from_text(r["scopes"]),
        created_at=r["created_at"],
        expires_at=r["expires_at"],
        revoked_at=r["revoked_at"],
        last_used_at=r["last_used_at"],
        note=r["note"],
        clock=_col(r, "db_clock"),
    )


def _col(r: Any, name: str) -> Any:
    try:
        return r[name]
    except (KeyError, IndexError, TypeError):
        return None


class DbTokenStore:
    """Tokens in ``session_service_tokens`` (migration 023).

    Every time column is written and judged with the **database clock**
    (``CURRENT_TIMESTAMP``), the same convention as the session store. The
    service may run in a container on UTC while the database and the operator
    are on local time; mixing those clocks made tokens expire hours early and
    stamped last-used times in the future.
    """

    def get(self, token_id: str) -> Optional[TokenRow]:
        conn = connect()
        try:
            r = conn.execute(
                f"SELECT {_TOKEN_COLUMNS}, CURRENT_TIMESTAMP AS db_clock "
                "FROM session_service_tokens WHERE token_id = ?",
                [token_id],
            ).fetchone()
            return _row(r) if r else None
        finally:
            conn.close()

    def issue(self, agent_id, scopes=frozenset({SCOPE_AGENT}), expires_at=None, note=None, expires_days=None):
        plaintext, token_id, digest = new_token()
        scope_text = ",".join(sorted(frozenset(scopes) & KNOWN_SCOPES)) or SCOPE_AGENT
        if expires_days:
            expiry_sql, expiry_param = "DATE_ADD(CURRENT_TIMESTAMP, INTERVAL ? DAY)", int(expires_days)
        else:
            expiry_sql, expiry_param = "?", expires_at
        conn = connect()
        try:
            conn.execute(
                "INSERT INTO session_service_tokens "
                "(token_id, agent_id, secret_sha256, scopes, created_at, expires_at, note) "
                f"VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, {expiry_sql}, ?)",
                [token_id, agent_id, digest, scope_text, expiry_param, note],
            )
            conn.commit()
        finally:
            conn.close()
        return plaintext, self.get(token_id)

    def revoke(self, token_id: str) -> bool:
        conn = connect()
        try:
            cur = conn.execute(
                "UPDATE session_service_tokens SET revoked_at = CURRENT_TIMESTAMP "
                "WHERE token_id = ? AND revoked_at IS NULL",
                [token_id],
            )
            conn.commit()
            return bool(getattr(cur, "rowcount", 0))
        finally:
            conn.close()

    def list(self, agent_id: Optional[str] = None) -> list[TokenRow]:
        conn = connect()
        try:
            if agent_id:
                rows = conn.execute(
                    f"SELECT {_TOKEN_COLUMNS} FROM session_service_tokens "
                    "WHERE agent_id = ? ORDER BY created_at DESC",
                    [agent_id],
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_TOKEN_COLUMNS} FROM session_service_tokens ORDER BY created_at DESC"
                ).fetchall()
            return [_row(r) for r in rows]
        finally:
            conn.close()

    def touch(self, token_id: str) -> None:
        conn = connect()
        try:
            conn.execute(
                "UPDATE session_service_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE token_id = ?",
                [token_id],
            )
            conn.commit()
        finally:
            conn.close()


# --------------------------------------------------------------------------
# audit
# --------------------------------------------------------------------------


class AuditSink(Protocol):
    def record(self, entry: dict[str, Any]) -> None: ...


class MemoryAuditSink:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def record(self, entry: dict[str, Any]) -> None:
        self.entries.append(dict(entry))


class DbAuditSink:
    """Rows in ``session_service_audit`` (migration 023).

    The audit trail is a record, not a gate: if writing it fails, the call
    still completes and the failure is reported on stderr.
    """

    def record(self, entry: dict[str, Any]) -> None:
        try:
            conn = connect()
            try:
                conn.execute(
                    "INSERT INTO session_service_audit "
                    "(audit_id, occurred_at, token_id, agent_id, op, status, session_id, detail) "
                    "VALUES (?, CURRENT_TIMESTAMP, ?, ?, ?, ?, ?, ?)",
                    [
                        uuid.uuid4().hex,
                        entry.get("token_id"),
                        entry.get("agent_id"),
                        entry.get("op"),
                        int(entry.get("status") or 0),
                        entry.get("session_id"),
                        (entry.get("detail") or "")[:500],
                    ],
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            print(f"warning: session audit write failed: {exc}", file=sys.stderr)

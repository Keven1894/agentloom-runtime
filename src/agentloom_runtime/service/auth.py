"""Caller tokens for a service: who is calling, from a credential (G4).

A service establishes its caller from a token, never from anything the call
claims about itself. This module is the generic form of the session service's
tokens (``session/tokens.py``), with what any service needs besides:

* **caller class** - the kind of caller (for example ``operator``, ``worker``,
  ``service``); a service's policy decides what each class may do;
* **audience** - the service a token is for. A token issued for one service is
  refused by another, even when they share the token table;
* **scopes** - free-form grants beyond the class (``admin``, ``tasks:write``);
* **legacy tokens** - a deployment moving from plaintext tokens imports their
  hashes (``import_legacy``); such a token is found by its hash, so callers keep
  the value they have while nothing readable is stored.

Format of new tokens: ``als_<token_id>_<secret>`` (as the session service). Only
``sha256(secret)`` is stored, and compared in constant time. The plaintext is
shown once, when the token is issued.

A call with no token is the ``anonymous`` principal: it is up to the service's
policy (``service.policy``) what anonymous callers may do.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Optional, Protocol

from agentloom_runtime.session.tokens import TOKEN_PREFIX, new_token, parse_token

CLASS_ANONYMOUS = "anonymous"
SCOPE_ADMIN = "admin"
_NAME = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
_TABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

#: Why a presented token was refused (never sent to the caller; audited only).
REASONS = ("malformed", "unknown_token", "bad_secret", "revoked", "expired", "wrong_audience")


def digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _names(values: Iterable[str], what: str) -> frozenset:
    out = set()
    for value in values or ():
        value = str(value).strip()
        if not _NAME.match(value):
            raise ValueError(f"invalid {what} {value!r}: lower-case letters, digits and _.:- only")
        out.add(value)
    return frozenset(out)


@dataclass(frozen=True)
class Principal:
    """The caller, as established from its token (or ``ANONYMOUS``)."""

    agent: Optional[str]
    caller_class: str
    scopes: frozenset = field(default_factory=frozenset)
    audience: Optional[str] = None
    token_id: Optional[str] = None

    @property
    def is_anonymous(self) -> bool:
        return self.caller_class == CLASS_ANONYMOUS

    def has(self, scope: str) -> bool:
        return scope in self.scopes or SCOPE_ADMIN in self.scopes


ANONYMOUS = Principal(agent=None, caller_class=CLASS_ANONYMOUS)


@dataclass(frozen=True)
class ServiceToken:
    token_id: str
    agent: str
    caller_class: str
    scopes: frozenset
    audience: str
    secret_sha256: str
    created_at: Any = None
    expires_at: Any = None
    revoked_at: Any = None
    last_used_at: Any = None
    note: Optional[str] = None

    def principal(self) -> Principal:
        return Principal(self.agent, self.caller_class, self.scopes, self.audience, self.token_id)


def check(row: Optional[ServiceToken], presented_sha256: str, audience: Optional[str],
          now: datetime) -> tuple[Optional[Principal], str]:
    """Judge one token row. Returns ``(principal, "ok")`` or ``(None, reason)``."""
    if row is None:
        return None, "unknown_token"
    if not hmac.compare_digest(row.secret_sha256, presented_sha256):
        return None, "bad_secret"
    if row.revoked_at is not None:
        return None, "revoked"
    if row.expires_at is not None and _as_datetime(row.expires_at) <= now:
        return None, "expired"
    if audience is not None and row.audience != audience:
        return None, "wrong_audience"
    return row.principal(), "ok"


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("T", " ")[:26])


class TokenStore(Protocol):
    def get(self, token_id: str) -> Optional[ServiceToken]: ...

    def find(self, secret_sha256: str) -> Optional[ServiceToken]: ...

    def issue(self, agent: str, caller_class: str, audience: str, scopes: Iterable[str] = (),
              expires_days: Optional[int] = None, note: Optional[str] = None) -> tuple[str, ServiceToken]: ...

    def import_legacy(self, agent: str, caller_class: str, audience: str, legacy_token: str,
                      scopes: Iterable[str] = (), note: Optional[str] = None) -> ServiceToken: ...

    def revoke(self, token_id: str) -> bool: ...

    def list(self, agent: Optional[str] = None, audience: Optional[str] = None) -> list[ServiceToken]: ...

    def touch(self, token_id: str) -> None: ...

    def now(self) -> datetime: ...


def authenticate(store: TokenStore, token: Optional[str], audience: Optional[str],
                 *, allow_legacy: bool = True) -> tuple[Optional[Principal], str]:
    """The principal for a presented token.

    No token: ``(ANONYMOUS, "anonymous")``. A token that does not verify:
    ``(None, reason)``, and the reason must not reach the caller.
    """
    token = (token or "").strip()
    if not token:
        return ANONYMOUS, "anonymous"
    parsed = parse_token(token)
    if parsed is not None:
        token_id, secret = parsed
        row, presented = store.get(token_id), digest(secret)
    elif allow_legacy and not token.startswith(f"{TOKEN_PREFIX}_"):
        presented = digest(token)
        row = store.find(presented)
    else:
        return None, "malformed"
    principal, reason = check(row, presented, audience, store.now())
    if principal is not None:
        try:
            store.touch(principal.token_id)
        except Exception as exc:  # noqa: BLE001 - last-used is best effort
            print(f"[service.auth] could not record last use: {exc}", file=sys.stderr)
    return principal, reason


def rotate(store: TokenStore, token_id: str, expires_days: Optional[int] = None,
           note: Optional[str] = None) -> tuple[str, ServiceToken]:
    """Issue a replacement with the same agent, class, audience and scopes, then revoke the old one."""
    old = store.get(token_id)
    if old is None:
        raise KeyError(f"no token {token_id!r}")
    plaintext, row = store.issue(old.agent, old.caller_class, old.audience, old.scopes,
                                 expires_days=expires_days, note=note or f"rotated from {token_id}")
    store.revoke(token_id)
    return plaintext, row


def check_identity(principal: Principal, claimed: Optional[str]) -> Optional[str]:
    """A reason to refuse when an argument names a different agent than the token; else None.

    An ``admin`` principal may act for another agent (the caller should audit it).
    """
    if not claimed or principal.agent is None:
        return None
    if str(claimed).strip().lower() == principal.agent.lower() or principal.has(SCOPE_ADMIN):
        return None
    return f"the token belongs to {principal.agent!r}, not {claimed!r}"


# --- stores --------------------------------------------------------------------------------


class MemoryTokenStore:
    """In-process tokens, for tests and single-process tools."""

    def __init__(self, clock: Callable[[], datetime] = datetime.now):
        self._rows: dict[str, ServiceToken] = {}
        self._clock = clock

    def now(self) -> datetime:
        return self._clock()

    def get(self, token_id):
        return self._rows.get(token_id)

    def find(self, secret_sha256):
        return next((r for r in self._rows.values() if r.secret_sha256 == secret_sha256), None)

    def _put(self, row: ServiceToken) -> ServiceToken:
        self._rows[row.token_id] = row
        return row

    def issue(self, agent, caller_class, audience, scopes=(), expires_days=None, note=None):
        _names([caller_class], "caller class")
        _names([audience], "audience")
        plaintext, token_id, secret_sha256 = new_token()
        expires = self.now() + timedelta(days=expires_days) if expires_days else None
        return plaintext, self._put(ServiceToken(token_id, agent, caller_class, _names(scopes, "scope"), audience,
                                                 secret_sha256, self.now(), expires, None, None, note))

    def import_legacy(self, agent, caller_class, audience, legacy_token, scopes=(), note=None):
        if not legacy_token or legacy_token.startswith(f"{TOKEN_PREFIX}_"):
            raise ValueError("a legacy token is a plaintext value that is not in the als_ format")
        _names([caller_class], "caller class")
        _names([audience], "audience")
        existing = self.find(digest(legacy_token))
        if existing is not None:
            return existing
        return self._put(ServiceToken(uuid.uuid4().hex[:12], agent, caller_class, _names(scopes, "scope"), audience,
                                      digest(legacy_token), self.now(), None, None, None, note or "imported legacy token"))

    def revoke(self, token_id):
        row = self._rows.get(token_id)
        if row is None or row.revoked_at is not None:
            return False
        self._put(ServiceToken(**{**row.__dict__, "revoked_at": self.now()}))
        return True

    def list(self, agent=None, audience=None):
        return [r for r in self._rows.values()
                if (agent is None or r.agent == agent) and (audience is None or r.audience == audience)]

    def touch(self, token_id):
        row = self._rows.get(token_id)
        if row is not None:
            self._put(ServiceToken(**{**row.__dict__, "last_used_at": self.now()}))


_COLUMNS = ("token_id, agent, caller_class, scopes, audience, secret_sha256, created_at, expires_at, "
            "revoked_at, last_used_at, note")


class DbTokenStore:
    """Tokens in a table shaped like ``service_tokens`` (migration 024 / sqlite 0002).

    ``connect`` opens a connection to the database that holds the table (default:
    the runtime's own); a host whose tokens live in its own database passes its
    connection factory. Times are the database's clock.
    """

    def __init__(self, connect: Optional[Callable[[], Any]] = None, table: str = "service_tokens"):
        if not _TABLE.match(table):
            raise ValueError(f"invalid table name {table!r}")
        if connect is None:
            from agentloom_runtime.db import connect as runtime_connect

            connect = runtime_connect
        self._connect, self._table = connect, table

    def _run(self, fn):
        conn = self._connect()
        try:
            return fn(conn)
        finally:
            conn.close()

    @staticmethod
    def _row(r: Any) -> ServiceToken:
        return ServiceToken(r["token_id"], r["agent"], r["caller_class"],
                            frozenset(s for s in (r["scopes"] or "").split(",") if s), r["audience"],
                            r["secret_sha256"], r["created_at"], r["expires_at"], r["revoked_at"],
                            r["last_used_at"], r["note"])

    def now(self) -> datetime:
        from agentloom_runtime.db import dialect

        def q(conn):
            return conn.execute(f"SELECT {dialect.now(dialect.of(conn))} AS t").fetchone()["t"]

        return _as_datetime(self._run(q))

    def get(self, token_id):
        r = self._run(lambda c: c.execute(f"SELECT {_COLUMNS} FROM {self._table} WHERE token_id = ?",
                                          [token_id]).fetchone())
        return self._row(r) if r else None

    def find(self, secret_sha256):
        r = self._run(lambda c: c.execute(f"SELECT {_COLUMNS} FROM {self._table} WHERE secret_sha256 = ?",
                                          [secret_sha256]).fetchone())
        return self._row(r) if r else None

    def _insert(self, token_id, agent, caller_class, scopes, audience, secret_sha256, expires_at, note):
        _names([caller_class], "caller class")
        _names([audience], "audience")
        scope_text = ",".join(sorted(_names(scopes, "scope")))
        now = self.now()

        def ins(conn):
            conn.execute(
                f"INSERT INTO {self._table} (token_id, agent, caller_class, scopes, audience, secret_sha256, "
                "created_at, expires_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [token_id, agent, caller_class, scope_text, audience, secret_sha256, now, expires_at, note])
            conn.commit()

        self._run(ins)
        return self.get(token_id)

    def issue(self, agent, caller_class, audience, scopes=(), expires_days=None, note=None):
        plaintext, token_id, secret_sha256 = new_token()
        expires = self.now() + timedelta(days=expires_days) if expires_days else None
        return plaintext, self._insert(token_id, agent, caller_class, scopes, audience, secret_sha256, expires, note)

    def import_legacy(self, agent, caller_class, audience, legacy_token, scopes=(), note=None):
        if not legacy_token or legacy_token.startswith(f"{TOKEN_PREFIX}_"):
            raise ValueError("a legacy token is a plaintext value that is not in the als_ format")
        existing = self.find(digest(legacy_token))
        if existing is not None:
            return existing
        return self._insert(uuid.uuid4().hex[:12], agent, caller_class, scopes, audience, digest(legacy_token),
                            None, note or "imported legacy token")

    def revoke(self, token_id):
        now = self.now()

        def upd(conn):
            cur = conn.execute(f"UPDATE {self._table} SET revoked_at = ? WHERE token_id = ? AND revoked_at IS NULL",
                               [now, token_id])
            conn.commit()
            return bool(getattr(cur, "rowcount", 0))

        return self._run(upd)

    def list(self, agent=None, audience=None):
        where, params = [], []
        if agent is not None:
            where.append("agent = ?")
            params.append(agent)
        if audience is not None:
            where.append("audience = ?")
            params.append(audience)
        sql = f"SELECT {_COLUMNS} FROM {self._table}" + (f" WHERE {' AND '.join(where)}" if where else "")
        return [self._row(r) for r in self._run(lambda c: c.execute(sql + " ORDER BY created_at DESC",
                                                                    params).fetchall())]

    def touch(self, token_id):
        now = self.now()

        def upd(conn):
            conn.execute(f"UPDATE {self._table} SET last_used_at = ? WHERE token_id = ?", [now, token_id])
            conn.commit()

        self._run(upd)


# --- audit -----------------------------------------------------------------------------------


class AuditSink(Protocol):
    def record(self, entry: dict) -> None: ...


class MemoryAuditSink:
    def __init__(self):
        self.entries: list[dict] = []

    def record(self, entry: dict) -> None:
        self.entries.append(dict(entry))


class DbAuditSink:
    """Decisions in a table shaped like ``service_audit``. A failed write never blocks a call."""

    _FIELDS = ("audience", "token_id", "agent", "caller_class", "tool", "effect", "decision", "reason", "mode")

    def __init__(self, connect: Optional[Callable[[], Any]] = None, table: str = "service_audit"):
        if not _TABLE.match(table):
            raise ValueError(f"invalid table name {table!r}")
        if connect is None:
            from agentloom_runtime.db import connect as runtime_connect

            connect = runtime_connect
        self._connect, self._table = connect, table

    def record(self, entry: dict) -> None:
        from agentloom_runtime.db import dialect

        try:
            conn = self._connect()
            try:
                values = [str(entry.get(f))[:512] if entry.get(f) is not None else None for f in self._FIELDS]
                conn.execute(
                    f"INSERT INTO {self._table} (audit_id, occurred_at, {', '.join(self._FIELDS)}) "
                    f"VALUES (?, {dialect.now(dialect.of(conn))}, {', '.join('?' for _ in self._FIELDS)})",
                    [uuid.uuid4().hex, *values])
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - the audit must not take the service down
            print(f"[service.auth] audit write failed: {exc}", file=sys.stderr)

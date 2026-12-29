"""One pair of tokens per computer: register with an emailed code, list, revoke.

Registering a name again replaces that computer's tokens, so the same step also renews access that is
about to end and recovers a lost ``.env``. The member and the team's contact are told about each new
computer. Tokens are returned once, to the caller that had the code, and only their hashes are stored.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Optional

from agentloom_runtime.service.auth import DbTokenStore as ServiceTokens
from agentloom_runtime.service.auth import Principal
from agentloom_runtime.session.tokens import DEVICE_ID_RE
from agentloom_runtime.session.tokens import DbTokenStore as SessionTokens
from agentloom_runtime.session.tokens import parse_device_id
from agentloom_runtime.teamserver.codes import SECONDS, CodeError, Codes, network_of
from agentloom_runtime.teamserver.config import Member, TeamConfig
from agentloom_runtime.teamserver.mail import Send

MEMBER_CLASS = "operator"
MEMBER_SCOPES = frozenset({"kg:read", "kg:sync", "messages"})
KIND = "device"
WARN_DAYS = 14


def _moment(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("T", " ")[:26])


class Devices:
    def __init__(self, config: Callable[[], TeamConfig], codes: Codes, send: Send, *,
                 service_tokens: Any = None, session_tokens: Any = None):
        self._config, self._codes, self._send = config, codes, send
        self._service = service_tokens or ServiceTokens()
        self._session = session_tokens or SessionTokens()

    # --- registering ---------------------------------------------------------------------------------

    def _named(self, name: str) -> Optional[Member]:
        config, wanted = self._config(), name.strip().lower()
        return next((m for m in config.members if m.id.lower() == wanted), None) or config.member_by_email(name)

    def start(self, name: str, device: str, address: str) -> dict[str, Any]:
        config, device = self._config(), (device or "").strip().lower()
        if not (name or "").strip():
            raise CodeError("say who you are: your member id or your email address")
        if not DEVICE_ID_RE.fullmatch(device):
            raise CodeError("device: a short name for this computer, lower-case letters, digits, '.', '_' and '-'")
        member = self._named(name)
        code_id, code = self._codes.start(KIND, name, device, network_of(address), known=member is not None)
        if member is not None:
            self._send(member.email, f"{config.name}: code {code} for a new computer",
                       f"Someone, probably you, is registering the computer \"{device}\" as {member.id} on "
                       f"{config.domain}.\n\n    {code}\n\nThe code works for {SECONDS // 60} minutes. It gives that "
                       "computer access to everything you can read, so give it only to the program that asked for it "
                       "on your own computer. If this was not you, ignore this message and tell "
                       f"{config.contact_member.name}.\n")
        return {"enroll_id": code_id, "expires_minutes": SECONDS // 60, "team": config.name,
                "message": f"If {name.strip()} is a member of {config.name}, a code is on its way to that person's "
                           "email address. Nothing after a few minutes? Check the spam folder and the spelling."}

    def finish(self, enroll_id: str, code: str) -> dict[str, Any]:
        config = self._config()
        name, device = self._codes.finish(KIND, enroll_id, code)
        member = self._named(name)
        if member is None:
            raise CodeError("this code is wrong, used or expired; ask for a new one")
        note = f"device:{device}"
        old = [t for t in self._live(member.id) if t["device"] == device]
        session_text, session_row = self._session.issue(member.id, note=note, expires_days=config.device_days)
        try:
            text, row = self._service.issue(member.id, MEMBER_CLASS, config.id, MEMBER_SCOPES,
                                            expires_days=config.device_days, note=note)
        except Exception:
            self._session.revoke(session_row.token_id)
            raise
        self._revoke(old)
        what = "registered again" if old else "registered"
        for person in {config.contact_member, member}:
            self._send(person.email, f"{config.name}: computer \"{device}\" {what} for {member.id}",
                       f"The computer \"{device}\" was {what} for {member.name} ({member.id}).\n\nIf this is not "
                       f"expected, {member.name} can stop it under Computers on {config.url}, or the administrator "
                       f"with: agentloom-team-server member revoke {member.id} {device}\n")
        return {"agent_id": member.id, "device": device, "expires_days": config.device_days, "team": config.id,
                "session_url": f"{config.url}/session", "session_token": session_text,
                "session_token_id": session_row.token_id,
                "mcp_url": f"{config.url}/mcp", "mcp_token": text, "mcp_token_id": row.token_id}

    # --- what is registered ------------------------------------------------------------------------------

    def _live(self, member_id: Optional[str] = None) -> list[dict[str, Any]]:
        now, out = self._service.now(), []
        for service, rows, who in (("mcp", self._service.list(member_id), "agent"),
                                   ("session", self._session.list(member_id), "agent_id")):
            for t in rows:
                expires = _moment(t.expires_at)
                if t.revoked_at is None and (expires is None or expires > now):
                    out.append({"service": service, "token_id": t.token_id, "member": getattr(t, who),
                                "device": parse_device_id(t.note) or "", "created_at": _moment(t.created_at),
                                "last_used_at": _moment(t.last_used_at), "expires_at": expires})
        return out

    def _revoke(self, tokens: Iterable[dict[str, Any]]) -> int:
        return sum(bool((self._service if t["service"] == "mcp" else self._session).revoke(t["token_id"]))
                   for t in tokens)

    def of(self, member_id: str) -> list[dict[str, Any]]:
        """The member's computers, each with the latest use of either token."""
        found: dict[str, dict[str, Any]] = {}
        for t in self._live(member_id):
            one = found.setdefault(t["device"], {"device": t["device"], "registered_at": t["created_at"],
                                                 "last_used_at": None, "expires_at": t["expires_at"], "token_ids": []})
            one["token_ids"].append(t["token_id"])
            one["last_used_at"] = max((x for x in (one["last_used_at"], t["last_used_at"]) if x), default=None)
            one["expires_at"] = min((x for x in (one["expires_at"], t["expires_at"]) if x), default=None)
        return sorted(found.values(), key=lambda d: d["device"])

    def list(self, principal: Principal) -> dict[str, Any]:
        text = lambda v: str(v)[:16] if v else None  # noqa: E731
        return {"agent_id": principal.agent, "devices": [
            {"device": d["device"], "this_computer": principal.token_id in d["token_ids"],
             "registered_at": text(d["registered_at"]), "last_used_at": text(d["last_used_at"]),
             "expires_at": text(d["expires_at"])} for d in self.of(str(principal.agent))]}

    def revoke(self, member_id: str, device: Optional[str] = None) -> int:
        """End one computer's access, or with no name every computer's. Returns how many tokens ended."""
        return self._revoke(t for t in self._live(member_id) if device is None or t["device"] == device)

    def strangers(self) -> dict[str, int]:
        """Live tokens of people who are not in the settings file."""
        known, out = {m.id for m in self._config().members}, {}
        for t in self._live():
            if t["member"] not in known:
                out[t["member"]] = out.get(t["member"], 0) + 1
        return out

    def notices(self, principal: Principal) -> list[str]:
        """What the person at this computer should know before it becomes a problem."""
        now = self._service.now()
        for d in self.of(str(principal.agent)):
            if principal.token_id in d["token_ids"] and d["expires_at"] and d["expires_at"] - now < timedelta(days=WARN_DAYS):
                return [f"This computer's access ends on {str(d['expires_at'])[:10]}. To renew it, register it again: "
                        f"python3 scripts/enroll_device.py --device {d['device']}  (Windows: py -3 ...)"]
        return []

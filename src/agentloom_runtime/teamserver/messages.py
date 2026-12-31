"""Messages between members: send, reply, list, and what is new to whom.

"New" does not depend on a thread's status: an answer often closes its thread, and a list of open threads
would hide it. A message or reply by someone else is new until its reader marks it seen, and the marks are
on the server, so every computer of one person agrees. No model is involved.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, Optional

from agentloom_runtime.db import dialect
from agentloom_runtime.kg.team import find_secrets
from agentloom_runtime.memory import core_mutations as store
from agentloom_runtime.service.auth import Principal
from agentloom_runtime.service.policy import Tool
from agentloom_runtime.teamserver.config import Member, TeamConfig

READS = "message_reads"
STATUSES = ("open", "in_progress", "resolved", "closed")
FINISHED = ("resolved", "closed")
MAX_NEW = 50        # threads with their text in one answer; the counts always cover everything
MAX_BODY = 20_000
SCOPE = frozenset({"messages"})


def directory(config: TeamConfig) -> list[dict[str, Any]]:
    return [{"agent_id": m.id, "manager_name": m.name, "email": m.email} for m in config.members]


def find_member(config: TeamConfig, wanted: str) -> Member:
    """A member by id, else by email, else by name; part of one is enough when it fits one person."""
    needle = (wanted or "").strip().lower()
    for fits in (lambda m: m.id.lower() == needle, lambda m: m.email.lower() == needle, lambda m: m.name.lower() == needle,
                 lambda m: any(needle in v.lower() for v in (m.id, m.email, m.name))):
        hits = [m for m in config.members if fits(m)] if needle else []
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise ValueError(f"{wanted!r} fits {', '.join(m.id for m in hits)}")
    raise ValueError(f"{wanted!r} is not in the team: {', '.join(m.id for m in config.members)}")


def _clean(text: Any, what: str, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) > limit:
        raise ValueError(f"the {what} is longer than {limit} characters")
    found = find_secrets(value)
    if found:
        raise ValueError(f"the {what} looks like it holds a credential ({', '.join(found)}); take it out first")
    return value


def _event(args: dict[str, Any]) -> str:
    """The caller's id for this write: repeating it after a lost answer does not write twice."""
    given = str(args.get("idempotency_key") or "").strip()
    return str(uuid.UUID(given)) if given else str(uuid.uuid4())


class Messages:
    def __init__(self, config: Callable[[], TeamConfig], connect: Callable[[], Any],
                 notices: Callable[[Principal], list[str]] = lambda p: [], now: Callable[[], float] = time.time):
        self._config, self._connect, self._notices, self._now = config, connect, notices, now

    def _rows(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    # --- writing -----------------------------------------------------------------------------------------

    def send(self, args: dict[str, Any], principal: Principal) -> dict[str, Any]:
        me, to = str(principal.agent), find_member(self._config(), str(args.get("to") or ""))
        body = _clean(args.get("body"), "body", MAX_BODY)
        if not body:
            raise ValueError("body is required")
        title = _clean(args.get("title"), "title", 200) or body.splitlines()[0][:80]
        context = {"sender_agent": me, "recipient_agent": to.id}
        if args.get("email_message_id"):
            context["email_message_id"] = str(args["email_message_id"])[:512]
        event = _event(args)
        out = store.send_message(
            self._connect, actor=me, event_id=event, recipient=to.id, title=title, body=body, context=context,
            category=str(args.get("category") or "team_message")[:100],
            severity=str(args.get("severity") or "normal")[:32])
        return {"ok": True, "message_id": out["message_id"], "idempotency_key": event, "from_agent": me,
                "to_agent": to.id, "to_name": to.name, "title": title, "status": "open"}

    def reply(self, args: dict[str, Any], principal: Principal) -> dict[str, Any]:
        body = _clean(args.get("body"), "reply", MAX_BODY)
        event = _event(args)
        out = store.reply_message(self._connect, actor=str(principal.agent), event_id=event, body=body,
                                  message_id=str(args.get("message_id") or ""),
                                  status=str(args.get("status") or "").strip().lower() or None)
        return dict(out, ok=True, author=principal.agent, idempotency_key=event)

    # --- reading -----------------------------------------------------------------------------------------

    def _threads(self, me: str) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, int]]:
        threads = self._rows("SELECT id, reporter, recipient, title, description, status, created_at, updated_at "
                             "FROM messages WHERE recipient = ? OR reporter = ? ORDER BY created_at, id", [me, me])
        replies: dict[str, list[dict[str, Any]]] = {}
        for r in self._rows("SELECT r.id, r.message_id, r.author, r.note, r.created_at FROM message_replies r "
                            "JOIN messages m ON m.id = r.message_id WHERE (m.recipient = ? OR m.reporter = ?) "
                            "AND COALESCE(r.draft, 0) = 0 ORDER BY r.id", [me, me]):
            replies.setdefault(r["message_id"], []).append(r)
        seen = {r["message_id"]: int(r["last_reply_id"]) for r in self._rows(
            f"SELECT message_id, last_reply_id FROM {READS} WHERE agent_id = ?", [me])}
        return threads, replies, seen

    @staticmethod
    def _new(me: str, m: dict[str, Any], replies: list[dict[str, Any]], seen: dict[str, int]) -> tuple[bool, list]:
        return (m["reporter"] != me and m["id"] not in seen,
                [r for r in replies if r["author"] != me and int(r["id"]) > seen.get(m["id"], 0)])

    def check(self, principal: Principal) -> dict[str, Any]:
        """Everything new, in any status, and who is waiting for whom."""
        me = str(principal.agent)
        threads, replies, seen = self._threads(me)
        new, on_me, on_them, by_status = [], [], [], {}
        new_messages = new_replies = 0
        for m in threads:
            mine = replies.get(m["id"], [])
            head = {"message_id": m["id"], "with": m["reporter"] if m["reporter"] != me else m["recipient"],
                    "title": m["title"], "status": m["status"], "sent_by_me": m["reporter"] == me,
                    "created_at": str(m["created_at"] or "")[:19]}
            by_status[m["status"]] = by_status.get(m["status"], 0) + 1
            fresh, answers = self._new(me, m, mine, seen)
            new_messages, new_replies = new_messages + fresh, new_replies + len(answers)
            if fresh or answers:
                new.append(dict(head, body=m["description"] if fresh else None,
                                replies=[{"reply_id": int(r["id"]), "author": r["author"], "body": r["note"],
                                          "created_at": str(r["created_at"] or "")[:19]} for r in answers],
                                # what this answer shows: a reply that arrives later stays new
                                seen_key=f"{m['id']}:{max((int(r['id']) for r in mine), default=0)}"))
            if m["status"] not in FINISHED:
                last = mine[-1]["author"] if mine else m["reporter"]
                (on_them if last == me else on_me).append(
                    dict(head, last_at=str((mine[-1] if mine else m)["created_at"] or "")[:19]))
        return {"agent": me, "new": new[:MAX_NEW], "new_not_shown": max(0, len(new) - MAX_NEW),
                "waiting_on_me": on_me, "waiting_on_them": on_them, "notices": self._notices(principal),
                "counts": {"new_messages": new_messages, "new_replies": new_replies, "threads": len(threads),
                           "by_status": by_status}}

    def mark_seen(self, args: dict[str, Any], principal: Principal) -> dict[str, Any]:
        """Mark what ``check`` returned, up to the reply it showed. A mark never moves back."""
        me, pairs = str(principal.agent), []
        for key in args.get("seen_keys") or []:
            mid, _, reply = str(key).rpartition(":")
            if not mid or not reply.isdigit():
                raise ValueError("seen_keys come from messages/check, as <message_id>:<reply_id>")
            pairs.append((mid, int(reply)))
        if not pairs:
            raise ValueError("seen_keys is required")
        conn = self._connect()
        try:
            d = dialect.of(conn)
            biggest = dialect.greatest(d, f"{READS}.last_reply_id", dialect.incoming(d, "last_reply_id"))
            upsert = dialect.upsert(d, ["agent_id", "message_id"],
                                    {"last_reply_id": biggest, "seen_at": dialect.incoming(d, "seen_at")})
            for mid, reply in pairs:
                row = conn.execute("SELECT reporter, recipient FROM messages WHERE id = ?", [mid]).fetchone()
                if not row or me not in (row["reporter"], row["recipient"]):
                    raise PermissionError("not a message of yours")
                conn.execute(f"INSERT INTO {READS} (agent_id, message_id, last_reply_id, seen_at) VALUES (?, ?, ?, ?) "
                             + upsert, [me, mid, reply, int(self._now())])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        return {"marked": len(pairs)}

    def thread(self, me: str, message_id: str) -> Optional[dict[str, Any]]:
        """One thread in full, or None when it is not the reader's."""
        rows = self._rows("SELECT id, reporter, recipient, title, description, status, created_at FROM messages "
                          "WHERE id = ? AND (recipient = ? OR reporter = ?)", [message_id, me, me])
        if not rows:
            return None
        replies = self._rows("SELECT id, author, note, created_at FROM message_replies WHERE message_id = ? "
                             "AND COALESCE(draft, 0) = 0 ORDER BY id", [message_id])
        return dict(rows[0], replies=replies)

    def inbox(self, args: dict[str, Any], principal: Principal) -> dict[str, Any]:
        me, box = str(principal.agent), str(args.get("box") or "inbox").strip().lower()
        wanted = str(args.get("status", "open") or "all").strip().lower()
        if box not in ("inbox", "sent", "all"):
            raise ValueError("box must be one of: inbox, sent, all")
        if wanted not in ("all", *STATUSES):
            raise ValueError(f"status must be one of: all, {', '.join(STATUSES)}")
        limit = max(1, min(int(args.get("limit") or 20), 100))
        where, params = {"inbox": ("recipient = ?", [me]), "sent": ("reporter = ?", [me]),
                         "all": ("(recipient = ? OR reporter = ?)", [me, me])}[box]
        by_status = {r["status"]: int(r["n"]) for r in self._rows(
            f"SELECT status, COUNT(*) AS n FROM messages WHERE {where} GROUP BY status", params)}
        only, extra = ("", []) if wanted == "all" else (" AND status = ?", [wanted])
        rows = self._rows("SELECT id, reporter, recipient, title, description, category, severity, status, context, "
                          f"created_at, updated_at FROM messages WHERE {where}{only} "
                          "ORDER BY updated_at DESC, created_at DESC LIMIT ?", [*params, *extra, limit])
        items = []
        for m in rows:
            full = self.thread(me, m["id"]) or {"replies": []}
            context = m["context"]
            items.append({"message_id": m["id"], "from_agent": m["reporter"], "to_agent": m["recipient"],
                          "title": m["title"], "body": m["description"], "category": m["category"],
                          "severity": m["severity"], "status": m["status"],
                          "context": json.loads(context) if isinstance(context, str) else context,
                          "created_at": str(m["created_at"] or ""), "updated_at": str(m["updated_at"] or ""),
                          "replies": [{"reply_id": int(r["id"]), "author": r["author"], "body": r["note"],
                                       "created_at": str(r["created_at"] or "")} for r in full["replies"]]})
        matching = sum(n for s, n in by_status.items() if wanted in ("all", s))
        return {"agent": me, "box": box, "status": wanted, "count": len(items), "messages": items,
                # what this list leaves out, so it cannot pass for "no messages"
                "not_shown": {"over_limit": matching - len(items),
                              "other_status": {s: n for s, n in by_status.items() if wanted not in ("all", s)}}}

    # --- tools --------------------------------------------------------------------------------------------

    def tools(self) -> list[Tool]:
        def schema(required: tuple[str, ...] = (), **props: Any) -> dict[str, Any]:
            return {"type": "object", "additionalProperties": False, "required": list(required), "properties": props}

        text = {"type": "string"}
        key = {"type": "string", "description": "a UUID; repeat it when trying the same write again"}
        status = {"type": "string", "enum": list(STATUSES)}
        return [
            Tool("directory/list", lambda a, p: {"caller": p.agent, "count": len(self._config().members),
                                                 "directory": directory(self._config())},
                 "read", per_person=True, scopes=SCOPE, input_schema=schema(),
                 description="The members of the team: id, name, email."),
            Tool("messages/check", lambda a, p: self.check(p), "read", per_person=True, scopes=SCOPE,
                 input_schema=schema(),
                 description="Everything new for you: messages and replies you have not marked seen, in any status (an "
                             "answer that closed its thread included), and threads waiting for you or for them. Use "
                             "this, not messages/inbox, to answer 'any messages?'."),
            Tool("messages/mark_seen", self.mark_seen, "write", per_person=True, scopes=SCOPE,
                 input_schema=schema(("seen_keys",), seen_keys={"type": "array", "items": text}),
                 description="Mark threads seen, after the person was told about them. Pass the seen_key values "
                             "messages/check returned."),
            Tool("messages/inbox", self.inbox, "read", per_person=True, scopes=SCOPE,
                 input_schema=schema(box={"type": "string", "enum": ["inbox", "sent", "all"]},
                                     status={"type": "string", "enum": ["all", *STATUSES]}, limit={"type": "integer"}),
                 description="One box, one status (default open), with replies."),
            Tool("messages/send", self.send, "write", per_person=True, scopes=SCOPE,
                 input_schema=schema(("to", "body"), to=text, title=text, body=text, category=text, severity=text,
                                     email_message_id=text, idempotency_key=key),
                 description="Write to a teammate's agent inbox only; the teammate gets no email. Use the command "
                             "`agentloom-team notify`, which does both. The sender is always you."),
            Tool("messages/reply", self.reply, "write", per_person=True, scopes=SCOPE,
                 input_schema=schema(("message_id", "body"), message_id=text, body=text, status=status,
                                     idempotency_key=key),
                 description="Reply in a thread you are part of; status can also close it. The teammate gets no "
                             "email: use the command `agentloom-team reply`, which does both."),
        ]

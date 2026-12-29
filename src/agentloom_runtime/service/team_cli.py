"""``agentloom-team``: a person's messages and shares on their team's server, from any instance.

    agentloom-team check                              everything new, in any status, and who waits on whom
    agentloom-team seen KEY...                        mark what check showed, after the person was told
    agentloom-team inbox [--box B] [--status S]       one box, one status
    agentloom-team directory                          the team
    agentloom-team send|reply ...                     a teammate's agent inbox
    agentloom-team notify --to NAME --title T --body B   email to the person, then the same text to their agent

    agentloom-team share list                         your groups, what you share, what is shared with you
    agentloom-team share give ID... --to company | person:<id> | "group:<name>" [--days N] [--yes]
    agentloom-team share take ID... --from AUDIENCE   |  share private ID...
    agentloom-team share group-create NAME --with ID...  |  group-members NAME [--add] [--remove] [--yes]
    agentloom-team share group-archive NAME           |  share log
    agentloom-team share domain ID... --to DOMAIN [--yes]   on servers that classify an owner's items

A share is shown first and written only with ``--yes``. The address and token (``AGENTLOOM_MCP_URL``,
``AGENTLOOM_MCP_TOKEN``) and the mail account (``EMAIL_ACCOUNT``, ``EMAIL_APP_PASSWORD``, ``SMTP_SERVER``,
``SMTP_PORT``) come from the environment, then the instance's ``.env``; they are never printed. The server must offer
the tools these commands call (``messages/*`` and ``directory/list``, ``space/*``); no model is involved.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.error
import urllib.request
import uuid
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, Optional, Sequence

from agentloom_runtime.console import PYTHON, use_utf8

_TOKEN = re.compile(r"\bals_[A-Za-z0-9_-]{8,}\b")
MAIL_KEYS = ("EMAIL_ACCOUNT", "EMAIL_APP_PASSWORD", "SMTP_SERVER", "SMTP_PORT")


# --- settings ---------------------------------------------------------------------------------------

def find_root(explicit: Optional[str] = None) -> Path:
    """The instance: ``--root``, ``$AGENTLOOM_ROOT``, or the nearest folder above with a manifest."""
    chosen = explicit or os.environ.get("AGENTLOOM_ROOT")
    if chosen:
        return Path(chosen).resolve()
    here = Path.cwd().resolve()
    return next((p for p in (here, *here.parents) if (p / ".agentloom" / "instance.json").is_file()), here)


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][\w.-]*)\s*=\s*(.*?)\s*$", line)
            if m:
                out[m.group(1)] = m.group(2).strip("\"'")
    return out


class NoSuchTool(SystemExit):
    """The server does not offer this tool: it was set up without messages, or without sharing."""


class Client:
    def __init__(self, root: Path):
        self.root = root
        self.file = read_env(Path(os.environ.get("AGENTLOOM_ENV_FILE") or root / ".env"))

    def setting(self, name: str, default: str = "") -> str:
        return (os.environ.get(name) or self.file.get(name) or default).strip()

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One tool call. A write carries an id, so repeating it after a lost answer does not send it twice."""
        arguments = dict(arguments)
        hint = ""
        if tool in ("messages/send", "messages/reply"):
            linked = arguments.get("email_message_id")
            event = arguments.get("idempotency_key") or (
                str(uuid.uuid5(uuid.NAMESPACE_URL, "team-email:" + linked)) if linked else str(uuid.uuid4()))
            arguments["idempotency_key"] = str(uuid.UUID(event))
            hint = f"; to try again, add --idempotency-key {arguments['idempotency_key']}"
        url, token = self.setting("AGENTLOOM_MCP_URL").rstrip("/"), self.setting("AGENTLOOM_MCP_TOKEN")
        if not url or not token:
            raise SystemExit(f"error: AGENTLOOM_MCP_URL or AGENTLOOM_MCP_TOKEN is not set (looked in {self.root}/.env)")
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        request = urllib.request.Request(
            url if url.endswith("/mcp") else url + "/mcp", data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json", "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                rpc = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise SystemExit("error: this computer's access is wrong, stopped or over (HTTP 401). On a team server, "
                                 f"register it again: {PYTHON} scripts/enroll_device.py --device <a short name>{hint}") from None
            if exc.code >= 500:  # it is restarting, stopped, or without its database
                raise SystemExit(f"error: the server is not working right now (HTTP {exc.code}). "
                                 f"Try again in a few minutes{hint}") from None
            raise SystemExit(f"error: HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}{hint}") from None
        except json.JSONDecodeError:
            raise SystemExit(f"error: the server's answer cannot be read{hint}") from None
        except OSError as exc:
            why = str(getattr(exc, "reason", None) or exc) or type(exc).__name__
            raise SystemExit(f"error: could not reach the server: {why}{hint}") from None
        if "error" in rpc:
            if "unknown tool" in str((rpc["error"] or {}).get("message", "")).lower():
                raise NoSuchTool(f"error: this server has no {tool}{hint}")
            raise SystemExit(f"error: {rpc['error']}{hint}")
        result = rpc.get("result") or {}
        text = ((result.get("content") or [{}])[0]).get("text", "")
        if result.get("isError"):
            raise SystemExit(f"error: {text or 'the call failed'}{hint}")
        try:
            value = json.loads(text) if text else {}
        except json.JSONDecodeError:
            raise SystemExit(f"error: the server's answer cannot be read{hint}") from None
        if hint and not (isinstance(value, dict) and value.get("ok") and value.get("message_id")):
            raise SystemExit(f"error: the server did not confirm the write{hint}")
        return value

    def share(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        out = self.call(tool, arguments)
        if not out.get("success"):
            raise SystemExit(f"refused: {out.get('error') or out}")
        return out

    # --- mail ---------------------------------------------------------------------------------------

    def mail_account(self) -> dict[str, str]:
        extra = read_env(Path(os.environ["EMAIL_ENV_FILE"])) if os.environ.get("EMAIL_ENV_FILE") else {}
        got = {k: extra.get(k) or self.setting(k) for k in MAIL_KEYS}
        if not got["EMAIL_ACCOUNT"] or not got["EMAIL_APP_PASSWORD"]:
            raise SystemExit("error: EMAIL_ACCOUNT or EMAIL_APP_PASSWORD is not set; `send` reaches the agent inbox only")
        got["SMTP_SERVER"] = got["SMTP_SERVER"] or "smtp.gmail.com"
        got["SMTP_PORT"] = got["SMTP_PORT"] or "587"
        return got

    def send_mail(self, to: str, subject: str, body: str) -> str:
        """Returns the Message-ID, after the mail server took the message for this recipient."""
        account = self.mail_account()
        sender = account["EMAIL_ACCOUNT"]
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"], msg["Date"] = sender, to, subject, formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
        msg.set_content(body)
        with smtplib.SMTP(account["SMTP_SERVER"], int(account["SMTP_PORT"]), timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(sender, account["EMAIL_APP_PASSWORD"])
            refused = smtp.send_message(msg)
        if refused:
            raise SystemExit(f"error: the mail server refused {', '.join(refused)}")
        return str(msg["Message-ID"])


# --- messages -----------------------------------------------------------------------------------------

def no_token(*texts: Optional[str]) -> None:
    if any(t and _TOKEN.search(t) for t in texts):
        raise SystemExit("error: refusing to send text that contains an access token")


def find_person(entries: list[dict[str, Any]], wanted: str) -> dict[str, Any]:
    keys = ("agent_id", "username", "email", "agent_name", "manager_name")
    needle = wanted.strip().lower()
    for test in (lambda v: v == needle, lambda v: needle in v):
        hits = [e for e in entries if any(test(str(e.get(k) or "").lower()) for k in keys)] if needle else []
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise SystemExit(f"error: {wanted!r} fits {', '.join(h['agent_id'] for h in hits)}")
    raise SystemExit(f"error: {wanted!r} is not in the team: {', '.join(e['agent_id'] for e in entries)}")


def notify(client: Client, a: argparse.Namespace) -> dict[str, Any]:
    body = a.body.strip()
    if not body:
        raise SystemExit("error: --body is empty")
    title = a.title.strip() or body.splitlines()[0][:80]
    no_token(title, body)
    person = find_person(client.call("directory/list", {}).get("directory") or [], a.to)
    agent, address = str(person["agent_id"]), str(person.get("email") or "").strip()
    if not address:
        raise SystemExit(f"error: {agent} has no email address in the directory")
    if a.dry_run:
        return {"dry_run": True, "to_agent": agent, "to_email": address, "title": title,
                "from": client.mail_account()["EMAIL_ACCOUNT"]}
    mail_id = client.send_mail(address, title, body)
    try:
        inbox = client.call("messages/send", {"to": agent, "title": title, "body": body, "category": a.category,
                                              "severity": a.severity, "email_message_id": mail_id})
    except SystemExit as exc:
        print(f"HALF DONE: the email went out ({mail_id}); the agent inbox did not get it ({exc}).\n"
              f"Do not send the email again. Finish with:\n  agentloom-team send --to {agent} --title {json.dumps(title)} "
              f"--body <the same text> --email-message-id {json.dumps(mail_id)}", file=sys.stderr)
        raise SystemExit(2) from None
    return {"ok": True, "to_agent": agent, "to_email": address, "title": title, "email_message_id": mail_id,
            "message_id": inbox["message_id"]}


def show_check(d: dict[str, Any]) -> None:
    c = d["counts"]
    print(f"=== {d['agent']}: {c['new_messages']} new message(s), {c['new_replies']} new repl(ies); "
          f"{len(d['waiting_on_me'])} waiting on you, {len(d['waiting_on_them'])} waiting on them ===")
    print(f"    checked all {c['threads']} threads in every status: {c['by_status']}")
    for notice in d.get("notices") or []:
        print(f"\n!!! {notice}")
    for t in d["new"]:
        print(f"\n[NEW] {t['with']} | {t['title']} | status={t['status']} | "
              f"{'your message' if t['sent_by_me'] else 'their message'} of {t['created_at']}")
        if t.get("body"):
            print(f"  Message: {t['body']}")
        for r in t["replies"]:
            print(f"  Reply by {r['author']} @ {r['created_at']}: {r['body']}")
    if d.get("new_not_shown"):
        print(f"\n!!! {d['new_not_shown']} more new thread(s) not shown: mark these seen, then check again")
    for key, label in (("waiting_on_me", "WAITING ON YOU"), ("waiting_on_them", "WAITING ON THEM")):
        for t in d[key]:
            print(f"\n[{label}] {t['with']} | {t['title']} | {t['message_id']} | last activity {t['last_at']}")
    if d["waiting_on_me"]:
        print("\nTo answer:  agentloom-team reply MESSAGE_ID --body \"...\"\n"
              "To end it, when nothing is left to do, add:  --status resolved")
    if d["new"]:
        print("\nAfter the person has been told about the items above:\n  agentloom-team seen "
              + " ".join(t["seen_key"] for t in d["new"]))


def show_inbox(d: dict[str, Any]) -> None:
    messages = d.get("messages") or []
    print(f"=== {d.get('agent')} {d.get('box')} (status={d.get('status')}, count={len(messages)}) ===")
    left = d.get("not_shown") or {}
    if left.get("over_limit") or left.get("other_status"):
        print(f"  NOT SHOWN: {left.get('over_limit', 0)} over the limit; other statuses {left.get('other_status', {})}. "
              "For what is new, run: agentloom-team check")
    if not messages:
        print("  (none in this box with this status)")
    for m in messages:
        print(f"\n[{m.get('message_id')}] ({m.get('status')}) {m.get('from_agent')} -> {m.get('to_agent')}  "
              f"@ {m.get('created_at')}\n  Title: {m.get('title')}\n  Body : {m.get('body')}")
        for r in m.get("replies") or []:
            print(f"    -> reply #{r.get('reply_id')} by {r.get('author')} @ {r.get('created_at')}: {r.get('body')}")


def run_messages(client: Client, a: argparse.Namespace) -> tuple[dict[str, Any], Any]:
    """``(the answer, how to show it)``."""
    if a.cmd == "check":
        try:
            return client.call("messages/check", {}), show_check
        except NoSuchTool:  # not a problem: agents run this at the start of every session
            return {"messages": False}, lambda d: print("This server has no messages; there is nothing to check.")
    if a.cmd == "seen":
        return client.call("messages/mark_seen", {"seen_keys": a.seen_keys}), lambda d: print(f"marked {d['marked']} thread(s) seen")
    if a.cmd == "directory":
        return client.call("directory/list", {}), lambda d: [
            print(f"  {e.get('agent_id'):<18} {e.get('manager_name') or '':<26} {e.get('email') or ''}") for e in d["directory"]]
    if a.cmd == "inbox":
        return client.call("messages/inbox", {"box": a.box, "status": a.status, "limit": a.limit}), show_inbox
    if a.cmd == "notify":
        return notify(client, a), lambda d: print(
            f"[DRY RUN] would write to {d['to_email']} from {d['from']}, then to {d['to_agent']}: {d['title']}"
            if d.get("dry_run") else
            f"both delivered to {d['to_agent']}: {d['title']}\n  email  {d['email_message_id']}\n  inbox  {d['message_id']}")
    no_token(getattr(a, "title", ""), a.body)
    if a.cmd == "send":
        args = {"to": a.to, "body": a.body, "category": a.category, "severity": a.severity, "title": a.title,
                "email_message_id": a.email_message_id, "idempotency_key": a.idempotency_key}
        return client.call("messages/send", {k: v for k, v in args.items() if v}), lambda d: print(
            f"sent [{d['message_id']}] to {d.get('to_agent')}: {d.get('title')}")
    args = {"message_id": a.message_id, "body": a.body, "status": a.status, "idempotency_key": a.idempotency_key}
    return client.call("messages/reply", {k: v for k, v in args.items() if v}), lambda d: print(
        f"replied #{d.get('reply_id')} on [{d['message_id']}] (status={d.get('status')})")


# --- shares ---------------------------------------------------------------------------------------------

def show_shares(d: dict[str, Any]) -> None:
    print("GROUPS")
    for s in d["spaces"] or []:
        print(f"  {s['name']}  ({s['space_id']}, made by {s['created_by']}): {', '.join(s['members'])}")
    print("I SHARE (everything else of mine is private)")
    for x in d["shared_by_me"]:
        print(f"  {x['item_id']} -> {x['audience']}" + (f" until {x['expires_at']}" if x["expires_at"] else ""))
    print("SHARED WITH ME")
    for x in d["shared_with_me"]:
        print(f"  {x['owner']}: {x['item_id']} ({', '.join(x['audience'])})")


def run_share(client: Client, a: argparse.Namespace) -> tuple[dict[str, Any], Any]:
    kind = "plan_doc" if getattr(a, "plan", False) else "kg_node"

    def show_items(d: dict[str, Any], done: str, not_yet: str) -> None:
        for item in d["items"]:
            print(f"  {item['item_id']}  {item['title'] or ''}")
        print(not_yet if d["preview"] else done)

    if a.what == "list":
        return client.share("space/list", {}), show_shares
    if a.what == "log":
        return client.share("space/audit", {}), lambda d: [
            print(f"{e['at']}  {e['outcome']:8} {e['action']:9} {e['target']}") for e in d["entries"]]
    if a.what == "give":
        args = {"items": a.items, "kind": kind, "audience": a.to, "confirm": a.yes, "expires_days": a.days, "note": a.note}
        return client.share("space/assign", {k: v for k, v in args.items() if v is not None}), lambda d: show_items(
            d, f"shared with {', '.join(d['readers'])}",
            f"readers: {', '.join(d['readers'])}" + (f"; until {d['expires_at']}" if d["expires_at"] else "")
            + "\nNOT SHARED YET. Show this to the person; when they agree, run it again with --yes.")
    if a.what in ("take", "private"):
        args = {"items": a.items, "kind": kind, "audience": "private"}
        if a.what == "take":
            args.update(audience=a.source, remove=True)
        return client.share("space/assign", args), lambda d: print(f"taken back: {d['removed']} audience(s)")
    if a.what == "domain":
        return client.share("space/domain", {"items": a.items, "kind": kind, "domain": a.to, "confirm": a.yes}), (
            lambda d: show_items(d, f"domain {d['domain']} set: " + ("can be shared, still private" if d["shareable"] else "never shared"),
                                 "NOT SET YET. When the person agrees, run it again with --yes."))
    if a.what == "group-create":
        out = client.share("space/create", {"name": a.name, "members": a.members})
    elif a.what == "group-members":
        out = client.share("space/members", {"space": a.name, "add": a.add, "remove": a.remove, "confirm": a.yes})
        if out["preview"]:
            return out, lambda d: print(
                f"{', '.join(d['joining'])} would read: {', '.join(d['new_members_will_read']) or '(nothing yet)'}\n"
                "NOT ADDED YET. When the person agrees, run it again with --yes.")
    else:
        return client.share("space/archive", {"space": a.name}), lambda d: print(f"{d['name']} archived")
    return out, lambda d: print(f"{d['name']} ({d['space_id']}): {', '.join(d['members'])}")


# --- command line ------------------------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="agentloom-team", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="instance root (default: the nearest folder with .agentloom/instance.json)")
    ap.add_argument("--json", action="store_true", dest="as_json", help="print the server's answer as JSON")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("directory")
    sub.add_parser("seen").add_argument("seen_keys", nargs="+")
    p = sub.add_parser("inbox")
    p.add_argument("--box", choices=("inbox", "sent", "all"), default="inbox")
    p.add_argument("--status", default="open", help="open, resolved, in_progress, closed, or all")
    p.add_argument("--limit", type=int, default=20)
    for name in ("send", "notify"):
        p = sub.add_parser(name)
        p.add_argument("--to", required=True, help="name, username, email or agent id")
        p.add_argument("--title", default="")
        p.add_argument("--body", required=True)
        p.add_argument("--category", default="team_message")
        p.add_argument("--severity", default="normal")
        if name == "send":
            p.add_argument("--email-message-id", default="")
            p.add_argument("--idempotency-key", help="from an earlier attempt whose answer was lost")
        else:
            p.add_argument("--dry-run", action="store_true", help="check the recipient and the mail account, send nothing")
    p = sub.add_parser("reply")
    p.add_argument("message_id")
    p.add_argument("--body", required=True)
    p.add_argument("--status", choices=("", "open", "in_progress", "resolved", "closed"), default="")
    p.add_argument("--idempotency-key", help="from an earlier attempt whose answer was lost")

    share = sub.add_parser("share").add_subparsers(dest="what", required=True)
    share.add_parser("list")
    share.add_parser("log")
    for name in ("give", "take", "private", "domain"):
        p = share.add_parser(name)
        p.add_argument("items", nargs="+")
        p.add_argument("--plan", action="store_true", help="the ids are paths of plan documents")
        if name in ("give", "domain"):
            p.add_argument("--to", required=True)
            p.add_argument("--yes", action="store_true", help="write it, after the person has agreed")
        if name == "give":
            p.add_argument("--days", type=int, help="end the share after this many days")
            p.add_argument("--note")
        if name == "take":
            p.add_argument("--from", required=True, dest="source")
    p = share.add_parser("group-create")
    p.add_argument("name")
    p.add_argument("--with", nargs="*", default=[], dest="members")
    p = share.add_parser("group-members")
    p.add_argument("name")
    p.add_argument("--add", nargs="*", default=[])
    p.add_argument("--remove", nargs="*", default=[])
    p.add_argument("--yes", action="store_true")
    share.add_parser("group-archive").add_argument("name")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    use_utf8()
    a = parser().parse_args(argv)
    client = Client(find_root(a.root))
    value, show = run_share(client, a) if a.cmd == "share" else run_messages(client, a)
    if a.as_json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
    else:
        show(value)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

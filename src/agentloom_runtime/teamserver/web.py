"""A page for a phone: each member signs in with their own email and sees what that member may read.

    python -m agentloom_runtime.teamserver.web        (the systemd unit agentloom-team-web)

The page calls the same tools as a member's computer, as that member, through the same policy and audit, so
it cannot show more than the tools do. Where work stopped is read by the member's own id; nobody sees another
person's, whoever runs the server included. A sign-in code works only in the browser that asked for it. Cookies
are ``__Host-`` cookies, only a hash of them is stored, and a session ends when the member leaves the team.
Changes need a POST from this site. Pages carry no script; page content is never logged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sys
import time
import traceback
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping, Optional
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from agentloom_runtime.kg.team import TEAM_TABLE
from agentloom_runtime.service.mcp_http import client_address
from agentloom_runtime.service.policy import Decision
from agentloom_runtime.session import store
from agentloom_runtime.teamserver import pages
from agentloom_runtime.teamserver.app import Team, member_principal
from agentloom_runtime.teamserver.codes import SECONDS, CodeError, network_of
from agentloom_runtime.teamserver.config import Live, Member
from agentloom_runtime.teamserver.messages import MAX_BODY

TABLE = "team_web_sessions"
KIND = "web"
COOKIE, PENDING = "__Host-team", "__Host-team-code"
IDLE, ABSOLUTE = 2 * 3600, 12 * 3600   # a computer someone else may use
OWN_PHONE = 30 * 86400                 # "this is my own phone"
MAX_FORM = 12 * MAX_BODY + 10_000      # a character can take twelve bytes in a form
LANES, CHECKPOINTS = 50, 20            # shown of a member's work, and of one line of it
_BROWSERS = ("iPhone", "iPad", "Android", "Macintosh", "Windows", "Linux")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Reply(Exception):
    """An answer to the browser."""

    def __init__(self, status: int = 200, body: str = "", *, to: Optional[str] = None, cookies: tuple[str, ...] = (),
                 kind: str = "text/html; charset=utf-8"):
        self.status, self.body, self.to, self.cookies, self.kind = status, body, to, cookies, kind


def go(to: str, *cookies: str) -> Reply:
    return Reply(303, to=to, cookies=cookies)


def cookie(name: str, value: str, max_age: int) -> str:
    return f"{name}={value}; Path=/; Max-Age={max_age}; Secure; HttpOnly; SameSite=Strict"


class Web:
    def __init__(self, team: Team, now: Callable[[], float] = time.time):
        self.team, self.now = team, now
        self.team.codes._now = now

    # --- the database --------------------------------------------------------------------------------------

    def _run(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        conn = self.team.connect()
        try:
            cursor = conn.execute(sql, params)
            rows = [dict(r) for r in cursor.fetchall()] if sql.lstrip().upper().startswith("SELECT") else []
            conn.commit()
            return rows
        finally:
            conn.close()

    # --- signing in -------------------------------------------------------------------------------------------

    def _note(self, member: Optional[str], what: str, outcome: str, allowed: bool, sha: str = "") -> None:
        policy = self.team.service.policy
        principal = member_principal(self.team.config(), member or "", f"web:{sha[:12]}" if sha else "web")
        policy.record(principal, what, None, Decision(allowed, False, outcome, outcome))

    def ask_code(self, email: str, stay: bool, address: str) -> Reply:
        config = self.team.config()
        member = config.member_by_email(email)
        browser = secrets.token_urlsafe(24)
        code_id, code = self.team.codes.start(KIND, email, _sha(browser), network_of(address), known=member is not None)
        if member is not None:
            self.team.send(member.email, f"{config.name}: sign-in code {code}",
                           f"Your code to sign in at {config.url} is:\n\n    {code}\n\nIt works for {SECONDS // 60} "
                           "minutes, only in the browser that asked for it. Nobody will ask you for it. If this was "
                           "not you, ignore this message.\n")
        return go("/code", cookie(PENDING, f"{code_id}.{browser}.{int(stay)}", SECONDS))

    def use_code(self, pending: str, code: str, address: str, agent: str) -> Reply:
        code_id, _, rest = pending.partition(".")
        browser, _, stay = rest.partition(".")
        email, _ = self.team.codes.finish(KIND, code_id, code, subject=_sha(browser))
        member = self.team.config().member_by_email(email)
        if member is None:
            raise CodeError("this code is wrong, used or expired; ask for a new one")
        now, secret = int(self.now()), secrets.token_urlsafe(32)
        idle, life = (OWN_PHONE, OWN_PHONE) if stay == "1" else (IDLE, ABSOLUTE)
        self._run(f"DELETE FROM {TABLE} WHERE expires_at < ?", [now - 30 * 86400])
        self._run(f"INSERT INTO {TABLE} (session_sha256, member, created_at, last_seen_at, idle_seconds, expires_at, "
                  "network, browser) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  [_sha(secret), member.id, now, now, idle, now + life, network_of(address),
                   next((b for b in _BROWSERS if b in agent), None)])
        self._note(member.id, "web/sign_in", "ok", True, _sha(secret))
        return go("/", cookie(COOKIE, secret, life), cookie(PENDING, "", 0))

    def session(self, secret: str) -> Optional[tuple[Member, str]]:
        """The member signed in with this cookie, while the member is in the team."""
        if not secret:
            return None
        sha, now = _sha(secret), int(self.now())
        rows = self._run(f"SELECT member, last_seen_at, idle_seconds, expires_at, revoked_at FROM {TABLE} "
                         "WHERE session_sha256 = ?", [sha])
        if (not rows or rows[0]["revoked_at"] is not None or int(rows[0]["expires_at"]) <= now
                or int(rows[0]["last_seen_at"]) + int(rows[0]["idle_seconds"]) <= now):
            return None
        member = self.team.config().member(rows[0]["member"])
        if member is None:
            return None
        if now - int(rows[0]["last_seen_at"]) >= 60:
            self._run(f"UPDATE {TABLE} SET last_seen_at = ? WHERE session_sha256 = ?", [now, sha])
        return member, sha

    # --- the member's tools ----------------------------------------------------------------------------------------

    def call(self, member: Member, sha: str, tool_name: str, **arguments: Any) -> dict[str, Any]:
        service = self.team.service
        principal = member_principal(self.team.config(), member.id, f"web:{sha[:12]}")
        tool = service.tools[tool_name]
        decision = service.policy.authorize(principal, tool)
        if not decision.allowed:
            raise PermissionError(decision.reason)
        return tool.handler(arguments, principal)

    def own_items(self, member: Member) -> list[dict[str, Any]]:
        rows = self._run(f"SELECT node_id, topic FROM {TEAM_TABLE} WHERE instance_id = ? AND node_id IS NOT NULL", [member.id])
        items = {r["node_id"]: r for r in rows}  # here, not in SQL: to MySQL "Plan" and "plan" are one name
        return sorted(items.values(), key=lambda r: ((r["topic"] or "").casefold(), r["node_id"]))[:500]

    def stops(self, member: Member, sha: str, limit: int) -> list[store.ResumePack]:
        """Where this member's work stopped. That somebody looked is on record, not what was there."""
        self._note(member.id, "web/work", "ok", True, sha)
        return store.stopping_points(member.id, limit)

    def progress(self, member: Member, sha: str, session_id: str) -> tuple[store.SessionRecord, list[dict[str, Any]]]:
        found = store.session_progress(member.id, session_id, CHECKPOINTS + 1)
        self._note(member.id, "web/work", "not_yours" if found is None else "ok", found is not None, sha)
        if found is None:
            raise self._missing(member)
        return found

    def read(self, member: Member, sha: str, owner: str, item: str) -> dict[str, Any]:
        got = self.call(member, sha, "kg/read", item=item, **{"from": owner})
        if not got["success"]:
            raise self._missing(member)
        return got

    def _sharing(self, member: Member, sha: str, problem: Optional[str] = None) -> str:
        overview = self.call(member, sha, "space/list")
        shown = ({(member.id, x["item_id"]) for x in overview["shared_by_me"]}
                 | {(x["owner"], x["item_id"]) for x in overview["shared_with_me"]})
        owners = sorted({owner for owner, _ in shown})
        rows = self._run(f"SELECT DISTINCT instance_id, node_id, topic FROM {TEAM_TABLE} WHERE instance_id IN "
                         f"({', '.join('?' * len(owners))})", owners) if owners else []
        titles = {key: r["topic"] for r in rows if (key := (r["instance_id"], r["node_id"])) in shown}
        return pages.sharing(overview, self.own_items(member), list(self.team.config().members), member.id, titles, problem)

    # --- pages --------------------------------------------------------------------------------------------------------

    def handle(self, method: str, path: str, query: Mapping[str, str], form: Mapping[str, str],
               cookies: Mapping[str, str], address: str, agent: str = "") -> Reply:
        """One request, answered. ``form`` is empty for a GET; the caller has checked a POST's origin."""
        config = self.team.config()
        if (method, path) == ("GET", "/style.css"):
            return Reply(body=pages.CSS, kind="text/css; charset=utf-8")
        signed = self.session(cookies.get(COOKIE, ""))
        try:
            if path in ("/login", "/code"):
                return self._sign_in(method, path, form, cookies, address, agent, signed is not None)
            if signed is None:
                return go("/login")
            member, sha = signed
            if method == "GET":
                title, tab, body = self._show(member, sha, path, query)
                return Reply(body=pages.page(title, body, team=config.name, who=member.name, tab=tab))
            return self._act(member, sha, path, form)
        except Reply as answer:
            return answer

    def _sign_in(self, method: str, path: str, form: Mapping[str, str], cookies: Mapping[str, str], address: str,
                 agent: str, signed: bool) -> Reply:
        name, problem, status = self.team.config().name, None, 200
        if signed and method == "GET":
            return go("/")
        pending = cookies.get(PENDING, "")
        if method == "POST":
            try:
                if path == "/login":
                    return self.ask_code(form.get("email", ""), form.get("stay") == "1", address)
                return self.use_code(pending, form.get("code", ""), address, agent)
            except CodeError as exc:
                problem, status = str(exc), 400
        if path == "/code" and not pending:
            return go("/login")
        body = pages.login(problem) if path == "/login" else pages.code(SECONDS // 60, problem)
        return Reply(status, pages.page("Sign in", body, team=name))

    def _show(self, member: Member, sha: str, path: str, query: Mapping[str, str]) -> tuple[str, str, str]:
        config = self.team.config()
        zone, names = ZoneInfo(config.timezone), {m.id: m.name for m in config.members}
        if path == "/":
            return "Home", "/", pages.home(self.call(member, sha, "messages/check"),
                                           self.call(member, sha, "team/status"), self.stops(member, sha, 3), zone)
        if path == "/work" and query.get("id"):
            session, checkpoints = self.progress(member, sha, query["id"])
            return pages.lane_name(session), "/", pages.progress(session, checkpoints, CHECKPOINTS, zone)
        if path == "/work":
            return "Your work", "/", pages.work(self.stops(member, sha, LANES + 1), LANES, zone)
        if path == "/search":
            text = query.get("q", "").strip()[:500]
            hits = self.call(member, sha, "kg/search", query=text, top_k=10, max_content_chars=2000).get("results", []) if text else []
            return "Search", "/", pages.results(text, hits, member.id, names)
        if path == "/item":
            got = self.read(member, sha, query.get("of", ""), query.get("id", ""))
            return str(got["topic"] or got["item_id"]), "/", pages.item(got, member.id, names)
        if path == "/messages":
            return "Messages", "/messages", pages.messages(self.call(member, sha, "messages/check"), list(config.members),
                                                           member.id, zone, draft={"key": str(uuid.uuid4())})
        if path == "/thread":
            thread = self.team.messages.thread(member.id, query.get("id", ""))
            if thread is None:
                raise self._missing(member)
            last = max((int(r["id"]) for r in thread["replies"]), default=0)
            self.call(member, sha, "messages/mark_seen", seen_keys=[f"{thread['id']}:{last}"])
            return str(thread["title"]), "/messages", pages.thread(thread, str(uuid.uuid4()), zone)
        if path == "/sharing":
            return "Sharing", "/sharing", self._sharing(member, sha)
        if path == "/computers":
            now = int(self.now())
            sessions = self._run(f"SELECT session_sha256, created_at, last_seen_at, network, browser FROM {TABLE} WHERE member = ? "
                                 "AND revoked_at IS NULL AND expires_at > ? AND last_seen_at + idle_seconds > ? "
                                 "ORDER BY last_seen_at DESC", [member.id, now, now])
            return "Computers", "/computers", pages.computers(self.team.devices.of(member.id), sessions, sha, zone, config.url)
        raise self._missing(member)

    def _missing(self, member: Member) -> Reply:
        name = self.team.config().name
        return Reply(404, pages.page("Not found", "<p>There is no such page, or it is not yours.</p>", team=name, who=member.name))

    def _problem(self, member: Member, title: str, tab: str, body: str) -> Reply:
        return Reply(400, pages.page(title, body, team=self.team.config().name, who=member.name, tab=tab))

    def _act(self, member: Member, sha: str, path: str, form: Mapping[str, str]) -> Reply:
        config = self.team.config()
        zone = ZoneInfo(config.timezone)
        if path == "/logout":
            where, value = ("member = ?", member.id) if form.get("all") == "1" else ("session_sha256 = ?", sha)
            self._run(f"UPDATE {TABLE} SET revoked_at = ? WHERE {where} AND revoked_at IS NULL", [int(self.now()), value])
            return go("/login", cookie(COOKIE, "", 0))
        if path == "/send":
            draft = {k: form.get(k, "") for k in ("to", "title", "body", "key")}
            try:
                self.call(member, sha, "messages/send", to=draft["to"], title=draft["title"], body=draft["body"],
                          idempotency_key=draft["key"])
            except (ValueError, PermissionError) as exc:
                return self._problem(member, "Messages", "/messages", pages.messages(
                    self.call(member, sha, "messages/check"), list(config.members), member.id, zone, str(exc), draft))
            return go("/messages")
        if path == "/reply":
            thread = self.team.messages.thread(member.id, form.get("id", ""))
            if thread is None:
                return self._missing(member)
            try:
                self.call(member, sha, "messages/reply", message_id=thread["id"], body=form.get("body", ""),
                          status="resolved" if form.get("done") == "1" else "", idempotency_key=form.get("key", ""))
            except (ValueError, PermissionError) as exc:
                return self._problem(member, str(thread["title"]), "/messages",
                                     pages.thread(thread, form.get("key", ""), zone, str(exc), form.get("body", ""),
                                                  form.get("done") == "1"))
            return go(pages.link("/thread", id=thread["id"]))
        if path in ("/share", "/unshare"):
            item, audience = form.get("item", ""), form.get("audience", "")
            extra = {"remove": True} if path == "/unshare" else {"confirm": form.get("yes") == "1"}
            out = self.call(member, sha, "space/assign", items=[item], audience=audience, **extra)
            if not out.get("success"):
                return self._problem(member, "Sharing", "/sharing", self._sharing(member, sha, out.get("error")))
            if out.get("preview"):
                body = pages.confirm_share(out, self.read(member, sha, member.id, item)["text"],
                                           {m.id: m.name for m in config.members})
                return Reply(body=pages.page("Share this?", body, team=config.name, who=member.name, tab="/sharing"))
            return go("/sharing")
        if path == "/revoke":
            self.call(member, sha, "device/revoke", device=form.get("device", ""))
            return go("/computers")
        return self._missing(member)


# --- HTTP ---------------------------------------------------------------------------------------------------------------

HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "Referrer-Policy": "same-origin", "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex",
    "Strict-Transport-Security": "max-age=31536000",
}


def first_values(text: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(text, keep_blank_values=True).items()}


def make_handler(web: Web):
    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version = "agentloom-team", ""
        timeout = 30

        def log_message(self, fmt, *args):  # a query or a name must not reach the journal
            return

        def _answer(self, reply: Reply) -> None:
            body = reply.body.encode("utf-8")
            self.send_response(reply.status)
            for key, value in HEADERS.items():
                self.send_header(key, value)
            if reply.to:
                self.send_header("Location", reply.to)
            for one in reply.cookies:
                self.send_header("Set-Cookie", one)
            self.send_header("Content-Type", reply.kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _serve(self, method: str) -> None:
            url = urlsplit(self.path)
            try:
                form: dict[str, str] = {}
                if method == "POST":
                    length = max(0, int(self.headers.get("Content-Length") or 0))
                    if length > MAX_FORM:
                        self.close_connection = True
                        for _ in range(min(length, 20 * MAX_FORM) // 65536 + 1):  # read on, or the browser never sees the answer
                            if not self.rfile.read(min(length, 65536)):
                                break
                            length -= min(length, 65536)
                        return self._answer(Reply(413, pages.page("Too long", f"<p>A message has at most {MAX_BODY:,} characters. "
                                                                  "Go back: your text should still be there.</p>",
                                                                  team=web.team.config().name)))
                    body = self.rfile.read(length).decode("utf-8", "replace")
                    if self.headers.get("Origin") != web.team.config().url:
                        return self._answer(Reply(403, "This form was not sent from this site."))
                    form = first_values(body)
                jar = SimpleCookie()
                try:
                    jar.load(self.headers.get("Cookie") or "")
                except Exception:  # noqa: BLE001 - a broken cookie header is no cookie
                    pass
                address = client_address(self.client_address[0], self.headers.get("X-Forwarded-For"))
                reply = web.handle(method, re.sub(r"(?<=.)/+$", "", url.path), first_values(url.query), form,
                                   {k: v.value for k, v in jar.items()}, address, self.headers.get("User-Agent") or "")
            except Exception:  # noqa: BLE001
                traceback.print_exc(file=sys.stderr)
                reply = Reply(500, pages.page("Something went wrong", "<p>Please try again.</p>", team=web.team.config().name))
            self._answer(reply)

        def do_GET(self):  # noqa: N802
            if self.path == "/healthz":
                return self._answer(Reply(body=json.dumps({"ok": True}), kind="application/json"))
            self._serve("GET")

        do_HEAD = do_GET  # noqa: N815

        def do_POST(self):  # noqa: N802
            self._serve("POST")

    return Handler


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", help="team.toml (default: /etc/agentloom-team/team.toml)")
    args = parser.parse_args(argv)
    config = Live(args.config)
    server = ThreadingHTTPServer(("127.0.0.1", config().ports["web"]), make_handler(Web(Team(config))))
    print(f"{config().id} web page on 127.0.0.1:{config().ports['web']}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

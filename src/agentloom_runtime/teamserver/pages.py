"""The web page's HTML. Every value goes through ``esc``; there is no script, and nothing loads from elsewhere."""

from __future__ import annotations

import html
from datetime import datetime
from shlex import quote as shell_word
from typing import Any, Iterable, Optional
from urllib.parse import quote, urlencode

from agentloom_runtime.session.store import ResumePack, SessionRecord, is_auto_checkpoint

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2330;--soft:#5b6575;--line:#dfe3ea;--accent:#1f5fbf;--on:#fff;--bad:#a3261c;--warn:#fff4d6}
@media(prefers-color-scheme:dark){:root{--bg:#12161d;--card:#1b212b;--ink:#e8ebf0;--soft:#a2acbb;--line:#2e3744;--accent:#7fb0ff;--on:#10151d;--bad:#ff9d94;--warn:#3a3115}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:44rem;margin:0 auto;padding:1rem 1rem 6rem;overflow-wrap:break-word}
header{max-width:44rem;margin:0 auto;padding:1rem 1rem 0}
header p{margin:0;color:var(--soft);font-size:.9rem}
h1{font-size:1.4rem;margin:.2rem 0 .8rem}
h2{font-size:1.05rem;margin:1.6rem 0 .5rem}
a{color:var(--accent)}
nav{position:fixed;bottom:0;left:0;right:0;background:var(--card);border-top:1px solid var(--line);display:flex;justify-content:center}
nav a{flex:1;max-width:8rem;text-align:center;padding:.9rem .2rem;text-decoration:none;color:var(--soft);font-size:.9rem}
nav a[aria-current]{color:var(--accent);font-weight:600;box-shadow:inset 0 2px 0 var(--accent)}
.card{background:var(--card);border:1px solid var(--line);border-radius:.6rem;padding:.8rem 1rem;margin:.6rem 0}
.card p{margin:.3rem 0}
.card ul{margin:.3rem 0;padding-left:1.2rem}
.soft{color:var(--soft);font-size:.9rem}
.bad{color:var(--bad)}
.note{background:var(--warn);border-radius:.6rem;padding:.7rem 1rem;margin:.6rem 0}
.text{white-space:pre-wrap;overflow-wrap:anywhere}
label{display:block;margin:.8rem 0 .2rem;font-weight:600}
label.check{display:flex;gap:.6rem;align-items:center;font-weight:400;min-height:2.75rem}
label.check input{width:1.25rem;height:1.25rem;flex:none}
input[type=text],input[type=email],input[type=search],select,textarea{width:100%;font:inherit;padding:.65rem;border:1px solid var(--line);border-radius:.45rem;background:var(--card);color:var(--ink)}
textarea{min-height:7rem}
button{font:inherit;min-height:2.75rem;padding:.5rem 1.1rem;margin-top:.8rem;border-radius:.45rem;border:1px solid var(--accent);background:var(--accent);color:var(--on)}
button.quiet{background:transparent;color:var(--accent)}
.row{display:flex;gap:.6rem;align-items:center;justify-content:space-between;flex-wrap:wrap}
.row button{margin:0}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
"""

TABS = (("/", "Home"), ("/messages", "Messages"), ("/sharing", "Sharing"), ("/computers", "Computers"))


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def when(value: Any, zone: Any) -> str:
    """In the team's zone: an epoch number, or a time as text. Without a zone in it, as the database writes it, it is this machine's."""
    if not value:
        return "never"
    if isinstance(value, (int, float)):
        moment = datetime.fromtimestamp(value, zone)
    else:
        moment = datetime.fromisoformat(str(value)).astimezone(zone)
    return moment.strftime("%b %d, %Y %H:%M")


def page(title: str, body: str, *, team: str, who: Optional[str] = None, tab: Optional[str] = None) -> str:
    here = ' aria-current="page"'
    nav = "" if who is None else "<nav aria-label=\"Main\">" + "".join(
        f"<a href=\"{href}\"{here if href == tab else ''}>{name}</a>" for href, name in TABS) + "</nav>"
    top = f"<p>{esc(team)}{' · ' + esc(who) if who else ''}</p>"
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{esc(title)} · {esc(team)}</title><link rel=\"stylesheet\" href=\"/style.css\"></head>"
            f"<body><header>{top}<h1>{esc(title)}</h1></header><main>{body}</main>{nav}</body></html>")


def error(text: Optional[str]) -> str:
    return f"<p class=\"bad\" role=\"alert\">{esc(text)}</p>" if text else ""


def button(action: str, label: str, fields: Iterable[tuple[str, str]] = (), quiet: bool = True) -> str:
    hidden = "".join(f"<input type=\"hidden\" name=\"{esc(k)}\" value=\"{esc(v)}\">" for k, v in fields)
    look = ' class="quiet"' if quiet else ""
    return f"<form method=\"post\" action=\"{esc(action)}\">{hidden}<button{look}>{esc(label)}</button></form>"


def login(problem: Optional[str] = None) -> str:
    return (f"{error(problem)}<form method=\"post\" action=\"/login\"><label for=\"email\">Your email</label>"
            "<input id=\"email\" name=\"email\" type=\"email\" autocomplete=\"email\" required autofocus>"
            "<label class=\"check\"><input type=\"checkbox\" name=\"stay\" value=\"1\">"
            "This is my own phone: stay signed in for 30 days</label>"
            "<button>Email me a code</button></form>")


def code(minutes: int, problem: Optional[str] = None) -> str:
    return (f"{error(problem)}<p>If that address belongs to a member, a code is on its way. It works for {minutes} "
            "minutes, in this browser only.</p><form method=\"post\" action=\"/code\"><label for=\"code\">Code</label>"
            "<input id=\"code\" name=\"code\" type=\"text\" inputmode=\"numeric\" autocomplete=\"one-time-code\" "
            "required autofocus><button>Sign in</button></form><p><a href=\"/login\">Use another address</a></p>")


def search_box(query: str = "") -> str:
    return ("<form method=\"get\" action=\"/search\" role=\"search\"><label for=\"q\">Search what you may read</label>"
            f"<input id=\"q\" name=\"q\" type=\"search\" value=\"{esc(query)}\" required><button>Search</button></form>")


def thread_card(t: dict[str, Any], zone: Any, label: str = "") -> str:
    lead = f"<strong>{esc(label)}</strong> · " if label else ""
    return (f"<div class=\"card\"><p>{lead}<a href=\"/thread?{urlencode({'id': t['message_id']})}\">{esc(t['title'])}</a></p>"
            f"<p class=\"soft\">with {esc(t['with'])} · {esc(t['status'])} · {when(t.get('last_at') or t.get('created_at'), zone)}</p></div>")


def home(check: dict[str, Any], status: dict[str, Any], stops: list[ResumePack], zone: Any) -> str:
    out = [f"<div class=\"note\">{esc(n)}</div>" for n in check["notices"]] + [search_box()]
    out.append(f"<h2>New for you ({len(check['new']) + check['new_not_shown']})</h2>")
    out += [thread_card(t, zone) for t in check["new"]] or ["<p class=\"soft\">Nothing new.</p>"]
    if check["waiting_on_me"]:
        out.append("<h2>Waiting for your answer</h2>")
        out += [thread_card(t, zone) for t in check["waiting_on_me"]]
    out.append("<h2>Where you stopped</h2>")
    going_on = [s for s in stops if s.session.status == "open"]
    out += [stop_card(s, zone, clip=280) for s in going_on] or [f"<p class=\"soft\">{'Nothing in progress.' if stops else NO_WORK}</p>"]
    if stops:
        out.append("<p><a href=\"/work\">All your work</a></p>")
    backup = status["backup"]
    look = "" if backup["state"] == "ok" else ' class="bad"'
    state = {"ok": "", None: " (none yet)"}.get(backup["state"], " (the latest try did not succeed)")
    out.append("<h2>Server</h2><div class=\"card\">"
               f"<p>Search: by {esc(status['search'])}</p><p>Your last knowledge sync: {when(status['last_sync'], zone)}</p>"
               f"<p{look}>Last good backup: {when(backup['last_good'], zone)}{state}</p></div>")
    out.append(button("/logout", "Sign out"))
    return "".join(out)


# --- where work stopped ----------------------------------------------------------------------------------------------

NO_WORK = "Nothing yet. When your agent saves where you stopped, it appears here, and only you see it."


def own(session: SessionRecord) -> bool:
    """Saved under the member's own name, as on every registered computer, and not for another operator."""
    return session.operator_id.casefold() == session.agent_id.casefold()


def lane_name(session: SessionRecord) -> str:
    """A line of work as its owner knows it: the repository, and in it the title, the computer or the name of the lane.

    The repository is needed: a computer has a lane of its own name in every one it works in."""
    repository = session.workspace_key.rstrip("/").rpartition("/")[2].removeprefix("local:")
    line = session.title or session.lane.removeprefix("dev/") or session.lane
    return f"{repository} · {line}" + ("" if own(session) else f" ({session.operator_id})")


def saved(checkpoint: Optional[dict[str, Any]], zone: Any) -> str:
    """When and where a checkpoint was written: the computer's registered name, else what it calls itself.

    Written without a network, it reached the server later; what counts is when the work stopped."""
    if not checkpoint:
        return "nothing saved yet"
    written = ((checkpoint.get("payload") or {}).get("checkpoint_event") or {}).get("occurred_at") or checkpoint["created_at"]
    source = str((checkpoint.get("provenance") or {}).get("source") or "")
    computer = source.removeprefix("device:") if source.startswith("device:") else checkpoint.get("host_hint")
    return (when(written, zone) + (f" on {computer}" if computer else "")
            + (" · saved automatically" if is_auto_checkpoint(checkpoint) else ""))


def next_step(checkpoint: Optional[dict[str, Any]], clip: int = 0) -> str:
    text = str((checkpoint or {}).get("next_action") or "").strip()
    if not text:
        return "<p class=\"soft\">No next step was written.</p>"
    if clip and len(text) > clip:
        text = text[:clip].rstrip() + "…"
    return f"<p class=\"text\"><strong>Next:</strong> {esc(text)}</p>"


def stop_card(stop: ResumePack, zone: Any, clip: int = 0) -> str:
    session = stop.session
    return (f"<div class=\"card\"><p><a href=\"{esc(link('/work', id=session.session_id))}\">{esc(lane_name(session))}</a></p>"
            f"{next_step(stop.checkpoint, clip)}<p class=\"soft\">{esc(saved(stop.checkpoint, zone))}</p></div>")


def work(stops: list[ResumePack], shown: int, zone: Any) -> str:
    if not stops:
        return f"<p class=\"soft\">{NO_WORK}</p>"
    out = ["<p class=\"soft\">Where your work stopped, on every computer. Only you see this.</p>"]
    for status, label in (("open", "In progress"), ("parked", "Parked")):
        here = [s for s in stops[:shown] if s.session.status == status]
        if here:
            out += [f"<h2>{label}</h2>", *(stop_card(s, zone) for s in here)]
    if len(stops) > shown:
        out.append(f"<p class=\"soft\">Only {shown} are shown. All of them, on a computer: <code>agentloom-session list --limit 1000</code></p>")
    return "".join(out)


def progress(session: SessionRecord, checkpoints: list[dict[str, Any]], shown: int, zone: Any) -> str:
    """One line of work: how to go on with it, and what was saved, newest first."""
    out = [f"<p class=\"soft\">{'In progress' if session.status == 'open' else esc(session.status.capitalize())} · "
           f"{esc(session.workspace_key)}</p>"]
    if session.status != "closed":
        flags = f"--lane {shell_word(session.lane)}" + ("" if own(session) else f" --operator {shell_word(session.operator_id)}")
        out.append(f"<p class=\"soft\">To continue on {'another' if session.lane.startswith('dev/') else 'a'} computer, in this "
                   f"repository: <code>agentloom-session resume {esc(flags)}</code>, and <code>{esc(flags)}</code> with the later "
                   "commands too.</p>")
    for c in checkpoints[:shown]:
        plan = f"<p class=\"soft\">Plan: {esc(c['open_plan_path'])}</p>" if c.get("open_plan_path") else ""
        decided = "".join(f"<li>{esc(d)}</li>" for d in c.get("decisions") or ())
        out.append(f"<div class=\"card\"><p class=\"soft\">{esc(saved(c, zone))}</p>{next_step(c)}{plan}"
                   + (f"<p>Decided:</p><ul>{decided}</ul>" if decided else "") + "</div>")
    if not checkpoints:
        out.append("<p>Nothing saved yet.</p>")
    if len(checkpoints) > shown:
        out.append(f"<p class=\"soft\">The last {shown}. All of them, on a computer: "
                   f"<code>agentloom-session checkpoints --session {esc(session.session_id)} --limit 1000</code></p>")
    return "".join(out)


# --- knowledge -----------------------------------------------------------------------------------------------------------


def reader(audience: str, names: dict[str, str], me: str = "") -> str:
    """An audience for people who do not read ids: ``person:ben`` is Ben's name."""
    kind, _, who = audience.partition(":")
    if kind == "person":
        return "you" if who == me else names.get(who, who)
    return {"group": f"group {who}", "company": "everyone in the team"}.get(kind, audience)


def source(of: str, audience: Iterable[str], names: dict[str, str], me: str) -> str:
    """Whose an item is, and who reads it."""
    whose = "yours" if of == me else f"from {names.get(of, of)}"
    readers = [reader(a, names, me) for a in audience if a != "private"]
    return f"{whose} · " + (f"shared with {', '.join(readers)}" if readers else "private")


def title_link(of: str, item: str, title: Optional[str]) -> str:
    return f"<a href=\"{esc(link('/item', of=of, id=item))}\">{esc(title or item)}</a>"


def results(query: str, hits: list[dict[str, Any]], me: str, names: dict[str, str]) -> str:
    out = [search_box(query)]
    if not hits:
        out.append("<p>Nothing found in your own knowledge or in what others share with you.</p>")
    for h in hits:
        of = h["instance_id"]
        out.append(f"<div class=\"card\"><p><strong>{title_link(of, h.get('node_id') or '', h.get('topic'))}</strong></p>"
                   f"<p class=\"soft\">{esc(source(of, h.get('audience') or [], names, me))}</p>"
                   f"<p class=\"text\">{esc(h.get('excerpt'))}</p></div>")
    return "".join(out)


def item(got: dict[str, Any], me: str, names: dict[str, str]) -> str:
    cut = "<p>This is only the beginning; the server has no more of it.</p>" if got["truncated"] else ""
    return (f"<p class=\"soft\">{esc(source(got['instance_id'], got['audience'], names, me))}</p>"
            f"<div class=\"card\"><p class=\"text\">{esc(got['text'])}</p></div>{cut}<p class=\"soft\">{esc(got['item_id'])}</p>")


def messages(check: dict[str, Any], members: list[Any], me: str, zone: Any, problem: Optional[str] = None,
             draft: Optional[dict[str, str]] = None) -> str:
    draft = draft or {}
    out = [error(problem)]
    for key, label in (("new", "New"), ("waiting_on_me", "Waiting for you"), ("waiting_on_them", "Waiting for them")):
        out.append(f"<h2>{label}</h2>")
        out += [thread_card(t, zone) for t in check[key]] or ["<p class=\"soft\">None.</p>"]
    people = "".join(f"<option value=\"{esc(m.id)}\"{' selected' if m.id == draft.get('to') else ''}>{esc(m.name)}</option>"
                     for m in members if m.id != me)
    out.append("<h2>Write</h2><form method=\"post\" action=\"/send\"><label for=\"to\">To</label>"
               f"<select id=\"to\" name=\"to\">{people}</select><label for=\"title\">Title</label>"
               f"<input id=\"title\" name=\"title\" type=\"text\" maxlength=\"200\" value=\"{esc(draft.get('title'))}\">"
               f"<label for=\"body\">Message</label><textarea id=\"body\" name=\"body\" required>{esc(draft.get('body'))}</textarea>"
               f"<input type=\"hidden\" name=\"key\" value=\"{esc(draft.get('key'))}\"><button>Send</button></form>")
    return "".join(out)


def thread(t: dict[str, Any], key: str, zone: Any, problem: Optional[str] = None, draft: str = "", done: bool = False) -> str:
    out = [error(problem), f"<div class=\"card\"><p class=\"soft\">{esc(t['reporter'])} to {esc(t['recipient'])} · "
           f"{when(t['created_at'], zone)}</p><p class=\"text\">{esc(t['description'])}</p></div>"]
    for r in t["replies"]:
        out.append(f"<div class=\"card\"><p class=\"soft\">{esc(r['author'])} · {when(r['created_at'], zone)}</p>"
                   f"<p class=\"text\">{esc(r['note'])}</p></div>")
    out.append(f"<p class=\"soft\">Status: {esc(t['status'])}</p><form method=\"post\" action=\"/reply\">"
               f"<input type=\"hidden\" name=\"id\" value=\"{esc(t['id'])}\"><input type=\"hidden\" name=\"key\" value=\"{esc(key)}\">"
               f"<label for=\"body\">Reply</label><textarea id=\"body\" name=\"body\" required>{esc(draft)}</textarea>"
               f"<label class=\"check\"><input type=\"checkbox\" name=\"done\" value=\"1\"{' checked' if done else ''}>"
               "This settles it</label>"
               "<button>Reply</button></form>")
    return "".join(out)


def sharing(overview: dict[str, Any], mine: list[dict[str, Any]], members: list[Any], me: str,
            titles: dict[tuple[str, str], str], problem: Optional[str] = None) -> str:
    people_names = {m.id: m.name for m in members}
    out = [error(problem), "<p>Everything of yours is private until you share it.</p><h2>I share</h2>"]
    names = [s["name"].casefold() for s in overview["spaces"]]

    def group(s: dict[str, Any]) -> str:
        """Two groups may have one name, made by different people; the forms send the id."""
        return s["name"] + (f" (made by {s['created_by']})" if names.count(s["name"].casefold()) > 1 else "")

    called = {s["space_id"]: f"group:{group(s)}" for s in overview["spaces"]}
    for x in overview["shared_by_me"]:
        with_group = x["audience"].startswith("group:")
        readers = called.get(x["audience_id"], x["audience"]) if with_group else x["audience"]
        target = f"group:{x['audience_id']}" if with_group else x["audience"]
        until = f" until {esc(x['expires_at'][:10])}" if x["expires_at"] else ""
        out.append(f"<div class=\"card row\"><span>{title_link(me, x['item_id'], titles.get((me, x['item_id'])))}<br>"
                   f"<span class=\"soft\">{esc(reader(readers, people_names))}{until}</span></span>"
                   + button("/unshare", "Take back", (("item", x["item_id"]), ("audience", target))) + "</div>")
    if not overview["shared_by_me"]:
        out.append("<p class=\"soft\">Nothing.</p>")
    out.append("<h2>Shared with me</h2>")
    out += [f"<div class=\"card\">{title_link(x['owner'], x['item_id'], titles.get((x['owner'], x['item_id'])))}<br>"
            f"<span class=\"soft\">{esc(source(x['owner'], x['audience'], people_names, me))}</span></div>"
            for x in overview["shared_with_me"]] or ["<p class=\"soft\">Nothing.</p>"]
    if mine:
        items = "".join(f"<option value=\"{esc(i['node_id'])}\">{esc(i['topic'] or i['node_id'])}</option>" for i in mine)
        people = "".join(f"<option value=\"person:{esc(m.id)}\">{esc(m.name)}</option>" for m in members if m.id != me)
        groups = "".join(f"<option value=\"group:{esc(s['space_id'])}\">Group: {esc(group(s))}</option>" for s in overview["spaces"])
        out.append("<h2>Share something</h2><form method=\"post\" action=\"/share\"><label for=\"item\">Item</label>"
                   f"<select id=\"item\" name=\"item\">{items}</select><label for=\"audience\">With</label>"
                   f"<select id=\"audience\" name=\"audience\">{people}{groups}<option value=\"company\">Everyone in the team</option>"
                   "</select><button>Show me first</button></form>")
    else:
        out.append("<p class=\"soft\">You have no knowledge on the server yet. It arrives with <code>agentloom kg sync</code> "
                   "on your computer.</p>")
    return "".join(out)


def confirm_share(preview: dict[str, Any], text: str, names: dict[str, str]) -> str:
    item = preview["items"][0]
    readers = ", ".join(names.get(r, r) for r in preview["readers"]) or "nobody yet"
    return (f"<p>These people will be able to read it: <strong>{esc(readers)}</strong></p>"
            f"<div class=\"card\"><p><strong>{esc(item['title'] or item['item_id'])}</strong></p>"
            f"<p class=\"text\">{esc(text)}</p></div>"
            + button("/share", "Share it", (("item", item["item_id"]), ("audience", preview["audience"]), ("yes", "1")), quiet=False)
            + "<p><a href=\"/sharing\">Do not share</a></p>")


def computers(devices: list[dict[str, Any]], sessions: list[dict[str, Any]], current: str, zone: Any,
              server: str, problem: Optional[str] = None) -> str:
    out = [error(problem), "<h2>Computers</h2>"]
    for d in devices:
        out.append(f"<div class=\"card row\"><span>{esc(d['device'])}<br><span class=\"soft\">last used "
                   f"{when(d['last_used_at'], zone)} · access ends {when(d['expires_at'], zone)}</span></span>"
                   + button("/revoke", "Stop", (("device", d["device"]),)) + "</div>")
    if not devices:
        out.append("<p class=\"soft\">None yet.</p>")
    out.append(f"<p class=\"soft\">To add one, run on that computer: <code>python3 scripts/enroll_device.py --server {esc(server)} "
               "--device a-short-name</code> (Windows: <code>py -3</code> instead of <code>python3</code>)</p><h2>Browsers signed in</h2>")
    for s in sessions:
        here = " · this one" if s["session_sha256"] == current else ""
        out.append(f"<div class=\"card\">{esc(s['browser'] or 'browser')}{here}<br><span class=\"soft\">since "
                   f"{when(int(s['created_at']), zone)} · last seen {when(int(s['last_seen_at']), zone)} · {esc(s['network'])}</span></div>")
    out.append(button("/logout", "Sign out everywhere", (("all", "1"),)))
    return "".join(out)


def link(path: str, **params: str) -> str:
    return path + ("?" + urlencode(params, quote_via=quote) if params else "")

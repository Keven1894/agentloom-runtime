"""Two members' computers and phones: each asks for a code, takes it from the mail, and works with the access it gets for it."""
import email
import email.policy
import json
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

URL = sys.argv[1]
used = set()


def call(tool, token=None, **arguments):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    with urllib.request.urlopen(urllib.request.Request(f"{URL}/mcp", json.dumps(body).encode(), headers), timeout=20) as reply:
        result = json.load(reply)["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        raise PermissionError(text)
    return json.loads(text)


def mailed_code(who):
    for _ in range(80):
        for path in sorted(pathlib.Path("/root/mail").glob("*.eml"), reverse=True):
            message = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
            code = re.search(r"^\s+(\d{8})\s*$", message.get_content(), re.M)
            if message["To"].startswith(f"{who}@") and code and code.group(1) not in used:
                used.add(code.group(1))
                return code.group(1)
        time.sleep(0.25)
    sys.exit(f"no code was mailed to {who}")


def register(who):
    started = call("device/enroll_start", agent_id=who, device="laptop")
    return call("device/enroll_finish", enroll_id=started["enroll_id"], code=mailed_code(who))


def stop_work(who, access, text):
    """What the agent on this member's computer runs at the end of the day."""
    subprocess.run(["/opt/agentloom-team/current/bin/agentloom-session", "checkpoint", "--no-vcs", "--next", text,
                    "--workspace", f"git.example.com/{who}/agent"], check=True, cwd="/tmp", env={
        "PATH": "/usr/bin:/bin", "HOME": "/tmp", "AGENTLOOM_AGENT_ID": who, "AGENTLOOM_OPERATOR_ID": who,
        "AGENTLOOM_SESSION_URL": access["session_url"], "AGENTLOOM_SESSION_TOKEN": access["session_token"]})


def phone(who):
    """The first page this member sees after signing in."""
    browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())

    def post(path, **form):
        request = urllib.request.Request(URL + path, urllib.parse.urlencode(form).encode(), {"Origin": URL})
        with browser.open(request, timeout=20) as page:
            return page.read().decode()

    post("/login", email=f"{who}@example.com")
    return post("/code", code=mailed_code(who))


for token in (None, "made-up"):
    try:
        call("messages/check", token)
        sys.exit("somebody without access was let in")
    except (PermissionError, urllib.error.HTTPError) as exc:
        print("without access:", str(exc)[:80])
ana, ben = register("ana"), register("ben")
call("messages/send", ana["mcp_token"], to="ben", title="Greenhouse", body="The pump runs again.")
got = json.dumps(call("messages/check", ben["mcp_token"]))
assert "Greenhouse" in got and "ana" in got, got
print("ana's message reached ben")
with urllib.request.urlopen(URL, timeout=20) as page:
    assert page.status == 200 and b"<form" in page.read()
print("the web page asks who is there")
stop_work("ana", ana, "Order the spare pump")
hers, his = phone("ana"), phone("ben")
assert "Order the spare pump" in hers and "on laptop" in hers, hers
assert "Greenhouse" in his and "spare pump" not in his, his
print("on the phone ana sees where she stopped, and ben does not")

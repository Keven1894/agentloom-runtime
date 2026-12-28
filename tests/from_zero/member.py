"""Two members' computers: each asks for a code, takes it from the mail, and works with the access it gets for it."""
import email
import email.policy
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

URL = sys.argv[1]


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
            if message["To"].startswith(f"{who}@") and code:
                return code.group(1)
        time.sleep(0.25)
    sys.exit(f"no code was mailed to {who}")


def register(who):
    started = call("device/enroll_start", agent_id=who, device="laptop")
    return call("device/enroll_finish", enroll_id=started["enroll_id"], code=mailed_code(who))["mcp_token"]


for token in (None, "made-up"):
    try:
        call("messages/check", token)
        sys.exit("somebody without access was let in")
    except (PermissionError, urllib.error.HTTPError) as exc:
        print("without access:", str(exc)[:80])
ana, ben = register("ana"), register("ben")
call("messages/send", ana, to="ben", title="Greenhouse", body="The pump runs again.")
got = json.dumps(call("messages/check", ben))
assert "Greenhouse" in got and "ana" in got, got
print("ana's message reached ben")
with urllib.request.urlopen(URL, timeout=20) as page:
    assert page.status == 200 and b"<form" in page.read()
print("the web page asks who is there")

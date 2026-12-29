"""The team's tool service: knowledge, sharing, messages and computers, over MCP.

    python -m agentloom_runtime.teamserver.app        (the systemd unit agentloom-team-mcp)

Always in enforce mode. A caller without a token may use the two registration tools and nothing else. A
token counts only while its member is in the settings file, so taking someone out of the file is enough to
stop them here. The administrator has no tool that reads another member's items.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable, Optional

from agentloom_runtime import __version__ as VERSION
from agentloom_runtime.db import connect as runtime_connect
from agentloom_runtime.kg import team
from agentloom_runtime.kg.spaces import Spaces
from agentloom_runtime.service.auth import SCOPE_ADMIN, DbAuditSink, DbTokenStore, Principal
from agentloom_runtime.service.mcp_http import CLIENT_ADDRESS, ToolService, Unauthorized, serve
from agentloom_runtime.service.policy import DEFAULT_RULES, EFFECTS, CallerRule, Decision, ServicePolicy, Tool
from agentloom_runtime.service.team_tools import team_tools
from agentloom_runtime.teamserver import mail
from agentloom_runtime.teamserver.codes import Codes
from agentloom_runtime.teamserver.config import Live, TeamConfig
from agentloom_runtime.teamserver.devices import MEMBER_CLASS, MEMBER_SCOPES, Devices
from agentloom_runtime.teamserver.messages import Messages

STATE_DIR = Path("/var/lib/agentloom-team")
BACKUP_STATUS = STATE_DIR / "backup.json"
ANONYMOUS_TOOLS = frozenset({"device/enroll_start", "device/enroll_finish"})


def member_principal(config: TeamConfig, member_id: str, via: str) -> Principal:
    """A member as the web page or a test calls the tools: the same class and scopes as a computer's token."""
    return Principal(member_id, MEMBER_CLASS, MEMBER_SCOPES, config.id, via[:32])


def read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


class TeamService(ToolService):
    """``ToolService`` for the members in the settings file, as it is now."""

    def __init__(self, config: Callable[[], TeamConfig], tools: list[Tool], policy: ServicePolicy, store: Any):
        super().__init__(tools, policy, store, name=f"{config().id}-team", version=VERSION, allow_legacy=False)
        self.config = config

    def principal(self, bearer: Optional[str], arguments: dict, tool_name: str) -> Principal:
        principal = super().principal(bearer, arguments, tool_name)
        if not principal.is_anonymous and self.config().member(principal.agent) is None:
            self.policy.record(principal, tool_name, None, Decision(False, False, "not_a_member", "no longer in the team"))
            raise Unauthorized()
        return principal


class Team:
    """The parts of the server around one configuration; the tool service and the web page share them."""

    def __init__(self, config: Callable[[], TeamConfig], *, connect: Callable[[], Any] = runtime_connect,
                 send: Optional[mail.Send] = None, service_tokens: Any = None, session_tokens: Any = None,
                 audit: Any = None, backup_status: Path = BACKUP_STATUS):
        self.config, self.connect, self.backup_status = config, connect, backup_status
        self.send = send or mail.in_background(lambda to, subject, body: mail.send(config(), to, subject, body))
        self.codes = Codes(connect)
        store = service_tokens or DbTokenStore(connect)
        self.devices = Devices(config, self.codes, self.send, service_tokens=store, session_tokens=session_tokens)
        self.spaces = Spaces(connect, team=lambda: [m.id for m in config().members], ttl_s=5)
        self.messages = Messages(config, connect, notices=self.devices.notices)
        started = config()
        self.settings = team.TeamSettings(owner_instance=started.id, embedding_model=started.embedding_model)
        rules = dict(DEFAULT_RULES)
        rules["anonymous"] = CallerRule(effects=frozenset(EFFECTS), per_person=False, tools=ANONYMOUS_TOOLS)
        policy = ServicePolicy(rules, mode="enforce", audit=audit or DbAuditSink(connect), audience=started.id)
        self.service = TeamService(config, self.tools(), policy, store)

    # --- tools -----------------------------------------------------------------------------------------------

    def tools(self) -> list[Tool]:
        knowledge = team_tools(self.settings, connect=self.connect, spaces=self.spaces,
                               owner_search=lambda *a, **k: [])  # the server has no knowledge of its own
        text = {"type": "string"}

        def schema(required: tuple[str, ...] = (), **props: Any) -> dict[str, Any]:
            return {"type": "object", "additionalProperties": False, "required": list(required), "properties": props}

        def enroll_start(a: dict, p: Principal) -> dict:
            return self.devices.start(str(a.get("agent_id") or a.get("email") or ""), str(a.get("device") or ""),
                                      CLIENT_ADDRESS.get())

        def device_revoke(a: dict, p: Principal) -> dict:
            device = str(a.get("device") or "").strip().lower()
            if not device:
                raise ValueError("device is required")
            return {"device": device, "revoked": self.devices.revoke(str(p.agent), device)}

        return [t for t in knowledge if SCOPE_ADMIN not in t.scopes] + self.messages.tools() + [
            Tool("device/enroll_start", enroll_start, "external",
                 input_schema=schema(("device",), agent_id=text, email=text, device=text),
                 description="Register this computer: emails a code to the member. No token needed."),
            Tool("device/enroll_finish", lambda a, p: self.devices.finish(str(a.get("enroll_id") or ""),
                                                                          str(a.get("code") or "")),
                 "write", input_schema=schema(("enroll_id", "code"), enroll_id=text, code=text),
                 description="Finish registering with the emailed code; returns this computer's tokens once."),
            Tool("device/list", lambda a, p: self.devices.list(p), "read", per_person=True, input_schema=schema(),
                 description="Your registered computers, their last use and when their access ends."),
            Tool("device/revoke", device_revoke, "write", per_person=True, input_schema=schema(("device",), device=text),
                 description="End one of your computers' access."),
            Tool("team/status", lambda a, p: self.status(str(p.agent)), "read", per_person=True, input_schema=schema(),
                 description="The server: version, search mode, the last backup, and your last knowledge sync."),
        ]

    def status(self, me: str) -> dict[str, Any]:
        config, backup = self.config(), read_json(self.backup_status) or {}
        conn = self.connect()
        try:
            synced = team.sync_status(conn, me)
        finally:
            conn.close()
        return {"team": config.id, "name": config.name, "version": VERSION, "you": me,
                "members": [m.id for m in config.members],
                "search": "words" if self.settings.embedding_model == team.KEYWORDS else "meaning",
                "last_sync": synced["synced_at"] if synced else None,
                "backup": {k: backup.get(k) for k in ("state", "at", "last_good", "last_restore_test")}}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", help="team.toml (default: /etc/agentloom-team/team.toml)")
    args = parser.parse_args(argv)
    config = Live(args.config)
    service = Team(config).service
    port = config().ports["mcp"]
    server = serve(service, "127.0.0.1", port)
    print(f"{service.name} {VERSION}: {len(service.tools)} tools on 127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

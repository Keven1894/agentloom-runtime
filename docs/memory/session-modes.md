# Session modes and pinned workspace

`agentloom-runtime` supports three session participation modes so an operator or
workspace router can restrict what a running CLI command or MCP session server
reads or records:

| Mode | Reads | Writes / spool / activity | External query embeddings | MCP `tools/list` |
|---|---|---|---|---|
| `active` *(default)* | Allowed | Allowed | Allowed if configured | All session tools |
| `incognito` | Read-only (`peek=True`) | Refused (exit 3 on CLI; no spool or activity updates) | Disabled (`lexical_only=True`, `server_embed=False`) | Read-only session tools with restriction banner |
| `dormant` | Refused | Refused (zero store or service requests) | Disabled | Empty list (`[]`); `tools/call` returns `isError=True` |

## Controls and precedence

Two controls compose monotonically—only ever making the effective mode stricter:

1. **Process environment (`AGENTLOOM_SESSION_MODE`)**: set to `active`,
   `incognito`, or `dormant`. Any unrecognized value fails closed to `dormant`.
2. **Machine-wide switch file (`AGENTLOOM_SWITCH_FILE`, default
   `~/.agentloom/session-switch.json`)**: JSON object
   `{"mode": "incognito" | "dormant", "until": <epoch seconds or null>}`.
   Re-read on every CLI command and MCP request so a running MCP server follows
   changes without restarting. An expired `until` is ignored; an unreadable or
   malformed switch file fails closed to `dormant`.

## Pinned workspace (`AGENTLOOM_WORKSPACE`)

When an operator starts a session inside a project directory that is bound to an
agent instance, set `AGENTLOOM_WORKSPACE` to the instance's canonical workspace
key. Both CLI and MCP use the pinned key instead of deriving a workspace key
from the current directory's Git remote, while an explicit `--workspace` flag or
`workspace_key` argument still overrides it.

## Scope and boundaries

- `incognito` prevents assistant memory writes, spool updates, and outbound
  query embeddings; it does not promise zero host IDE or OS logging.
- If a coding host cannot revoke previously loaded write tools when a mode
  changes, restart the host session to enforce the narrower tool set.
- Machine-wide switches affect sessions on this machine only and do not pause
  independent server-side scheduled jobs or webhooks.

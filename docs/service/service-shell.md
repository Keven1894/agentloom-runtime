# The service shell: authenticated callers for agent tools

`agentloom_runtime.service` is what a deployed agent needs before it lets other agents,
people or apps call its tools over a network: it knows **who is calling**, decides
**what that caller may do**, and keeps a record of every decision.

It has three parts. A host that already has a web framework uses the first two at its
tool dispatch; a new service can use all three.

| Part | What it does |
|---|---|
| `service.auth` | Caller tokens: hashed, with a caller class, an audience and scopes; `authenticate`, `rotate`, token and audit stores (memory, or a database through an injected connection) |
| `service.policy` | `Tool` with its effect (`read` / `write` / `external`), per-person flag and scopes; `CallerRule` per caller class; `ServicePolicy` with observe and enforce modes and the master/follower effect gate; `caller_for` |
| `service.mcp_http` | `ToolService`: MCP (JSON-RPC 2.0) over HTTP; `serve`; the `agentloom-server` console script |

## Who is calling

A caller presents a token, as `Authorization: Bearer <token>` or, for clients that
already send one, as a tool argument (`agent_token`). The token, never an argument
naming an agent, establishes the **principal**:

| Field | |
|---|---|
| `agent` | whose token it is |
| `caller_class` | the kind of caller: `operator`, `worker`, `service`, or `anonymous` when no token is presented (the class names are the policy's; these are the defaults) |
| `scopes` | grants beyond the class, such as `admin` or `tasks:write`; `admin` holds every scope |
| `audience` | the service the token was issued for; another service refuses it |

Tokens are `als_<id>_<secret>`. Only the SHA-256 of the secret is stored, and it is
compared in constant time. A deployment moving from plaintext tokens imports their
hashes with `import_legacy`: callers keep the value they have, and nothing readable
remains stored. `rotate` issues the replacement before it revokes the old token.

An invalid token gets HTTP 401 with no reason; the reason is in the audit only.

## What the caller may do

Each tool declares its effect and whether it serves per-person data (one person's
messages, tasks or notes). The default rules:

| Caller class | `read` | `write` | `external` | per-person tools |
|---|---|---|---|---|
| `operator`, `worker` | yes | yes | yes | yes (the tool scopes the data to the caller) |
| `service` | yes | no | no | no |
| `anonymous` | yes | no | no | no |

A rule can also carry an allowlist of tools. Per-person tools still filter their data
to `principal.agent`; the policy keeps callers without such an identity away from
them. `caller_for(principal)` gives the retrieval `Caller`, so stores the catalog marks
`scoped` and `partitioned` filter by the caller's viewer and partition.

On a follower instance, `write` and `external` tools are refused by the effect gate
(`execution.EffectGate`), whatever the caller.

## Observe first, then enforce

In **observe** mode a refusal is recorded as `would_deny` and the call runs, so a
deployment can see who would be refused before it refuses anyone. **Enforce** refuses.
The effect gate applies in both modes: observing never loosens a protection that
already holds.

## Running a service

```bash
agentloom-session init --group service        # the service_tokens and service_audit tables
agentloom-server --tools mypkg.tools:TOOLS --audience my-agent --mode observe --port 8790
```

Bind to `127.0.0.1` and put TLS in front: a bearer token must not cross a network in
clear text. `GET /health` is unauthenticated; `POST /mcp` takes JSON-RPC.

The session service (`session/service.py`) keeps its own token tables and scopes; it
shares the token format and parsing with `service.auth`.

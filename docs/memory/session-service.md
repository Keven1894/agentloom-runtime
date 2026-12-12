# Session service — remote session memory without database credentials

Layer 0 session memory normally connects every machine straight to MySQL. That is
fine when one person works on a few trusted machines. It stops being fine when a
team shares the deployment:

- every machine holds database credentials;
- MySQL has no row-level security, so isolation between people is a promise, not
  a control;
- the database port cannot be published, so nobody can work off the network.

The session service puts one small HTTP process in front of the session store. It
is the **only** component that holds database credentials. Clients run the same
`agentloom-session` commands with a **service URL and a personal token** instead.

```
client machine (any coding host)
  agentloom-session CLI / agentloom-session-mcp   ← unchanged commands
        │ HTTPS + personal token
        ▼
agentloom-session-service
  1. authenticate: token → agent (never trust the request)
  2. authorize:   per-operation policy (own sessions only, unless admin)
  3. execute:     the ordinary store functions
  4. audit:       one row per call
        │ the only holder of DB credentials
        ▼
MySQL (one schema; rows keyed by agent_id)
```

## Client configuration

```dotenv
AGENTLOOM_AGENT_ID=my-agent
AGENTLOOM_SESSION_URL=https://sessions.example.org
AGENTLOOM_SESSION_TOKEN=als_<token_id>_<secret>
# optional
AGENTLOOM_SESSION_TIMEOUT=15
AGENTLOOM_SESSION_SPOOL=~/.agentloom/session-spool
```

With `AGENTLOOM_SESSION_URL` unset the runtime behaves exactly as before (direct
database access). No `AGENTLOOM_DB_*` variables are needed on a remote client.

## Failure behavior

Session memory is advisory to the agent's work; authorization is not.

| Situation | Behavior |
|---|---|
| Service unreachable | Commands warn and exit 0. `checkpoint` writes the resume point to a local **spool**; `agentloom-session spool flush` replays it when the service is back. The spool stores the identity and lane, not a session id, because only the service can resolve the session. |
| Token missing, unknown, expired or revoked | 401. The client stops (exit 1). The reason is recorded in the audit trail, not returned to the caller. |
| Operation outside the token's scope | 403. The client stops (exit 1). |
| Audit write fails | The call still completes; a warning goes to stderr. |

## Authorization policy

| Kind | Operations | Rule for an `agent` token |
|---|---|---|
| identity | `open_session`, `resume`, `search_sessions` | The agent id is replaced with the token's agent. Forking from another agent's session is refused. |
| session | `checkpoint`, `list_checkpoints`, `list_decisions`, `park_session`, `close_session`, `set_session_title`, `get_session_lineage`, `hours_since_last_checkpoint`, `live_hosts`, `get_session` | The session must belong to the token's agent. An unknown id and someone else's id get the same 403, so existence is not confirmed. |
| workspace | `resolve_workspace_key`, `list_workspace_aliases`, `get_workspace_session_tree` | Read-only; the tree is pruned to the agent's own sessions. |
| upload | `store_transcript` | Written as the token's agent, into its own session. Transcripts are redacted on the client before upload. |
| archive | `list_transcripts`, `count_transcripts`, `load_transcript`, `search_archive` | Filtered to the token's agent. Archive chunks carry no agent column, so search scopes through the owning transcript, and a scoped search always uses the scan rather than the channel search. |
| archive record | `get_transcript_record` | The transcript must belong to the token's agent. |
| admin | `add_workspace_alias`, `index_workspace`, `compact_embeddings`, `backfill_content_cjk` | Admin only. |

An `admin` token may act on every session. Give it to the deployment operator,
not to agents.

## Archive search without an embedding key

In remote mode `agentloom-session search` and the MCP `session_search` tool do
not embed the query locally. They send `server_embed`, and the service embeds the
query with its own provider configuration. If that fails, the search runs
lexically. Clients need no embedding API key.

## Tokens never reach the archive

Transcripts are redacted on the client before upload, and the redactor knows this
service's token format (`als_<token_id>_<secret>`). A token pasted into a
conversation is stored as `[redacted:session-token]`.

## Which device wrote a checkpoint

A person who works on two computers has one token per computer, and the token's `note` names the device
(`agentloom-session-admin token issue --agent <id> --note device:laptop-b`). The service stamps the id of the
authenticated token on every checkpoint and transcript it writes (`source_token_id`, migration 026). A value a
client sends is ignored; a client that talks to the database directly leaves the column NULL, as does every row
written before the migration.

`resume` and `session_get_checkpoint` then say where the last checkpoint was recorded:

```
recorded on: laptop-a  (reported as hotel-wifi-12 / cursor)
```

The name comes from the writing token's note, so it does not change when the host name does. A revoked token shows
`laptop-a (token revoked)`; its checkpoints stay. When the origin cannot be resolved the line falls back to the
client-reported host and IDE, and `provenance` in the checkpoint is `{"source": "unknown"}`.

What provenance is not: it is **shown, never used as a filter**, so resume still finds the same session from any
device, and it grants nothing. A token that belongs to another agent is never resolved, so one person's device names
do not reach another person: a team partner's resume sees no owner devices.

Apply migration 026 **before** deploying a service that stamps the column; older runtimes keep working against the
migrated database (their statements name their columns).

## Running the service

```bash
agentloom-session init --group session        # creates the token and audit tables (023)
agentloom-session-admin token issue --agent my-agent --expires-days 180 --note "laptop"
agentloom-session-service --host 127.0.0.1 --port 8791
```

The service binds to 127.0.0.1 by default and speaks plain HTTP. Put a
TLS-terminating reverse proxy in front of it before exposing it on any network.

Token management:

```bash
agentloom-session-admin token list [--agent my-agent]
agentloom-session-admin token rotate <token_id>    # issues the replacement first, then revokes
agentloom-session-admin token revoke <token_id>
```

Only `sha256(secret)` is stored. The plaintext token is printed once.

## Verification

`tests/test_session_service.py` runs without a database. It includes an isolation
test (one agent cannot write into another's session) **and an instrument check**:
the same test run against a service with the ownership check removed must report
the leak. A leak test that cannot fail proves nothing.

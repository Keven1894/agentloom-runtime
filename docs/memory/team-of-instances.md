# A team of instances: sharing curated knowledge (Tier 1)

One instance (the **owner**) runs the service and the database. Other instances (**partners**: an
intern's agent, a collaborator's agent) send their own curated knowledge to it and search the team's
knowledge through it. A partner holds a token, never a database credential.

| What | Where | Who writes it |
|---|---|---|
| the owner's knowledge | `knowledge_embeddings` | the owner's `kg.sync.rebuild`, nobody else |
| each partner's knowledge | `team_kg_embeddings`, one slice per `instance_id` | the service tool `kg/sync`, for the caller's slice only |
| the commit each slice was built from | `team_kg_sync_state` | `kg/sync` |
| fast-lane sharing of owner nodes | `kg_share` | the service tool `kg/share` (admin) |
| which instance owns `knowledge_embeddings` | `kg_store_owner` | `kg.sync.rebuild --commit` claims it |

The team table is its own store in the catalog (`l1.team`). Code that reads `knowledge_embeddings`
keeps reading only the owner's knowledge; nothing changes for it.

## Install

```bash
agentloom-session init --group team     # MySQL 025 and 030, SQLite 0003 and 0008
```

Set the instance id once per checkout, in `.agentloom/instance.json` (`instance.id`) or
`$AGENTLOOM_INSTANCE_ID`. `kg.paths.get_instance_id()` reads it.

## Serve

```python
from agentloom_runtime.db import connect
from agentloom_runtime.kg import team
from agentloom_runtime.kg.retrieval import search_kg
from agentloom_runtime.service import DbTokenStore, ServicePolicy, ToolService
from agentloom_runtime.service.team_tools import team_tools

store = DbTokenStore(connect)
settings = team.TeamSettings(owner_instance="envita-builder")       # partner ceiling: internal_research
shares = team.SharePolicy(settings.owner_instance, fields=lambda: team.load_share_fields(kg_dir), connect=connect)
tools = team_tools(settings, connect=connect, shares=shares, owner_search=search_kg,
                   token_store=store, audience="envita")
service = ToolService(my_tools + tools, ServicePolicy(mode="enforce", audience="envita"), store)
```

| Tool | Effect | Scope | Does |
|---|---|---|---|
| `kg/sync` | write | `kg:sync` | replaces the caller's slice with the chunks sent |
| `kg/sync_status` | read | `kg:sync` | the commit the caller's last sync was built from |
| `kg/search` | read | `kg:read` | owner view (all slices and the owner's table) or partner view |
| `kg/read` | read | `kg:read` | with `spaces` only: one item with its whole text |
| `kg/share` | write | `admin` | a grant (expires, 30 days by default) or a revoke |
| `kg/share_report` | read | `admin` | sharing drift, and shares the ceiling withholds |
| `kg/team_remove` | write | `admin` | a partner leaves: its rows, its sync state, its tokens |

The caller's instance comes from its token (`instance_for`, by default the token's agent). An
`instance` argument is ignored. The three per-person tools refuse anonymous and service callers.

Issue a partner its token with only the scopes it needs:

```python
plaintext, row = store.issue("alice", "worker", "envita", scopes={"kg:sync", "kg:read"}, expires_days=180)
```

The plaintext is shown once; give it to the partner and keep only `row.token_id`.

## What a partner sends

`kg.team.collect_partner_chunks()` builds the set from the partner's own checkout with the same
extractors as `rebuild`, then leaves out two kinds of chunk that are not the partner's knowledge:
files the framework manages (`managed_files` entries with `owner: framework`, which includes pack
skills) and `:root` nodes. A page longer than one chunk goes in parts, cut at its headings; the parts have ids
that end in `#0001`, `#0002` and one `node_id`, so an item is shared, found and read as one. Reading joins them as
they are: a client that cuts pages itself leaves the line breaks in the parts. Text that looks like a credential is
refused here, before anything is sent. The service still checks every chunk, and the parts of a page together:

| Refusal | Why |
|---|---|
| `empty` | an empty set deletes the whole slice; send `allow_empty` to mean it |
| `too_many`, `bad_request` | over `max_chunks` (5,000), or a chunk without id or content |
| `credential` | content that looks like a key or token; the match itself is not echoed |
| `no_commit` | the set must name the Git commit it was built from |
| `stale` | `expected_last_commit` is not the commit of the slice's last sync |
| `model_mismatch` | the table holds vectors from another embedding model |
| `owner` | the owner does not sync into the team table |
| `busy` | another write of the same instance held its lock for more than 60 seconds |

Row ids are `<instance>::<chunk_id>` and content hashes are computed by the server, so two partners
with the same pack chunk id keep separate rows, and a client cannot fake "unchanged".

### The stale-clone guard

A partner who works on two machines can sync from a clone that has not pulled. Its set lacks the
newer chunks, and a plain replace would delete them. So `kg/sync` is a compare-and-swap: the client
first asks `kg/sync_status`, checks that the returned commit is an ancestor of its `HEAD` (in the
AgentLoom CLI, `git merge-base --is-ancestor`), and sends it back as `expected_last_commit`. If another
machine synced in between, the service refuses with `stale`. `force` overrides and is recorded in
`team_kg_sync_state.forced`.

The check and the write run under a per-instance lock, so two syncs that overlap cannot both pass it.
On SQLite that lock is the store's write lock: other writers to the file wait while a sync embeds.

## What a partner sees

- its own slice of the team table;
- owner nodes shared with it, at or below the partner ceiling (`internal_research` by default, at
  most `internal_ops` for a team; `private_pii` is never allowed);
- no keyword fallback: a partner search that cannot embed the query returns nothing.

Other partners' slices are invisible. The owner sees every slice and its own table; each hit carries
`instance_id`, and results are merged on `(instance_id, id)`.

### Sharing owner nodes

There are two ways to share, with three rules between them:

1. **The `share` field on a KG node** (`true`, `"team"`, `"*"`, or a list of instance ids). It is the
   lasting form: reviewed in Git and rebuilt with the graph.
2. **A `kg_share` row** (`kg/share`). It is the fast lane for "now, without a rebuild".

- **A revoke wins** over any grant, from either form.
- **A table grant expires** (30 days by default). Move it into the node's `share` field to keep it.
- **Drift is reported**: `kg/share_report` lists table grants not yet in the KG and revokes the KG
  still grants, with the fix for each.

Unclassified owner nodes count as `internal_ops` (the partition default fails closed), so under the
default ceiling an owner must classify a node before sharing it serves anything.
`kg/share_report` lists such shares under `above_ceiling`.

## One rule for everyone (`spaces`)

The view above has two gaps: the owner reads every partner's slice, and the owner's sharing list is
mostly code or a KG field. `kg.spaces` replaces both with labels in the database and the same rules for
every instance. It is off until a service passes `spaces=`.

```python
from agentloom_runtime.kg.spaces import Spaces

spaces = Spaces(connect, team=lambda: active_instances(), refuse=my_never_shared_rule)
tools = team_tools(settings, connect=connect, spaces=spaces, owner_release_store=releases,
                   token_store=store, audience="my-service")
```

| Audience | Who reads the item besides its owner |
|---|---|
| none | nobody; an item without a live label is private, also from the store's owner |
| `person:<instance>` | that instance |
| `group:<name>` | the group's current members |
| `company` | every instance of the team |

- An item is a knowledge node (`kg_node`) or a plan document of the owner's published release
  (`plan_doc`). Only its owner labels it, and the label follows the item id, not a version.
- `space/assign` first returns the items and who will read them, and writes only with `confirm`. So does
  adding a member with `space/members`, since the new member reads what the group already shares.
- Only the creator of a group changes who is in it; a member can leave. Someone who leaves loses the
  group's items, and the items they shared with it leave with them.
- `refuse(owner, kind, item_id)` returns a reason for items a deployment never shares. It is asked when
  sharing and again on every read. The partner ceiling still applies to the owner's nodes.
- If the labels cannot be read, everyone falls back to their own items.
- `kg/search` names each hit's `audience`. A reader sees the audiences that let it in, not who else reads
  the item.
- `kg/read` returns an item whole: the caller's own, or one that is shared with the caller. When several
  members share one id with the caller, `from` says whose. The partner ceiling applies as in a search. `truncated` says
  that the store itself holds only the beginning: a page of the owner that `kg.sync.rebuild` cut, or one from a client
  before 0.13. A document from the owner's published release is put together from its chunks, with a blank line where
  they meet.
- `space/list` and `space/audit` show the caller's own sharing. Every change and refusal is recorded.
- The `admin` scope runs maintenance (`kg/team_remove`); it opens nobody's private items. `kg/share` and
  `kg/share_report` are not offered: a temporary grant is `space/assign` with `expires_days`, and taking
  back is immediate.

Partners need no new token: writing uses `kg:sync`, reading uses `kg:read`.

**Limits.** These rules decide what the service returns. Whoever administers the database can read its
rows. A node that must not leave the machine carries `"share": "local"`; `collect_partner_chunks` leaves
it out, and the next sync removes a copy sent earlier. To apply the same rule to conversations, start the
session service with `--private-sessions`: an admin token then runs maintenance but cannot open another
agent's sessions or transcripts.

## Protecting the owner's table

`kg.sync.rebuild` deletes every row it did not emit, and `--reset` empties the table. Run from a
partner's checkout against the owner's database, it would erase the owner's knowledge. So the first
`rebuild --commit` claims the table for its instance (`kg_store_owner`), and every later run, dry or
not, exits 4 when its instance id is missing or different. Partners write only through `kg/sync`.

## Partition-aware `search_kg`

`search_kg(..., max_visibility=, allowed_categories=, node_ids=, lexical=True)` filters both paths:
the vector path before the top-k cut, and the keyword fallback by paging through candidates until the
list fills. `lexical=False` turns the fallback off. With no filter arguments it behaves as before.

## Design

The full design, with the alternatives considered and the decisions: Envita's
`docs/architecture/2026-12-06-agentloom-team-of-instances-knowledge-sync-design.md`, from
agentloom-runtime#33 and AgentLoom#51.

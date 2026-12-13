# Checkpoint events and explicit conversation archival

Checkpoints save a short resume point. They do not discover or upload a host's
latest conversation. `--no-archive` remains a compatible spelling of the default.

## Select the actual conversation

```bash
agentloom-session checkpoint --next "Review the migration" --no-archive
agentloom-session checkpoint --next "Review the migration" \
  --archive-host cursor --archive-ref <conversation-id> \
  --source-path /actual/ide/workspace

agentloom-session archive --host cursor --ref <conversation-id> \
  --source-path /actual/ide/workspace
```

`--path` and `--workspace` determine the memory identity. `--source-path`
selects the real IDE workspace used for transcript discovery. A conversation
reference must match exactly one discovered source for the named host. The
reader redacts it before upload. A source cannot be reassigned to another
agent or memory workspace through archival; workspace moves use the explicit
administrative remap operation.

Bulk archival requires an explicit host and source workspace. Use this only
when that entire workspace's conversations have been authorized for storage.
Do not broaden it to a parent directory to collect unrelated projects.

```bash
agentloom-session archive --host cursor --all --source-path /authorized/workspace
```

## Replay offline progress safely

Each checkpoint has an immutable UUID, its original timezone-qualified time,
and the checkpoint ID the writer observed. The service locks the session while
checking that predecessor and saving the event. Repeating an event returns the
same receipt. Reusing its ID for a different body fails.

If another host advanced the same lane, the event is saved as `history_conflict`.
It does not replace the resume point, refresh its age, or supersede current
decisions. A guarded late event for a parked or closed session is history too.
`resume`, MCP checkpoint recall, and default checkpoint reads omit those events.
`agentloom-session checkpoints` includes them with a history label. Resume and
reconcile the current state before deliberately authoring a new next action.

The spool keeps its event IDs and target sessions across lost acknowledgements.
Its predecessor chain determines replay order even when local timestamps moved
backwards. Unknown offline baselines cannot overwrite an existing head. Local
spool files and cached observations use atomic replacement and private file
permissions; keep the spool outside Git.

```bash
agentloom-session spool list
agentloom-session spool flush --json
```

## Archive storage and search readiness

Install the additive outbox schema before running the new archive writer:

```bash
agentloom-session init --group events
```

An archive write and its index event commit in the same database transaction.
If the queue write fails, the new archive write rolls back. Re-archiving an
unchanged conversation repairs a missing queue entry and remains idempotent.
Presentation changes also enqueue an updated index revision.

Run this administrative worker from a timer on the service host:

```bash
agentloom-session index-pending --limit 20 --json
```

The worker creates lexical search chunks without calling an external embedding
provider. It retries failures with backoff, reclaims expired leases, and fences
both acknowledgements and index writes. A source changed during processing
remains pending until the newer revision is processed. Queue records contain
identifiers, fingerprints and error classes; they do not contain source bodies.

Checkpoint output separates `checkpoint_state`, `archive_state` and
`search_state`. Each archived item includes its exact `index_state`. An indexed
outbox entry confirms lexical readiness; it does not claim that vectors exist.
Vector indexing remains a separate explicitly authorized operation.

## Upgrade order and compatibility

The HTTP service now reports protocol version `2`. It refuses checkpoint writes
without `event_id`, `occurred_at`, `expected_checkpoint_id` (including an explicit
null), and `check_previous=true`. This prevents an older offline replayer from
silently replacing newer progress. Other read operations remain available.

Pause checkpoint/archive writers, install the additive `events` schema and
upgrade the service, then upgrade every client before resuming writes. Keep
unavailable machines paused until they can be upgraded. The new CLI must not be
installed against a protocol-1 server. Direct database writers must be upgraded
as well; they bypass the HTTP protocol gate. Back up the database and spool
before rollout, and retain them during rollback. An old runtime does not
understand historical checkpoint metadata and must not resume writes over it.

Programmatic HTTP writers supply and retain the event fields themselves. The
local Python API preserves the unguarded signature for single-host callers;
multi-host callers must opt into the guarded event arguments. The outbox is
shared infrastructure. The [business transaction API](business-transactions.md)
provides the matching task and message integration.

## File handoff between hosts

A checkpoint records a redacted working-tree status, branch, HEAD and cached
upstream HEAD. A cached ref is not proof that a push succeeded. Publication
status remains `unknown` unless a successful push is explicitly recorded with
`checkpoint --published-head <full-sha>`. Uncommitted work is `unpublished`.
On another host, resume explicitly warns about unpublished or unknown file
handoff. Fetch the branch and obtain the actual files before continuing.
The checkpoint itself never transfers uncommitted content.

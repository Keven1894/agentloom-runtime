# Business transactions and asynchronous indexing

`memory.business_store` keeps tasks and messages in the authoritative business
database. It never imports a Git snapshot and never calls an embedding provider.
The service adapter authorizes each actor before invoking these functions.

Apply the additive `events` and `business` migration groups to a database whose
CORE task/message tables already exist. The sidecars keep optimistic versions,
idempotent mutation receipts and lexical search documents. Existing source rows
are preserved and start at version zero.

```python
from uuid import uuid4
from agentloom_runtime.db import connect
from agentloom_runtime.memory import business_store

# Retain this ID if the response is uncertain. Do not generate a new one on retry.
event_id = str(uuid4())
with connect() as conn:
    try:
        task = business_store.get_task(conn, "task-id")
        receipt = business_store.update_task(
            conn, actor="authorized-owner", event_id=event_id,
            task_id=task["id"], expected_version=task["version"],
            changes={"status": "in_progress"},
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
```

Write functions never commit for the caller. The source write, version change,
receipt and outbox event belong to one transaction. An outbox failure rolls
everything back. `TaskConflict` includes the expected and current versions;
refresh the task and reconcile before submitting a new mutation. A successful
event can be retried after later updates and still returns its original receipt.
Reusing the ID for a different actor operation or body is refused.

`send_message` and `reply_message` use the same actor-bound event receipts.
Concurrent retries create one message or reply. Only participants can reply,
unless the service explicitly grants an administrator exception. The service
resolves and authorizes the recipient; the library does not implement a team
directory or grant permission to contact anyone.

Run `business_store.index_pending(limit=20)` on the trusted service host. It
indexes current task and message text lexically in the same database. Message
draft replies are excluded. Parent-row locks and source fingerprints prevent
an old worker from replacing a newer document. Source changes during indexing
enqueue the latest revision and replay safely.

Use `enqueue_existing` explicitly during cutover to backfill existing rows in
keyset batches. It preserves their content and baseline version, registers them
as managed, and atomically queues their current fingerprints. Message batches
include only the actor's sent/received messages. Repeating a completed batch
does not create duplicate index work. The normal worker does not automatically
broaden this scope to other business data.

`business_store.search` accepts `kind`, `query`, `actor` and `limit`. Message
results are restricted to the actor's sent/received messages. Task access must
be restricted by the service adapter; the Owner adapter grants it only to its
Owner principal. Before returning a hit, search verifies it against the current
source and version. A pending or unannounced external write suppresses a stale
answer. External writers still need transactional integration to schedule new
index work; the module cannot observe arbitrary database changes automatically.

The lexical business index is separate from legacy message vector tables.
Set `AGENTLOOM_BUSINESS_READS=1` on every legacy message vector reader at cutover.
It excludes managed messages on each read, including from a warm vector cache.
Route management recall through the current business search API. Other vector
consumers must be migrated or paused before rollout. Enable vector generation only under an
explicit content and model approval. Owner acceptance does not extend sharing
or authorize outbound messages.

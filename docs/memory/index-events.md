# Queue a derived index update

Install the optional `events` migration group with
`agentloom-session init --group events`. The group supports SQLite and MySQL
and can run without session, task or message tables.

Call `enqueue(conn, kind, source_id, source_version)` in the same transaction
as the authoritative write. Supply a SHA-256 fingerprint of the source
fields that affect the index. Repeating the same fingerprint keeps the
existing job and receipt. A changed fingerprint advances the revision and
invalidates any older claim. The queue stores identifiers and fingerprints.

Use `process(prepare, connect_fn=open_db)` for a bounded manual or scheduled
run. The mapping keys are supported source kinds. Each preparer reads the
source and constructs a write callback for the claimed version. Preparation
can take place without holding the queue row. The callback receives the
index transaction's connection and writes only derived rows. Leave commit
and rollback to the queue. A preparer or callback error records its class
and schedules a retry. Workers can reclaim expired leases.

```python
from agentloom_runtime.memory.index_events import process

# prepare_article reads the source identified by the event and returns
# write_index(connection), which applies the derived rows.
results = process({"article": prepare_article}, connect_fn=open_db)
```

The queue locks the job and checks its revision, fingerprint, and unexpired
lease before calling the write callback. The derived change and success
receipt commit together. If the write raises, both roll back and the job
remains eligible for retry. Older workers cannot publish after the source
changes, the lease expires, or another worker takes over.

When withdrawing a source, call
`withdraw(conn, kind, source_id, remove_index)` within the authoritative
transaction. It records the withdrawal, invalidates claims, and calls
`remove_index(conn)` to delete the derived rows. Producers should hold
the same transaction from the source change through enqueue or withdrawal
so that entries and their authoritative source have one commit boundary.
Run workers with matching transaction rules when changing deployments.

`status(conn)` returns counts by state and error class, the oldest waiting
age and the earliest scheduled retry. A pending or running job means a
change is saved and retrieval may still lag. An indexed job means the
derived write succeeded for that revision.

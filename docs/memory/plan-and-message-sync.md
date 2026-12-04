# Plan and message embeddings: the writers (Tier 2 and Tier 3)

The in-process indexes (`memory/plan_index.py`, `memory/message_index.py`) *read* two tables. These
modules *write* them, so an adopter can populate every federated tier without writing its own ETL.

| Tier | Table | Writer | Source |
|---|---|---|---|
| 2, management memory | `message_embeddings` | `agentloom_runtime.memory.message_sync` | a messages table and its replies |
| 3, plan / provenance memory | `plan_embeddings` | `agentloom_runtime.memory.plan_sync` | a folder of Markdown plans |

Both sit on one engine, `memory/embedding_sync.py` (table spec, diff by content hash, batched embedding,
one-transaction write), and both chunk Markdown with `memory/chunking.py`, the one definition of a chunk
shared with the knowledge-graph pipeline.

## Run

```bash
python -m agentloom_runtime.memory.plan_sync    --root . [--plan-dir docs/plan] [--registry]   # dry run
python -m agentloom_runtime.memory.plan_sync    --root . --commit
python -m agentloom_runtime.memory.message_sync --root . --commit
```

- **Dry run by default.** Without `--commit` nothing is written and the table need not exist.
- `--no-embed` stores rows with null vectors (no API key needed); `--reset` deletes the current model's rows
  first; `--limit N` is for smoke tests; `--report FILE` writes the diff as JSON.
- **Embeddings** come from `memory/embedding_provider.py`: `OPENAI_API_KEY`, and `EMBEDDING_MODEL` to choose
  the model. Only changed chunks are embedded.
- **The database** is the runtime's own (`AGENTLOOM_DB_*`, a local SQLite file by default). A host with its own
  adapter calls `sync_plans(conn, layout, model=…, mysql=True|False)` / `sync_messages(conn, …)` directly.
- **Tables** are created on `--commit` (MySQL and SQLite). On MySQL, migration `002_memory_embeddings.sql`
  creates the same columns (a test checks they agree).
- The primary key is the chunk id alone, so one id holds one model's row. Changing the embedding model
  re-embeds every chunk in place.

## Plans

A plan is a Markdown file under the plans folder. Its first path segment is its **lifecycle** (`todo`,
`completed`, `learning`, `checkpoints`, `archive`; anything else is `root`). Header lines become columns:
`**Status:** …`, `Owner:`, `Date:`, `Tags:`, `Project ID:`, `Task ID:`, `Message ID:`, `Promoted To:`
(the colon belongs inside the bold: `**Status**:` is not read). A `Superseded by:` / `Closed by:` /
`Replaced by:` header line names the plan that replaces this one, and ranking reads it.

Long plans are chunked by section. A plan that fits in one chunk keeps its unsuffixed id and its exact content;
a longer one gets `<id>#0001`, `#0002`, … so adding chunks is an insert and an update, not a re-index.
`PlanLayout` changes the plans folder, the generated file names and the lifecycle names.

## Messages

`collect_message_chunks` reads `messages` (id, reporter, recipient, title, description, category, severity,
status, context, task_id, project_id, package_id, created_at, updated_at) and `message_replies` (id, message_id,
author, note, created_at, auto_generated). A message is one chunk; a reply is another when its note is at
least 80 characters, or 240 when it was generated automatically (the short ones are acknowledgements). Only a
fixed list of scalar context keys is copied into a message's text.

A deployment whose messages live in another schema passes its own source:

```python
from agentloom_runtime.memory.message_sync import MessageChunk, sync_messages

def source(conn, message_id):          # -> list[MessageChunk]
    ...

sync_messages(conn, model="text-embedding-3-small", commit=True, source=source)
```

## What was checked

Behaviour is moved, not rewritten, from the reference deployment's scripts.

- **Golden test.** `tests/fixtures/sync_golden.json` was produced by the reference deployment's *own* collectors on
  the corpora in `tests/sync_fixtures.py`; the tests require the same chunk ids and content hashes (the corpora
  include a plan split by the packing rule, a single section split by the hard maximum, excluded files, every
  reply threshold, and an empty message). Perturbing the chunk target, the maximum, the tail rule, a reply
  threshold, the lifecycle names or the diff each fails a test.
- **On the reference deployment's real data**, the two implementations produced the identical chunks: 2,488 plan
  chunks from 700 documents and 8,403 message chunks, same ids, same hashes, same metadata.

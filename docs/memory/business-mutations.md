# Transactional messages, task updates and replies

The optional business store adds event receipts, source versions and keyword
search documents to the existing CORE records. Install the `events` and
`business` migration groups for a deployment that uses this adapter. A
session-only installation can keep its existing migration groups.

Use `core_mutations.update_task` with the current task version and a stable
event UUID. Supply the application's task edit policy and identify the actor
from the authenticated principal. A version conflict requires a fresh read
before submitting the edit with a new event ID.

Use `core_mutations.reply_message` with the authenticated participant and a
stable event UUID. Retrying the same operation reads the original receipt
after checking current participation. An event ID cannot be reused with
different inputs.

Use `core_mutations.send_message` to create a message from the authenticated
actor. The caller decides who may be a recipient. The message ID is derived
from the sender and the event UUID (`message_id_for`), so a retry names the same
message and returns the first result. `category` (default `team_message`) and
`severity` (default `normal`) are stored on the message.

`core_mutations.get_task` returns a task with its managed version, the value to
pass as `expected_version`.

All three entry points commit the source record, receipt, version and index job
together. Run `core_mutations.index_pending` to build the keyword index.
`core_mutations.search` checks current access and source content before
returning indexed text. It withholds outdated search documents while a
new version is pending. The optional adapter adds no delivery service and
sends no text to an embedding provider.

## Adopting the adapter on existing data

Rows written before the adapter, or indexed under an earlier fingerprint
format, are not served by `search` until they are indexed again. Run
`core_mutations.enqueue_existing(connect, kind=..., actor=..., after_id=...)`
in keyset batches for `task` and `message` (messages: the actor's sent and
received messages only), then `index_pending`. Each row is registered at its
current version; no row is changed.

A deployment that still serves legacy message vectors
(`search_message_chunks_by_vector`) can set `AGENTLOOM_BUSINESS_READS=1`, so
vector search skips messages that the adapter manages and their possibly stale
copies are answered only by `search`.

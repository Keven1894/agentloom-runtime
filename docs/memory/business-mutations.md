# Transactional task updates and message replies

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

Both entry points commit the source record, receipt, version and index job
together. Run `core_mutations.index_pending` to build the keyword index.
`core_mutations.search` checks current access and source content before
returning indexed text. It withholds outdated search documents while a
new version is pending. The optional adapter adds no delivery service and
sends no text to an embedding provider.

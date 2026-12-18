# Preview a release from an approved Git commit

Use the release preview to check a proposed knowledge, skill, and plan catalog.
The preview reads the named commit from a local Git repository and emits a JSON
manifest and summary. The working tree, database, and embedding provider play
no part in the result.

```sh
python -m agentloom_runtime.memory.release_preview \
  --repo ./source --commit FULL_COMMIT_ID --policy ./reviewed-policy.json
```

Keep the policy in a trusted location controlled by the reviewer. Use the
SHA-256 of each approved file's exact committed bytes. At minimum, specify the
release identity, permission scope, declared embedding model and dimension,
knowledge graphs, plan paths, and approved hashes.

```json
{
  "instance": "demo",
  "repository": "example.invalid/catalog",
  "branch": "main",
  "permission_scope": "demo-readers",
  "embedding_model": "fixture-model",
  "embedding_dimensions": 2,
  "graphs": {"domain-knowledge": "graphs/domain.json"},
  "plans": ["docs/plan/todo/sample.md"],
  "approved_source_hashes": {
    "graphs/domain.json": "REPLACE_WITH_APPROVED_SHA256",
    "docs/plan/todo/sample.md": "REPLACE_WITH_APPROVED_SHA256"
  }
}
```

List any Markdown referenced by a graph in the approved hash map as well.
Use `relationship_paths` for separately approved JSON files containing
explicit edges. The preview checks edge endpoints against the catalog's
declared graph nodes. A release requires nonempty knowledge and plan layers.
Use `required_rows` with explicit IDs by layer when an independently verified
inventory needs to be covered, including the first release.

Pass `--previous previous-manifest.json` to check changes against the prior
manifest exported by a trusted caller. Deletions require an explicit
`approved_deletions` entry for the corresponding layer and ID. Both
`required_rows` and `approved_deletions` use the keys `knowledge` and `plans`.
A legacy manifest can supply an inventory. Reuse eligibility also requires a
known schema version and matching model, dimensions, chunking and permissions.
A manifest stored before `schema_version` and `embedding_policy_fingerprint`
were recorded, with exactly the version-1 fields and row layout, counts as
version 1 (`manifest_schema_version`), so an existing release keeps its vectors
reusable after an upgrade; every reused row is still checked against its
content hash.

`reusable_if_valid` counts matching row identities and body hashes with
compatible provenance. A publisher must still validate any stored vector
before using it. Preview never reads vectors or sends source text to a model.
An omitted or empty `embedding_approved_paths` grants no external processing.
The summary counts rows that would need approval, and counts approval gaps
that become relevant if a potential reuse fails. Use
`revoked_permission_fingerprints` to refuse a withdrawn permission scope.

The content fingerprint excludes the commit ID so that an unrelated commit
can leave the release unchanged. For publication, a later trusted publisher
must independently verify the remote ref and its approval process before
taking action on this manifest.

## Activate a reviewed release

For a new or disposable SQLite or MySQL store, install the release tables with
`agentloom-session init --group owner`. Run `agentloom-session init --group owner --status`
to inspect the migration ledger. An older or partially initialized release
schema requires a separate adoption review before applying this group.

Keep the policy and the protected remote configuration under operator control.
Fetch the approved objects into the local checkout before running the publisher.
From the trusted runtime environment, run

```sh
python -m agentloom_runtime.memory.release_publisher \
  --repo ./source --policy ./reviewed-policy.json \
  --remote-url https://example.invalid/catalog.git --embedding-mode disabled
```

Use the same command for a manual run, scheduled reconciliation or a webhook
wakeup. The publisher resolves the configured branch directly from the trusted
remote and verifies ancestry using the local objects. Webhook payloads carry
no authority over the target commit. A missing object or a changed head stops
the candidate. Use the protected branch's actual HTTPS or SSH URL. For local
rehearsals, a `file://` URL can name a bare test repository.

- `disabled` publishes the catalog without vectors and performs lexical reads.
- `reuse-only` publishes with verified vectors from the active release. A
  missing or invalid vector blocks activation.
- `scoped` reuses verified vectors and generates missing ones only from paths
  listed in `embedding_approved_paths` with approved committed hashes. The
  publisher checks all missing rows before calling the provider and checks
  the head, permission and generation again before each batch.

The publisher reports its candidate commit, changes and vector counts. A
`ReleaseConflict` carries `retryable`: it is false when another attempt cannot
succeed without a person (the trusted history diverged, the registered source
identity differs, or the permission scope was revoked) and true for a moved
head or a concurrent publisher. The
store reads the staged manifest and rows back before atomically switching the
pointer. Repeating an unchanged publication uses the stored vectors. Tests
and offline integrations can inject a trusted resolver and provider through
`publish_release` without making network calls.

Set `owner_release_store` on `team_tools` to enable versioned catalog reads.
The owner's `memory/search_published` tool searches knowledge, skills and plans
from one release. Team knowledge lookups retain their existing sharing limits.
Supply `release_query_embed` only for deployments authorized to send queries
to that provider. It receives the pinned model and can be called once per query
per request. Lexical mode needs no provider.

To integrate another authorized reader, open `owner_release_request` around
the entire request. Pinned reads check current revocations on every access.
Use `ReleaseStore.rollback` with the failed release's expected state to
quarantine it and restore an eligible predecessor. Activate only after the
version-aware readers are configured. Once activated, the legacy knowledge
and plan embedding writers refuse writes even if rollback clears the pointer.

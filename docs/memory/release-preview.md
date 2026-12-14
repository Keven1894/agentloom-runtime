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

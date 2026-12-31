# Changelog

## 0.14.0 — 2026-12-30

### Changed
- **`agentloom-team notify` and `reply` take two texts and send both a message and an email.** `--context` is the complete
  hand-off for the teammate's agent, `--summary` the short email for the teammate; one missing, both the same, or a summary
  over 2,000 characters is refused. `notify` used to mail first and send one text to both, so a failure left an email without a
  message; `reply` and `send` never mailed. Now the message comes first, and the email carries its id. `send` is another name
  of `notify`, `--body` of `--context`. `--email-message-id` and `--idempotency-key` are gone: the same command again does not
  send twice.
- **To do for a team whose computers have no mail account:** set `AGENTLOOM_TEAM_EMAIL=off`, or `send` and `reply` refuse.

### Added
- When the email fails, a note `[email not sent]` under the message tells the other side; `agentloom-team resend` sends it later,
  and `check` reminds the sender.

## 0.13.0 — 2026-12-30

### Added
- **`agentloom-team-server`: a team's server on an empty Ubuntu machine** (24.04 or 26.04), new package `agentloom_runtime.teamserver`,
  new extra `server`. One settings file (`team.toml`) names the team, the domain, the mailbox and the members; `install` adds
  MySQL and Caddy, creates the database, starts the tool service, the session service and the web page behind HTTPS, and
  schedules backups and an hourly check that mails the contact when something needs attention; a slip in `team.toml` stops
  neither them nor the running services. Run it again and it changes only what differs. It waits for the public certificate,
  and for a new machine that is still installing its own updates. `check` lists what works and what does not;
  `upgrade VERSION` backs up first and goes back if the new version does not answer; `member add | invite | remove | revoke`,
  `backup | restore-test | restore`, `reindex`. Details: `docs/service/team-server.md`; the guide for people is in the
  AgentLoom manual. Every change of this repository is tried by installing it on an empty machine (`tests/from_zero`).
- **Members register their own computers** (`device/enroll_start`, `enroll_finish`, `list`, `revoke`): a code goes to their
  email address, and each computer gets its own tokens. The answer is the same for a name that does not exist. A member is
  told about each new computer, and two weeks before its access ends.
- **The server half of `agentloom-team`**: `messages/check`, `mark_seen`, `inbox`, `send`, `reply` and `directory/list`. 0.12
  had only the command.
- **A web page for the phone**: sign in with an emailed code; search, where your work stopped, messages, sharing, computers.
  No script, nothing loaded from elsewhere.
- `session.store.stopping_points`, `session_progress`: an agent's own lines of work and what was saved in each, for a page that
  shows them. The page shows each member their own only.
- **Search by words** (`embedding_model = "keywords"`, `kg.words`): a team store that needs no provider and sends no text out.
  A question is cut into words in any script, and rare words count for more. `kg.team.reindex` changes between words and an
  embedding model; until it has run, `search_team` with `spaces` goes on by words instead of finding nothing.
- **`kg/read`: one item with its whole text**, the caller's own or one that is shared with the caller, on services with
  `spaces`. `kg/search` returns excerpts, so there was no way to read what a colleague shares. An item that is not shared
  gets the same answer as one that does not exist. The phone page shows items the same way, by title.
- Migrations `031_team_server.sql` and `0009_team_server.sql`, group `server`.
- `service.mcp_http.client_address`: the caller's address behind a proxy on the same machine.
- `db.dialect.retry_deadlock`: run a transaction again when MySQL ended it to break a deadlock.

### Changed
- **`agentloom-session resume` in an empty lane names the lanes where the same person worked in this repository**, with the
  next action of the newest and the command that continues it. With one lane per computer, a new computer used to say "No
  previous session found". The MCP tool `session_get_checkpoint` does the same. `--json` still prints `null`. Work saved
  under another operator is found too when nobody named one here and this computer's login name was taken instead.
- `resume` in a computer's own lane says when the person worked on another computer later, and how to continue that.
- **`resume` tells what this computer did before it was registered with a session service**: the last checkpoint in its own
  SQLite file, until the service has one. The service does not know that work, and the operator's name usually changes with
  the registration, so it could not be found any more.
- `kg/search` names an item once, by its best part, and its excerpt starts where the question's words are instead of always at
  the beginning. With `spaces` each hit has `kind`, and `whole` when the excerpt is certainly all of the item.
- A `kg/sync` may be 32 MB instead of 4: it carries everything an instance knows. `service.mcp_http` reads more than 4 MB only
  from a caller whose token is valid.
- `search_team` embeds the question with the team's own `embedding_model`, the one its rows were embedded with, instead of
  the process's `EMBEDDING_MODEL`. A deployment where both are the same sees no difference.
- `Spaces.overview` names the group's id (`audience_id`) with each share: two groups may have one name.
- **While the session service is away, a command that was to change something fails** (`open`, `park`, `close`, `title`,
  `alias`, `archive`, `spool flush` and the maintenance commands, exit 1). They warned and exited 0, although nothing had
  happened. Commands that only read still warn and exit 0, and `checkpoint` still keeps the checkpoint.
- `agentloom-team` and `agentloom-session` say what to do when a computer's access was stopped or is over.
- `agentloom-team check` prints the server's notices, such as that this computer's access ends soon, and how to answer and to
  end a conversation that waits for you. On a server without messages it says so and succeeds.

### Fixed
- **Windows: all commands and the session MCP server read and write UTF-8 through pipes.** They used the encoding of the
  country, and assistants and editors talk to them through pipes: when a checkpoint held one character outside it, such as
  `→` or Chinese, `agentloom-session resume` ended with an error and the MCP server gave no answer. A terminal keeps its own
  encoding and shows `?` for what it does not have. What Git prints (branch and file names) is read as UTF-8 too. So a folder without a remote whose name is not plain
  ASCII gets another key there. Work saved before is under the old one, which `resume` printed as `workspace:`; pass it with
  `--workspace` to see that work. Commands that the runtime prints say `py -3` there, not `python3`.
- `agentloom-team` says why it cannot reach the server; it named only the kind of error. When the server is out of order it
  says that, instead of printing the server's page.
- **`agentloom-session doctor` on a computer that uses a session service asks the service.** It looked for a database, which
  such a computer does not have, and called that the cause. It is the command that rule files name for a `resume` that fails.
- **A checkpoint is kept on the computer in every kind of outage.** Only a refused connection counted. When the session
  service was stopped behind its web server (`502`), when its database was, or when another page answered in its place, the
  checkpoint was lost, and the caller saw `error: error` or how the service connects to its database. The service now answers
  `503`, with the reason in its own log only, and the client takes every `5xx` as an outage. A mistyped address or token is an
  error that says so.
- An error on a MySQL connection that the server ended names its cause. Rolling back raised an empty `InterfaceError` instead.
- **A partner's pages arrive whole.** `collect_partner_chunks` sent the first 6,000 characters of a page and dropped the rest
  without a word, and for a page of fewer than 30 characters (a full sentence in Chinese) it sent the node's description
  instead. Now a long page goes in parts that share its `node_id` and are the page again when they are joined
  (`memory.chunking.split_exact`), and a short one as it is. A node named by its `title`, as AgentLoom writes them, is also
  shown by it, not by its id. The next `agentloom kg sync` rewrites these rows. The owner's own store (`kg.sync.rebuild`) is
  built as before.
- `collect_partner_chunks` refuses text that looks like a credential, so it is not sent at all. The service checks as before,
  now also across the cuts of a long page.
- **Two people who write at the same moment no longer get "Deadlock found".** `run_mutation` (messages, tasks) and `Spaces`
  (shares, groups) repeat the transaction, as MySQL asks callers to.
- The release scanner exempts reserved example addresses (`example.com`, `.net`, `.org`) by themselves, not the whole line
  they stand on.

## 0.12.0 — 2026-12-26

### Added
- **`agentloom_runtime.workflow`: workflows in which code decides and models of different vendors judge.** One `Engine`
  asks a role for JSON in a fixed shape. It refuses a worker and a reviewer of the same model family, runs a leak check
  on every text before it is sent, writes each request before sending it, reuses an answer it already paid for, and
  stops before a call that could pass the limit per run or per month. `BlockMemory` keeps accepted results per block of
  text so that code repeats them; `work_and_review` runs the rework loop and never turns "undecided" into "passed";
  `require_approval` ties a named person's yes to exactly the content they saw; `run_isolated` runs a package's tests
  without keys, network or the user's files. Command: `agentloom-workflow check|spent|show|approve`. New optional
  extra `workflow` (the three vendor SDKs). Details: `docs/workflow/workflow-engine.md`.
- **`agentloom-team`: messages and shares on a team's server, from any instance**, without a model: `check` (everything
  new, in any status, and who waits on whom), `seen`, `inbox`, `directory`, `send`, `reply`, `notify` (email, then the
  same text to the person's agent), and `share list|give|take|private|domain|group-*|log`. A share is shown first and
  written only with `--yes`. Details: `docs/memory/team-command.md`.

## 0.11.1 — 2026-12-25

### Fixed
- **A share refused by the visibility ceiling is recorded**. `space/assign` checked the ceiling before the sharing rules,
  so that refusal left no row in `sharing_audit`, and it hid the more useful reasons: an item that is not the caller's,
  or one the deployment's `refuse` rule holds back. The ceiling is now checked last, inside the recorded change
  (`Spaces.assign(check=...)`). What is refused does not change.

## 0.11.0 — 2026-12-25

### Added
- **Share an item with a person, a group or the company, under one rule for every instance**
  ([#60](https://github.com/Keven1894/agentloom-runtime/pull/60)). `kg.spaces.Spaces` keeps audiences in the
  database (migrations `030_sharing_spaces.sql` and `0008_sharing_spaces.sql`, group `team`). An item without a live
  label is private to the instance that wrote it, also from the store's owner. `team_tools(spaces=...)` adds
  `space/create`, `space/members`, `space/archive`, `space/assign`, `space/list` and `space/audit`; a grant shows what
  it exposes and writes only with `confirm`, taking back is immediate, and every change and refusal is recorded.
  `kg/search` names each hit's `audience` and finds the owner's published plan documents that were shared. Reading
  fails closed. Without `spaces=` nothing changes. Details: `docs/memory/team-of-instances.md`.
- **`"share": "local"` on a KG node keeps it on the machine**: `collect_partner_chunks` leaves it out, and the next sync
  removes a copy sent earlier.
- **`agentloom-session-service --private-sessions`**: an admin token runs maintenance but cannot read or change another
  agent's sessions or transcripts.

## 0.10.1 — 2026-12-17

### Fixed
- **A release stored before `schema_version` keeps its vectors reusable, and conflicts say whether to retry**
  ([#58](https://github.com/Keven1894/agentloom-runtime/pull/58)). `release_preview.manifest_schema_version` reads a
  manifest without `schema_version` and `embedding_policy_fingerprint`, but with exactly the version-1 fields and row
  layout, as version 1, so the preview and `publish_release` reuse its verified vectors instead of requiring every
  row to be embedded again; each reused row is still checked against its content hash, and any other unversioned
  layout stays unknown. `ReleaseConflict` takes `retryable` (default true); diverged history, a different registered
  source and a revoked scope raise it with `retryable=False`, and `require_publishable` reports the source and state
  cases separately.
- **`agentloom-session-service --device-lane-agent AGENT`** (repeatable; `'*'` for every agent) opts agents into
  device default lanes from the command line ([#56](https://github.com/Keven1894/agentloom-runtime/pull/56)). The
  0.10.0 service supported `device_lane_agents` only when it was constructed in Python, so a deployment started from
  the console script could not turn the feature on.

### Added
- **Send messages, read a task's version and index existing rows through the business adapter**
  ([#57](https://github.com/Keven1894/agentloom-runtime/pull/57)). `core_mutations.send_message` creates a message
  under the same receipt, version and index-event transaction as task updates and replies; the message ID is derived
  from the sender and event UUID (`message_id_for`), and a retry recorded with the earlier request-body receipt is
  still recognised. `core_mutations.get_task` returns a task with its managed version.
  `core_mutations.enqueue_existing` queues existing tasks and the actor's messages in keyset batches so rows written
  before the adapter, or indexed under an earlier fingerprint, become searchable again without being changed. With
  `AGENTLOOM_BUSINESS_READS=1`, `search_message_chunks_by_vector` skips messages the adapter manages, so their vector
  copies cannot serve stale text.

## 0.10.0 — 2026-12-15

### Added
- **Session participation modes (`active` / `incognito` / `dormant`), side-effect-free peek, and workspace pinning**
  ([#53](https://github.com/Keven1894/agentloom-runtime/pull/53)). `AGENTLOOM_SESSION_MODE` and the machine-wide switch
  file (`AGENTLOOM_SWITCH_FILE`, default `~/.agentloom/session-switch.json`) compose monotonically so stricter modes
  always win; unknown or malformed settings fail closed to `dormant`. In `incognito`, CLI and MCP reads stay strictly
  side-effect-free (no host heartbeat, no spool writes, lexical-only search with zero external query embedding calls)
  and write commands are refused; in `dormant`, CLI sends no requests and the MCP server advertises an empty tool list.
  `AGENTLOOM_WORKSPACE` pins the session workspace key independently of the current working directory. Details:
  `docs/memory/session-modes.md`.
- **Optional server-resolved device default lanes (`dev/<stable-device-id>`)**
  ([#54](https://github.com/Keven1894/agentloom-runtime/pull/54)). Agents opted into `device_lane_agents` resolve
  omitted lanes server-side from the authenticated token's stable device identity (`dev/<id>`), while explicit lanes
  (including explicit `default`) always take precedence and non-opted-in agents keep shared `default` unchanged.
  Unmapped or missing device identities fail closed (`device_identity_required`), host renames and token rotations
  preserve the same lane, offline checkpoints pin the resolved lane in the local spool so replay never switches lanes,
  and `checkpoint_capabilities` only reports concrete default lane scope for authorized callers. Details:
  `docs/memory/device-default-lanes.md`.

### Changed
- `agentloom-session resume --peek` no longer writes observed head metadata to the local spool, and `present` is no
  longer classified as read-only while `archive-status` is allowed in `incognito` read-only mode.

## 0.9.0 — 2026-12-14

### Added
- **Which device token wrote each checkpoint and transcript** (#40). Migration 026 (MySQL) adds a nullable
  `source_token_id` to `session_checkpoints` and `session_transcripts`; 0004 (SQLite) adds it to
  `session_checkpoints`. The session service fills it from the authenticated principal for `checkpoint` and
  `store_transcript` and drops any value a client sends; direct-database clients and history stay NULL. The
  column is part of an INSERT only when a value is given, so an unmigrated database still accepts every other
  writer. `resume` and `session_get_checkpoint` return `provenance` on the last checkpoint (`{"source": <token note>,
  "revoked": bool}`, or `{"source": "unknown"}`) and print `recorded on: <device>  (reported as <host> / <ide>)`. The
  token must belong to the same agent: another agent's device names are never resolved. Provenance is shown, never a
  filter. No foreign key, so a revoked or purged token does not hide the history it wrote. Apply 026 before deploying a
  stamping service.
- **Guarded checkpoints: two devices that resume the same checkpoint no longer overwrite each other**
  ([#44](https://github.com/Keven1894/agentloom-runtime/pull/44)). A guarded write carries a stable event UUID (which
  becomes the checkpoint id), a timezone-aware `occurred_at` and the checkpoint the client observed
  (`expected_checkpoint_id`; an explicit null is a verified empty session, an omitted value is unknown). The store serialises
  competing events on the session row: only the first event whose predecessor is the current head advances progress and the
  session's activity; a late event stays visible as a historical conflict and changes neither; retrying an exact body
  returns the original checkpoint id and keeps the first writer's provenance. The event metadata lives in `payload_json`, so
  there is **no new migration beyond 026**; `checkpoint_storage_ready()` checks that `source_token_id` exists. Direct
  clients can use the same rules on SQLite and MySQL.
  - *Service.* Protocol version 2 adds the authenticated, service-only `checkpoint_capabilities` operation (service support,
    storage readiness, enabled policy, the agent's strict policy) and `get_checkpoint`. A compatible service still accepts
    older clients by default. `agentloom-session-service --guarded-agent AGENT` (repeatable; `'*'` for every agent) requires
    the guarded protocol for that agent's sessions, admin writes included. Direct database clients bypass this HTTP policy:
    upgrade or retire them before enabling strict mode.
  - *Client.* A normal `resume` remembers the observed head per service, agent, operator, workspace and lane (a peek does not).
    A guarded write is journaled in the local spool before it is sent; `agentloom-session spool flush` replays it against the
    pinned service, session and predecessor. An entry without a verified binding, or after a change of service URL or session,
    stays for review; an authentication failure keeps the event. A client that requires a guarded write stops when support
    cannot be established instead of silently retrying through the old path; `checkpoint --legacy-checkpoint` is the deliberate
    way to write unguarded to an older service.
  - *Reading.* `agentloom-session checkpoints --include-history` and MCP `session_get_checkpoint` with `include_history: true`
    show the checkpoints kept as conflicts. `checkpoint --published-head COMMIT` records a push the caller has confirmed.
  - Deploy order: upgrade the service and apply migration 026 first, check clients and queued entries, then enable strict
    mode. Details: `docs/memory/session-service.md`, "Guarded checkpoints".
- **Inspect migrations without writing, and reject an ambiguous cutoff**
  ([#43](https://github.com/Keven1894/agentloom-runtime/pull/43)). `db.migrate.inspect_migrations(connection, group=None)`
  reports pending, applied, changed and missing migrations and unrecognized ledger filenames without creating the ledger or
  running SQL, so it works on a read-only connection and on an untouched database (`status()` still creates its
  bookkeeping table). It reports ledger evidence only; it does not certify the live schema or adopt unknown records.
  `select_through(migrations, through)` is the one resolver behind `apply_migrations(..., through=...)`: an exact filename or
  a unique prefix works as before, an ambiguous prefix (two files with one number) is refused, with the matching names,
  before any ledger or DDL. No existing script or checksum changed. Details: `docs/memory/migration-preflight.md`.
- **A transactional queue for derived index writes**
  ([#45](https://github.com/Keven1894/agentloom-runtime/pull/45)). Migration 027 (MySQL) and 0005 (SQLite) are in the new
  `events` group, which `agentloom-session init` does not apply unless asked (`--group events`); the queue needs no
  session, task or message table. **Explicit transcript archives need it** (#47: they enqueue their lexical indexing in
  the same transaction as the archive write); a deployment that only writes checkpoints does not. `memory.index_events` offers `enqueue` (a source
  fingerprint, inside the producer's own transaction), `process` (a bounded manual or scheduled run in which a worker
  prepares changes outside the queue transaction, then commits the derived rows and the receipt together after checking the
  revision, fingerprint and unexpired lease), `withdraw` (records the withdrawal, invalidates claims and removes derived rows
  in one transaction) and `status` (counts by state and error class, the oldest waiting age, the next retry). A stale worker
  can no longer publish after the source changed or its lease expired. The queue stores identifiers and fingerprints, never
  source text. Details: `docs/memory/index-events.md`.
- **Preview a release from an approved Git commit**
  ([#46](https://github.com/Keven1894/agentloom-runtime/pull/46)).
  `python -m agentloom_runtime.memory.release_preview --repo DIR --commit FULL_COMMIT_ID --policy FILE` reads the approved
  blobs of a full local commit, verifies their SHA-256 against a reviewer-controlled policy, and builds a content-free release
  manifest and diff from the existing knowledge and plan chunkers: new, changed and removed rows, possible vector reuse and
  permission gaps. It refuses missing sources, invalid relationships, duplicate ids, incomplete required coverage, unapproved
  deletions and revoked permission scopes (`--previous` compares with an earlier manifest). It has no publication, database or
  embedding step, never reads vectors, and an empty `embedding_approved_paths` grants no external processing. Details:
  `docs/memory/release-preview.md`.
- **Activate and roll back reviewed catalogs**
  ([#50](https://github.com/Keven1894/agentloom-runtime/pull/50)). The optional `owner` group adds release, staging,
  and pointer tables in MySQL migration 029 and SQLite migration 0007. The publisher resolves a trusted Git branch,
  verifies the reviewed candidate, and switches the active pointer only after readback. Authenticated catalog queries
  use a single release per request. Once activated, the controlled path fences legacy knowledge and plan writes.
  Embeddings are disabled by default, with explicit reuse-only and approved-scope modes. See `docs/memory/release-preview.md`
  for adoption, permission checks, and rollback.
- **Retry task updates and message replies safely**
  ([#51](https://github.com/Keven1894/agentloom-runtime/pull/51)). Apply `events` and the optional `business` group
  (MySQL 028 or SQLite 0006) when using the CORE adapter. The adapter commits a version, receipt, and index event
  with the source mutation, checks current permissions before replay, and withholds stale search documents until
  indexing catches up. Session-only deployments need neither group. See `docs/memory/business-mutations.md`.

### Changed
- `agentloom-session checkpoint` and `checkpoint --auto` save summary state only.
  `--no-archive` remains accepted for existing scripts. `--cite` records a reference
  without importing a transcript, and `transcripts` in checkpoint JSON is now always
  empty. Upgrade any client
  that previously archived transcripts during checkpoints, or run it with `--no-archive`.
- `agentloom-session archive` requires an IDE host, conversation ID and source workspace.
  Explicit archives need the `events` migration and an updated service for remote writes.
  Use `index-pending` and `archive-status` for lexical indexing and status.
- **The checkpoint protocol of the session service is version 2** (#44; `SERVICE_VERSION`). A client that checks capabilities
  needs a service that answers `checkpoint_capabilities`; the service still accepts version-1 clients unless strict mode is
  enabled for their agent.
- **Git handoff state is no longer guessed.** When `git status` cannot be read, a checkpoint's working-tree summary is
  `unknown` (it used to read as clean) and `VcsState.uncommitted_changes` is `None`; a clean tree alone leaves publication
  unknown, and a dirty tree reports unpublished changes (#44).
- The knowledge-graph extractors (`extract_domain_behaviors`, `extract_domain_skills`, `extract_domain_docs`,
  `extract_builder_*`, `extract_domain_knowledge`) take an optional `build_content` argument so a release preview can read
  committed bytes; the default is the previous behaviour and no existing test changed (#46).
- README ecosystem table: AgentLoom v3.9.1, the reference instance, and the UCGIS workshop repo marked as a
  frozen teaching instance.

### Fixed
- `agentloom-session init` and `doctor` accept the registered optional migration groups, including `events`,
  `business`, and `owner`. `init --status` inspects the selected group without creating a ledger.
- **A client on Windows could not `resume` against a session service** (found in the unreleased guarded-checkpoint work,
  #44). `Spool._write` renamed its temp file while the file was still open, which Windows refuses (`WinError 32`) and POSIX
  allows. The spool writes on every remote `resume` (the observed head) as well as for an offline checkpoint, so every guarded
  flow failed on Windows. The rename now happens after the file is closed. The release-preview tests no longer depend on the
  machine's `core.autocrlf` or on symlink rights (they hashed CRLF bytes that Git then stored as LF).

## 0.8.1 — 2026-12-12

### Fixed
- `kg.team.sync_instance`: two concurrent syncs with the same `expected_last_commit` could both commit,
  leaving a slice that matched neither and a wrong `chunk_count` (#37). The version check and the write
  now run under a per-instance lock (`GET_LOCK` on MySQL, the write lock on SQLite), which `remove_instance`
  also takes. A sync that cannot get the lock is refused as `busy`. On SQLite other writers to the store
  wait while a sync embeds.

## 0.8.0 — 2026-12-07

A team of instances: partners share curated knowledge through the owner's service, with a token and
no database credential (agentloom-runtime#33). Guide: `docs/memory/team-of-instances.md`.

### Added
- **`kg.team`**: a separate team table (`team_kg_embeddings`, one slice per `instance_id`, row id
  `<instance>::<chunk_id>`), its sync state, and the `kg_share` table. `sync_instance` replaces only the
  caller's slice and refuses an empty set, credential-like content, a set without a commit, a stale clone
  (compare-and-swap on the last commit; `force` is recorded), and a second embedding model.
  `search_team` serves the owner view (everything, attributed) and the partner view (its own slice plus
  owner nodes shared with it, at or below a partner ceiling, `internal_research` by default and never
  `private_pii`; no keyword fallback). Sharing has two forms, the node `share` field and expiring
  `kg_share` grants; a revoke wins and drift is reported. `collect_partner_chunks` builds a partner's set
  without framework-managed files and `:root` nodes.
- **`service.team_tools`**: `kg/sync`, `kg/sync_status` (scope `kg:sync`), `kg/search` (`kg:read`),
  `kg/share`, `kg/share_report`, `kg/team_remove` (`admin`). The caller's instance comes from its token,
  never from the arguments. `kg/team_remove` deletes a partner's rows and sync state and revokes its tokens.
- **Migration group `team`**: MySQL `025_team_kg.sql`, SQLite `0003_team_kg.sql`
  (`agentloom-session init --group team`).
- **`kg.store_owner`**: `kg.sync.rebuild --commit` claims `knowledge_embeddings` for its instance, and
  every later run against a table claimed by another instance (or with no instance id) exits 4 before
  touching the table, so a partner's checkout cannot erase the owner's knowledge.
- `kg.paths.get_instance_id()` (`$AGENTLOOM_INSTANCE_ID`, else `instance.id` in the manifest) and
  `framework_managed_paths()`.
- `memory.embedding_sync`: an optional `scope` (column → value) confines the diff, the delete and
  `reset` to one slice of a table; `apply_diff(commit=False)` lets the caller add statements to the same
  transaction.

### Fixed
- **`search_kg` keyword fallback ignored partitions.** `search_kg` now takes `max_visibility`,
  `allowed_categories` and `node_ids`, and applies them to the vector path (before the top-k cut) and to
  the keyword fallback (paging until the list fills); `lexical=False` turns the fallback off. With no
  filter arguments it behaves as before.
- `kg.sync.rebuild`: a failed apply raised `NameError` (`backup` was undefined) instead of reporting the
  rollback.

## 0.7.1 — 2026-12-04

Housekeeping found by an outside evaluation of the 0.6 line. No behaviour change for code that
already worked.

### Added
- `agentloom_runtime.__version__`, read from the installed package (AgentLoom has had one all along).

### Fixed
- **`python -m agentloom_runtime.service.mcp_http` and `python -m agentloom_runtime.kg.sync.rebuild`
  printed a `RuntimeWarning`** ("found in sys.modules after import of package ... prior to execution").
  Their package `__init__` imported the module that `python -m` then runs. The names
  (`ToolService`, `Unauthorized`, `serve`, `rebuild_main`, `validate_main`) still import as before; they
  load on first use.
- The ecosystem table in the README listed co-agenticOS 1.1.0 and AgentLoom 3.3.0; it now lists the
  current releases and the reference instance.

### Fixed (CI)
- **The `oss-scan` job had been failing on every push** since the migrations moved into the package
  (0.3.0): it scanned a top-level `migrations/` folder that no longer exists, so the release gate
  never ran to completion. The migrations are under `src/`, which is scanned, so the stale line is gone.

### Changed
- `pyproject.toml` declares the licence as the SPDX string `license = "MIT"` (build requirement
  `setuptools>=77`). The old `license = { text = ... }` table is deprecated and setuptools stops
  accepting it on 2027-02-18.

## 0.7.0 — 2026-12-04

The plan and message writers. The in-process indexes have read the `plan_embeddings` and
`message_embeddings` tables since 0.5.0; this release adds the code that fills them, so an adopter can
populate all four federated tiers without writing its own ETL.

### Added
- **`memory.plan_sync`** (Tier 3): chunks a folder of Markdown plans by section, reads their header fields
  and lifecycle, and keeps `plan_embeddings` in line with it. `python -m agentloom_runtime.memory.plan_sync`.
  `PlanLayout` sets the plans folder, the generated file names and the lifecycle names; `--registry` also
  writes `plan_registry.json` and `.md`.
- **`memory.message_sync`** (Tier 2): one chunk per message and per reply long enough to keep, written to
  `message_embeddings`. `python -m agentloom_runtime.memory.message_sync`. The default source reads a
  `messages` / `message_replies` schema; any other schema passes its own `source` callable.
- **`memory.embedding_sync`**, the engine under both: a table spec with MySQL and SQLite DDL, the diff by
  content hash, batched embedding of only the changed chunks, and one-transaction deletes and upserts that
  roll back on any error. Dry run by default; `--commit`, `--reset`, `--no-embed`, `--limit`, `--report`.
- **`memory.chunking`**: the section-aware Markdown chunker (`chunk_markdown`, `chunk_id`, the contextual
  variant), the one definition of a chunk shared by the knowledge-graph, plan and document pipelines.
- `docs/memory/plan-and-message-sync.md`.

### Verified
- **Same chunks as the reference deployment.** A golden file produced by that deployment's own collectors
  on a fixed corpus is checked in CI (a plan split by the packing rule, a section split by the hard maximum,
  excluded files, every reply threshold, an empty message). On that deployment's real data the two gave
  identical ids, content hashes and metadata: 2,488 plan chunks from 700 documents, and 8,403 message chunks.
- A migration-agreement test: `002_memory_embeddings.sql` and the writers' DDL name the same columns.

### Not changed
- The reference deployment keeps running its own scripts. Moving it onto these modules is its decision.

## 0.6.2 — 2026-12-04

**About 0.6.1:** there is no 0.6.1 release. A release tagged v0.6.1 was created by mistake on the
0.6.0 code, before this fix was merged. It was withdrawn from GitHub within minutes, but Zenodo
had already archived it (10.5281/zenodo.24838458). That archive is identical to 0.6.0. Do not
cite it; cite 0.6.0 or 0.6.2.

### Fixed
- **A configured but uninitialized session store gave a traceback.** Running `agentloom-session resume`
  (or any other command) before `agentloom-session init` failed with
  `sqlite3.OperationalError: no such table: agent_sessions`. A newcomer hits this first on a fresh clone,
  where `.agentloom/local.db` is git-ignored.
  - Every command now says the schema is missing, names the table, and says to run
    `agentloom-session init`. The exit code is 2.
  - Other database errors surface as before. The MySQL form (error 1146) is recognized too.
  - Found by rehearsing a fresh clone of the AgentLoom reference instance.

## 0.6.0 — 2026-12-03

The service shell: a deployed agent can let other agents, people and apps call its tools
over a network, knowing who is calling and what each caller may do. The reference
deployment runs its MCP server's caller checks on this release, in observe mode first.

### Added
- **The service shell** (G4): `agentloom_runtime.service`, for a deployed agent that lets other agents,
  people or apps call its tools over a network.
  - `service.auth`: caller tokens with a **caller class**, an **audience** (a token for one service is
    refused by another) and scopes; hashed at rest, compared in constant time; `authenticate`,
    `rotate` (issue before revoke), `check_identity`; memory and database stores through an injected
    connection. `import_legacy` stores the hash of an existing plaintext token, so a deployment can
    stop storing plaintext without its callers changing anything.
  - `service.policy`: every `Tool` declares its effect (`read` / `write` / `external`), whether it serves
    per-person data, and its scopes; `CallerRule` per caller class; `ServicePolicy` decides each call and
    audits it, in **observe** mode (`would_deny`, the call runs) or **enforce** mode. The master/follower
    effect gate applies in both modes. `caller_for` turns a principal into a retrieval `Caller`.
  - `service.mcp_http`: MCP (JSON-RPC 2.0) over HTTP with the standard library: bearer token or a token
    argument, 401 without a reason, `/health`; the `agentloom-server` console script.
  - Migration group `service`: `024_service_auth.sql` (MySQL) and `0002_service_auth.sql` (SQLite), the
    `service_tokens` and `service_audit` tables.
  - Tested on a sample service: an unscoped caller is refused per-person data and writes, and a side
    effect is gated on a follower; each check is also shown to be needed (the test fails without it).

## 0.5.0 — 2026-12-02

Federated and deep retrieval, extracted from the reference deployment, which now runs
its retrieval on this release. Its federated `memory/retrieve` ranks identically
before and after the move (every question's top 10 and scores, on its production
data, back to back), and its deep retrieval expands identical sources.

### Added
- **Stores searched by the caller keep their own item rules in `federated_search`** (G3 step R6).
  `StoreAdapter(search=None, key=..., text=...)` marks a store this process does not search: it is
  listed in `local_layers` and never mapped, and its items, passed in `extra_store_items`, are keyed
  and read with its own `key` and `text` in the merge. Before, such items fell back to the default
  key (`id`) and text (`content`), so a host whose local store used other field names could not
  move its pipeline onto `federated_search`. `map_stores` reports such a store as `no searcher`.
- **Deep retrieval** (G3 step R5): `agentloom_runtime.retrieval.deep`, the lossless cascade from the
  reference deployment (recall → rerank → expand full sources → one long-context read with verified
  citations → an optional second round for what the reader names as missing). In the reference
  deployment's architecture quiz it answered 15/18 with `gpt-5.5` and 17/18 with Claude Opus, against
  3/18 for plain retrieval.
  - Instance-specific steps are passed in: `retrieve(query)`, per-store `Expander`s, a `Reader`, and
    an optional `QueryHelper` for translation and reformulation.
  - **Expansion follows the catalog**: a store whose `allowed_callers` exclude the caller's class is
    never expanded; a `scoped` store is expanded only with a viewer; a `partitioned` store's expander
    receives the partition.
  - **Explicit settings** (`DeepSettings`). Nothing reads or changes the process environment; the
    reference changed `os.environ` for the duration of a call, which is unsafe in a server.
  - **Readers** in `agentloom_runtime.retrieval.readers`, one SDK per module and imported only when
    built: `OpenAIReader` and `OpenAIQueryHelper` (extra `readers-openai`), `AnthropicReader` (extra
    `readers-anthropic`); `reader_from_spec("openai:gpt-5.5")`.
- **Store indexes forward-ported from the reference deployment** (G3 step R2). The runtime's
  copies dated from June; the reference deployment had moved on. Results are now identical to its
  indexes on its production data.
  - **Knowledge graph**: rows carry a partition (category, visibility tier) resolved when the matrix
    loads, and `search_kg_ids_by_vector(..., allowed_categories=, max_visibility=)` filters before the
    top-k. How a row is classified is instance knowledge: `set_partition_resolver`; without one, a row
    keeps the tier it carries or the fail-closed default (`internal_ops`).
  - **Messages**: `update_message_chunks(message_id)` patches one message's rows in the loaded
    matrix instead of reloading every row after each save. A loaded matrix is reloaded after an hour
    at most.
  - **Index invalidation**: besides the marker file, a database watermark
    (`COUNT(*), MAX(updated_at)`, cached `AGENTLOOM_INDEX_WATERMARK_TTL_S`, default 60 s), so a
    rebuild written from another host is picked up without a restart. `register_embedding_table`.
  - **`set_connection_factory`**: every index, the watermark and the query-embedding cache read
    through it. The default is the runtime's own `connect`; a host whose stores live in its own
    database registers its factory once.
- `agentloom_runtime.memory` exports the new entry points.

### Fixed
- **`map_stores` searchers now run in a copy of the caller's `contextvars` context.** A pool thread
  starts with an empty context, so per-request settings or tracing kept in context variables did not
  reach the searchers.
- **The query-embedding cache was MySQL-only SQL run on any database.** On SQLite it raised and was
  swallowed. It now uses the dialect (`table_exists`; `INSERT IGNORE` / `INSERT OR IGNORE`), keeps at
  most 512 queries in memory, and reads through the injected connection. The cache key is unchanged,
  so instances sharing a database share the cache.
- **Optional reads no longer create a local store.** The watermark and the cache probe skip
  themselves when connecting would create a SQLite file that does not exist yet.
- **`agentloom_runtime.retrieval`: federated retrieval across an instance's memory stores** (G3 step R1),
  extracted from the reference deployment's `memory/retrieve`.
  - **`StoreCatalog`**:
    - store ids, caller classes, intents and budgets come from the instance's catalog file (a store's
      `allowed_callers`; `intent_routes[intent][budget][caller]`), and the legal set keeps route order;
    - validation fails closed; the reference deployment's catalog file loads unchanged;
    - new optional per-store flags: `scoped` (needs a viewer), `partitioned` (always filtered by a
      partition, the caller's or its class default), `kind: state` (structured state, not merged);
    - `merge_order` fixes the fusion order.
  - **`Caller(caller_class, viewer, partition)`**, built by the host from authentication. A scoped store
    without a viewer is skipped and reported in `missing_layers` as `unscoped`.
  - **`map_stores`**:
    - searches stores concurrently within `deadline_s`, and the deadline bounds the call (the reference
      waited for late stores);
    - reasons: `no searcher`, `unscoped`, `deadline`, `unavailable` (a searcher raises `StoreUnavailable`
      when its tables or index are absent), `error`.
  - **`merge_items`**: fusion (`rrf`, `round_robin`, `rrf_mnz`), pool, rerank (single or bge→qwen3
    cascade), relevance floor, temporal tie-break, current first, ported with the reference's arithmetic
    and tie-breaking. Per-store `StoreAdapter` keys and texts replace layer-specific code.
  - **Rerank fallbacks are reported** (`rerank: {calls, fallbacks, reasons}` in every result) instead of
    only logged.
  - **`federated_search`**: legal set → guard → resolve → scope → map → merge → state block, with every
    instance-specific step a `FederationHooks` plug-in; stores in scope without a searcher are listed as
    `local_layers` and their items can join the same merge.
  - **`RetrievalSettings`** is immutable and passed explicitly (`from_env` reads `AGENTLOOM_RETRIEVAL_*` and
    `AGENTLOOM_RERANK_*` once); nothing reads the environment during a call.

## 0.4.0 — 2026-12-02

The session viewer closes its cross-site read and gives way to AgentLoom's
workbench. Released with AgentLoom 3.3.0, whose `agentloom ui` reads working-session
memory through this runtime's `session.backend.store`.

### Deprecated
- **`agentloom-session ui`** (the session viewer on port 8766). AgentLoom's workbench,
  `agentloom ui` (AgentLoom 3.3.0 or later), covers it: the resume pack, lanes, the
  session tree, checkpoints, decisions, transcripts and search, for every store this
  runtime supports. Unlike the viewer, it scopes everything to the instance's agent and
  loads no scripts from a CDN. The command still works and prints a notice; it is removed
  in the next minor release.

### Security
- **Session viewer (`agentloom-session ui`) no longer sends
  `Access-Control-Allow-Origin: *`.** With it, any web page open in the same browser
  could read session history and transcripts from `localhost:8766`.
- The viewer **refuses to listen beyond this machine** (`--host` other than
  127.0.0.1 / localhost / ::1 exits with code 2), and answers only requests whose
  `Host` is a loopback name (400 otherwise), which closes DNS rebinding.

### Fixed
- The viewer goes through `session.backend.store`, so a machine configured with only
  `AGENTLOOM_SESSION_URL` (a session service) works; it used to try a direct database
  connection and fail.
- Every request is answered: transcript list, detail and search on the local SQLite
  store return 409 with the reason (the archive needs MySQL or a session service), an
  operation the session service does not offer returns 501, and any other error
  returns 500 with a JSON message, instead of a dropped connection. The page shows
  the 409 reason in the Transcripts tab.

## 0.3.0 — 2026-12-01

The first mile: working-session memory without a database server, one instance
manifest shared with AgentLoom, and one host-rule mechanism. Released with
AgentLoom 3.2.0, whose `agentloom init` uses all three.

### Added
- **Host rules: sections, per-target sources, headings, `check --diff`.** A target may
  take its own `source`, project one `section` (between `<!-- BEGIN-NAME -->` and
  `<!-- END-NAME -->`; the header records `section-sha1`, equal to AgentLoom's
  `prompt_version`), and start with a `heading`. `agentloom-hostrules check --diff`
  prints what `sync` would change. This lets AgentLoom retire its single-purpose
  `sync_clinerules`.
- **Local SQLite store for working-session memory** (`AGENTLOOM_DB_DRIVER=sqlite`, or
  `DATABASE_URL=sqlite:///path`; default `.agentloom/local.db`, git-ignored on
  creation). Covers open, resume, checkpoint, park, lanes, the fork guard,
  workspace aliases, lineage and decisions, with WAL and foreign keys on. Schema:
  `migrations/sqlite/0001_session_core.sql` (the current session tables in one
  file), applied by `agentloom-session init` with the same ledger.
- `agentloom_runtime.db.dialect`: the SQL that differs between MySQL and SQLite
  (clock, time windows, `GREATEST`, upserts, table probes) in one place.
- Behaviour tests on real databases (`tests/test_session_store_backends.py`): SQLite
  always, MySQL when `AGENTLOOM_TEST_MYSQL_URL` names a disposable database.
- **Instance manifest** (`.agentloom/instance.json`) support in `kg.paths`:
  `find_manifest`, `load_manifest` (checks `schema_version` and the `kg` fields and
  refuses an unusable file with a reason), `kg_files`, `kg_file`. The instance
  root is found by walking up from the current directory to the manifest;
  `kg.dir` and `kg.files` set where the graphs are and what they are called.
- **AgentLoom's canonical graph layout** is read when a manifest exists, including
  `domain-knowledge-graph.json` (new extractor `extract_domain_knowledge`, chunk
  ids `kg:domain:<id>`). KG sync, graph sync and schema validation all take file
  names from the manifest, so one instance passes both AgentLoom's validators and
  this runtime's sync.

- **KG sync on the local SQLite store**: `kg_nodes`, `kg_edges` and
  `knowledge_embeddings` get SQLite definitions (the current-node rule as a
  partial unique index), structural edges and the embedding table upsert per
  dialect, and `run_graph_sync` accepts either store. Checked on the reference
  instance's graphs: old code on MySQL, new code on MySQL and new code on SQLite
  produce the same 785 chunks, 791 current nodes and 1,372 edges.
- **`agentloom-session migrate-store --to URL [--dry-run]`**: copies sessions,
  checkpoints, host activity and workspace aliases to another store with ids and
  timestamps intact; re-runnable; an incoming open session whose lane is already
  open in the target arrives parked. `db.adapter.settings_from_url` builds settings
  for a second store.

### Changed
- **Host rules rebase relative links** so they resolve from the generated file's folder
  (a link from `agents/BOOTSTRAP.md` to `CHECKLIST.md` becomes `agents/CHECKLIST.md` in
  `AGENTS.md`). URLs, anchors, root-absolute links and links that leave the repository
  are kept. A source without relative links renders exactly as before;
  `"rebase_links": false` restores verbatim copying. On the reference deployment this
  fixes two links that were broken in its generated rule files.
- The three session updates that should mark activity (checkpoint, park/close,
  the park done by a fork) set `updated_at` explicitly. On MySQL this is what
  `ON UPDATE` already did, and the column keeps that clause as a safety net.
  Parking a session that is already parked still returns False.
- The transcript archive, batch-job traces, the session service and its admin
  command refuse a SQLite store with a message naming what to configure instead;
  `checkpoint` skips citing a transcript there rather than failing. `doctor` shows
  the SQLite file and skips the MySQL-only vector-sidecar check.

### Fixed
- **`agentloom-session init` works from a normal `pip install`.** The SQL
  migrations moved from the repository root into the package
  (`agentloom_runtime/migrations/mysql/`) and ship in the wheel; before, a
  non-editable install could not find them without `AGENTLOOM_MIGRATIONS_DIR`.
  File names and contents are unchanged, so databases that already applied them
  see no difference (the ledger keys on file name and checksum).

### Removed
- Unreachable SQLite branches in `kg/sync/rebuild.py` (table DDL, upsert, file
  backup, `describe_db_target`). The runtime is MySQL-only; SQLite support is
  planned through a dialect layer, not these remnants. MySQL behaviour is unchanged.

### Unchanged
- Without a manifest, behaviour is identical: checked on the reference
  instance: the same 785 chunks (ids, sources, lengths), 791 graph nodes,
  920 edges and 7/7 schema results before and after.

### Verified
- The same behaviour tests pass on MySQL with the code before and after this
  change (disposable MySQL 8.4), and on SQLite.

## 0.2.0 — 2026-11-30

Everything since 0.1.0: Layer 0 grew lanes, an archive locator with
presentation overlays, workspace aliases, a session service, and the framework
review of November 2026 added effect gating and rewrote the memory documents.

### Added (framework review, November 2026)

- **Effect gating** (`agentloom_runtime.execution`): `RoleResolver` decides once
  per process whether it is the master of record for an agent, from a registry
  the deployment supplies; unreachable or unclaimed registry means follower (fail
  closed); follower can be forced, master cannot. `EffectGate` refuses outbound
  effects on a follower before any handler runs (`check_tool` at the dispatch
  boundary, `gated` / `block_if_follower` on the sending code). Extracted from
  the reference deployment, where it is enforced. See
  `docs/execution/effect-gating.md`.
- **Session MCP tool descriptions from configuration**: a deployment words them in
  `.agentloom/session-tools.json` (or `AGENTLOOM_SESSION_TOOLS`); no deployment
  edits this package's source any more.
- README: *Layer 0 in five steps*, including the session-service path.

### Changed (framework review, November 2026)

- **Memory documents**: `memory-architecture.md` (four tiers, store catalog and
  legal set, federated retrieval) replaces the three-layer model and its
  single-entry router; the old file is a pointer. Layer 0 docs list all ten
  tables; identity includes the lane; graph sync and `superseded_at` versioning
  are documented.
- **Release scanner** keeps generic rules only; institution, people, host and
  database patterns load from a private config (`--config` / `OSS_SCAN_CONFIG`).
  The identity test reads deployment patterns from `AGENTLOOM_DEPLOYMENT_DENYLIST`.
- Tests use neutral fixtures; no institution names in code, tests or docs.

### Fixed (framework review, November 2026)

- CI's `oss-scan` job had failed on `main` since the session-service merge, on
  false positives only (CDN `@version` URLs, documented path examples, test
  fixtures); exact-line allowlist entries make it pass.

### Fixed

- **Session service tokens and audit use the database clock.** Token creation,
  expiry, revocation and last use, and audit timestamps, were written with the
  clock of whichever process ran the code. The service, the admin CLI and the
  database can be in different time zones. In a deployment where the service
  container ran on UTC and the database and operator on local time, tokens
  expired five hours early and last-used and audit times were five hours ahead
  of the session tables.

  Every time column is now written with `CURRENT_TIMESTAMP`. Expiry uses
  `DATE_ADD(CURRENT_TIMESTAMP, INTERVAL n DAY)`, and expiry is judged against
  the database clock read with the token row. This is the same convention the
  session store already follows.

  `TokenStore.issue` takes `expires_days`, and `expiry_from_days` is removed.
  Rows written before this fix keep their skewed times.

### Added

- **Session service** — remote session memory without database credentials
  (`agentloom-session-service`, `agentloom-session-admin`; migration 023). A
  small HTTP service becomes the only holder of database credentials. Clients
  keep the same `agentloom-session` commands and set `AGENTLOOM_SESSION_URL` and
  a personal `AGENTLOOM_SESSION_TOKEN` instead of `AGENTLOOM_DB_*`.

  The service takes the agent from the token, never from the request. It
  enforces a per-operation policy: an agent acts only on its own sessions, and
  forking from or uploading into someone else's session is refused. It audits
  every call. Tokens are stored as digests and can be rotated or revoked.

  When the service is unreachable, commands warn and continue, and `checkpoint`
  spools locally (`agentloom-session spool flush`). A refused token stops the
  command. Archive reads (list, load, search, record) are filtered to the token's
  agent. Query embedding happens on the service, so clients need no embedding
  key. The transcript redactor knows the token format. With
  `AGENTLOOM_SESSION_URL` unset, nothing changes. See
  `docs/memory/session-service.md`.

- **Lanes** — two machines can work in one repository at the same time. Session
  identity was `(agent, operator, workspace)`, with a generated `open_key`
  enforcing one open session per identity. That is correct for a handoff, and
  it was the only way this layer had ever been used: in the reference
  deployment every session carries `fork_reason = host_switch`, forming one
  linear chain across four machines. It has no room for concurrent work — the
  second machine cannot get a slot, and `open --fork-from` parks the first
  machine's live session to make one.

  The missing dimension is the work stream, not the machine. Keying on the host
  would buy concurrency by destroying the reason the layer exists, since a
  session has to stay resumable from anywhere; a lane names *what* is being
  worked on, so any host can still resume any lane. Lanes default to `default`,
  so a host that never passes one resumes exactly what it resumed before.

- Forking refuses to park a session another machine is still using
  (`SessionInUseError`), which is the failure this was built to stop rather
  than merely warn about. `--force` still takes the thread over, and a
  different lane sidesteps the collision entirely.

  `session_hosts` (016) records which machines are active in a session. The
  guard does not trust it alone: that table is only written by lane-aware code,
  so during a rollout the machine most at risk of being parked is precisely the
  one that has not been upgraded yet. It falls back to the session row's own
  `host_hint` and timestamps, which every release writes.

- The resume banner distinguishes the two situations a hostname comparison
  alone cannot tell apart. A stale other host is a **handoff** and forking is
  right. A host active inside the liveness window is **contention**, where the
  answer is a separate lane and forking is what must not happen.
  `AGENTLOOM_SESSION_LIVE_MINUTES` tunes the window; it defaults generously,
  because calling a finished host live costs a spare lane while calling a
  working host gone costs someone's session.

- `agentloom-session init --through <prefix>` stops after a named migration, so
  an expand/contract rollout can stage its halves. Lanes ship that way: 016 adds
  the column and the activity table without touching `open_key`, leaving an
  un-upgraded host seeing exactly one open session; 017 folds the lane into the
  key and must wait until every host resolves sessions with a lane filter.
  Opening a lane against a database still on 016 says so, instead of surfacing a
  duplicate-key error about a generated column.

- Transcript titles can be renamed in the Layer 0 viewer. The name lives in
  the archive (`session_transcripts.title`) rather than in Cursor's private
  chat store, so it survives re-archive, another machine, and another IDE.
  Clearing the field restores the derived opening-prompt title.
  `011_session_transcript_title_source.sql` is the lock: `title_source = user`
  is what stops the next `archive` from putting the first sentence back.

- Listing dates are the host file's last-write time, not the ingest. A bulk
  archive on 2026-08-22 stamped 99 conversations with the same second because
  `captured_at` had `ON UPDATE CURRENT_TIMESTAMP` and INSERT used now().
  Cursor's JSONL has no timestamps; the reader already has the file mtime.
  `012` drops the MySQL trigger; `archive` writes that mtime even when the
  body hash is unchanged, so existing rows can be backfilled without rewriting
  the blobs.

- **`agentloom_runtime.session`** — Layer 0 working-session memory. An agent and
  operator resume work on a repository from a different machine or a different
  IDE, because session identity comes from the VCS remote rather than from a
  filesystem path or an editor-local store.
  - `migrations/mysql/004_session_memory.sql` — `agent_sessions`,
    `session_checkpoints`, `session_turns`. Standalone: appliable without the
    CORE schema. A generated `open_key` enforces at most one open session per
    identity in the database rather than in application code.
  - `agentloom-session` console script — the portability floor, since every AI
    coding host can run a shell command. No editor extension is required for any
    operation.
  - Checkpoint working-tree summaries redact sensitive paths (`.env`, key
    material, `secrets/`): the summary records that such a file was dirty, never
    its name.
  - Host-neutrality invariants (identity never derives from host/path/IDE;
    provenance hints are never lookup predicates) are enforced by tests.

- **`agentloom_runtime.hostrules`** — generate every AI coding host's rule file
  from one canonical bootstrap instruction, so Layer 0 engages automatically
  wherever the agent runs.
  - `agentloom-hostrules sync` / `check` (the latter suits CI or a pre-commit
    hook, failing when a generated file drifts from its source).
  - A target is a path plus optional front matter. The emitter knows about no
    specific editor, so supporting an IDE that does not exist yet is a manifest
    entry rather than a code change — enforced by a test that fails if any
    editor name appears in the module.

- **Layer 0 conversation archive** — the conversation itself now travels between
  machines, not only the agent's working state. Checkpoints stay the cheap index
  loaded on every resume; the archive is the detail paged in on demand.
  - `migrations/mysql/005_session_transcripts.sql` — `session_transcripts`,
    holding redacted conversations as compressed JSON keyed by
    `(source_host, source_ref)`, so re-archiving a conversation that is still
    growing updates one row. Requires 004.
  - `agentloom-session archive` / `transcripts` / `replay`, rendering to text,
    Markdown, or JSON. `checkpoint` now archives and cites the current
    conversation by default (`--no-archive` opts out), so a terse checkpoint can
    always be expanded into the exchange it came from.
  - `agentloom_runtime.session.readers` — an explicit read-only plugin seam for
    host-specific capture, with a Cursor reader. Supporting another host is one
    module; nothing outside the package changes. A test fails if any reader
    gains a write, delete, or truncate call, and the host-neutrality tests now
    cover the subpackage.
  - Transcripts are redacted **before** storage: provider tokens, `KEY=value`
    assignments, bearer tokens, connection-string passwords, and private-key
    blocks become `[redacted:…]` markers. Redaction is idempotent, so re-running
    it over stored data and expecting zero hits is a valid completeness audit.
  - Tool arguments are truncated per field rather than whole: a path survives
    intact, a file body does not. Those bodies are already in version control,
    and they are both the bulk and the largest exposure surface.

  Restoring a conversation as native chat bubbles inside an editor's own sidebar
  remains out of scope: it requires writing an undocumented, path-keyed store
  that the running editor holds open.

- **Layer 0 archive locator** — find a discussion without loading the whole
  conversation. `migrations/mysql/006_session_transcript_index.sql` stores
  session-level nodes plus overlapping prose windows (human/agent text only).
  `agentloom-session index` / `search` rank with hybrid lexical + vector RRF and
  return `(source_ref, seq)` pointers; `replay --around` pages the archive.
  Embeddings are optional (`--no-embed` is a lexical-only index). Time is a
  filter column (`--since`), not a cosine side-effect.

- **Layer 0 session DAG & lineage** — explicit directed acyclic graph (DAG) topology
  across sessions and hosts.
  - `migrations/mysql/007_session_lineage.sql` — adds `parent_session_id`,
    `fork_checkpoint_id`, and `fork_reason` to `agent_sessions` with `ON DELETE SET NULL`.
  - `agentloom-session open --fork-from <id> --reason <reason>` branches sessions
    across machines or subtasks; `agentloom-session tree` / `lineage` renders the DAG.
  - `store.get_session_lineage()` and `store.get_workspace_session_tree()`.

- **Layer 0 MCP server (`agentloom-session-mcp`)** — active on-demand memory retrieval
  for AI coding agents in any IDE.
  - Stdio JSON-RPC 2.0 server with tools: `session_search`, `session_get_context`,
    `session_get_checkpoint`, `session_get_lineage`.
  - Agents dynamically query past decisions and page conversation turns without
    token-dumping entire chat histories into context upfront.

- **Layer 0 Session Web Viewer** — zero-dependency local graphical interface.
  - `agentloom-session ui [--host 127.0.0.1] [--port 8766]` launches a standalone
    threaded HTTP server with embedded reactive single-page viewer.
  - Visualizes session DAG trees, interactive conversation transcripts with collapsible
    tool cards, instant hybrid search, and one-click "Continue in IDE" fork commands.

- **Compact vector storage for the archive index** — embeddings move from JSON
  text to little-endian float32 blobs.
  - `migrations/mysql/008_session_transcript_vectors.sql` adds `embedding_f32`
    (MEDIUMBLOB) and `embedding_dim`, alongside the JSON column so readers can
    be upgraded independently. `009_drop_json_embeddings.sql` retires the JSON
    column once every row carries a compact vector.
  - `agentloom-session compact` re-encodes existing rows. It costs no embedding
    API calls — the vectors are identical — and is a no-op after 009, so it is
    safe to leave in a scheduled job.
  - Byte order is pinned explicitly because these rows are written and read
    across architectures; the same archive is served to x86-64 and aarch64.

- **`agentloom_runtime.config`** — one environment loader for the whole package.
  A `.env` file fills gaps only; a variable already in the process environment
  always wins, so injected configuration beats a file on disk. Discovery walks
  up from the working directory, and `AGENTLOOM_ENV_FILE` pins it for services
  whose working directory is not the repository.

### Fixed

- **The CORE schema could not be installed on MySQL at all.** All three CORE
  migrations declared indexes with `CREATE INDEX IF NOT EXISTS`, which is
  MariaDB syntax; MySQL rejects it with a syntax error. Twenty-nine statements
  across `001`, `002` and `003` now use plain `CREATE INDEX` — the index
  definitions themselves are unchanged. Nothing caught this because the files
  were only ever applied by hand, one at a time; `agentloom-session init`
  applying them in sequence against an empty database is what surfaced it. A
  test now rejects the syntax, and the whole schema — 24 tables, 68 indexes —
  is verified to install from scratch on MySQL 8.

  Session migrations were never affected: `004` declares its indexes inline and
  its header comment already recorded the reason.

- Vector search reached the database but never the query. The adapter and the
  embedding provider each discovered configuration by their own rules, so a
  deployment could hold a fully embedded archive while every search silently
  degraded to lexical-only — plausible-looking results, worse ranking, no
  error. Both now share `agentloom_runtime.config`.
- `session_search` (MCP) passed `lexical_only` to `store.search_archive`, which
  takes a precomputed `query_vec`. Every call failed at runtime. The tool now
  embeds the query the way the CLI does, and honours `lexical_only` by skipping
  embedding rather than discarding it.
- `session_get_lineage` (MCP) required a `session_id` that a resuming agent has
  no way to know. It now falls back to the caller's own session.
- The session web viewer ignored `limit` on `/api/transcripts` and `/api/search`
  and never computed a query vector, so the human-facing surface was capped at
  hardcoded page sizes and searched lexically against an embedded archive.
- `search_archive` selected the embedding column on every query, including
  lexical-only ones that never looked at a vector. On a 10,121-chunk archive
  that moved 299 MB to rank against 27 MB of content: 16.4 s for a lexical
  search whose ranking took 115 ms. Vectors are now fetched only when something
  will rank with them, and re-indexing tests for a vector's presence instead of
  selecting it to check for NULL. Lexical search 16.4 s → 0.6 s; hybrid search
  12 s → 1.7 s excluding the embedding API call.
- `HybridRow` iterated column *names* rather than values, so the most ordinary
  line in database code — `for schema, table in cursor.fetchall():` — bound the
  wrong data with no exception raised. It now matches `sqlite3.Row` and the
  DB-API. Key-based membership (`"col" in row`) is unchanged.

- **Schema installation** — `agentloom-session init` replaces pasting ten
  `mysql < file.sql` commands in an order documented only in prose.
  - Two independent groups: `session` (Layer 0, the default) and `core`
    (messages, tasks, projects, KG). Layer 0 installs without a single CORE
    table, which is how the reference deployment already runs.
  - `agentloom_schema_history` records what has been applied, keyed by filename
    and fingerprinted by checksum, so `init` is safe to re-run and `doctor`
    reports a migration edited after it was applied — a change that
    `CREATE TABLE IF NOT EXISTS` otherwise hides completely. The ledger is the
    tool's own table, created outside the numbered sequence so it works for any
    group. The legacy `schema_version` table from `001_core_schema.sql` is a
    hand-maintained log and is left untouched.
  - `--baseline` records migrations as applied without executing them, to adopt
    a database whose tables were created by hand. A separate verb rather than an
    automatic fallback: re-running an `ALTER` fails loudly, while skipping one
    that was never applied fails much later and quietly.
  - Statement splitting tracks quoting and comment state instead of splitting on
    `;`, which is wrong the moment a semicolon appears inside a string literal.
  - A test asserts every `.sql` file on disk is classified. `init` iterates the
    manifest rather than the directory, so an unclassified file would never be
    applied and would surface as `Unknown column` from something unrelated.

- **`agentloom-session doctor`** — one command that exits non-zero when the
  install is actually broken, covering the failure modes that do not announce
  themselves: an imported package path from a stale second clone, a missing
  `.env`, pending or edited migrations, an unset agent id, a `local:` workspace
  key that will never match another machine, an embedding provider that
  downgrades search to lexical-only without erroring, and which hosts have
  transcripts visible from this checkout. Reports the database target and
  whether a password resolved, never the password.

- **Claude Code transcript reader** — the second host, which is what makes the
  reader seam a seam rather than an aspiration. Reads
  `~/.claude/projects/<cwd-with-separators-as-dashes>/<uuid>.jsonl`, skipping
  bookkeeping lines, sub-agent sidechains, `thinking` blocks, and tool results.
  Written against a transcript Claude Code actually wrote, not an assumed shape.

- `TranscriptDocument.title_hint` — a title the host recorded itself, preferred
  over the derived one. Claude Code names its own conversations; a rule applied
  afterwards to the opening prompts cannot beat that.

### Changed

- The MCP server no longer defaults `agent_id`/`operator_id` to any particular
  deployment's names. An unset `AGENTLOOM_AGENT_ID` is reported as
  configuration to supply; guessing would quietly read another identity's
  session and answer confidently from it. The host-neutrality test now fails on
  agent and operator names, not only hostnames and IP ranges.
- MCP and viewer tests bind `autospec=True`. A bare `MagicMock` accepts any
  argument, which is how a tool calling the store with a parameter the store
  does not have passed its tests and failed on first real use.

### Documentation

- `docs/memory/adopting-layer-0.md` — mounting Layer 0 on someone else's agent
  without the CORE schema or a particular editor: install, `init`, `doctor`, the
  bootstrap instruction, and the two contracts a new host reader must satisfy
  (never write to a host's storage; treat every parsing step as optional). The
  README's ten-command schema block is replaced by the single command.

- `docs/memory/layer-0-session-memory.md` — separates the four problems behind
  "sync my sessions" (capture, move, reconstruct, repaint in a vendor UI) and
  marks only the last unsupported; adds the checkpoint-vs-archive split, the
  redaction contract, and the amended H5 invariant.

- `docs/memory/memory-reconstruction.md` — the mechanism behind Layer 0, in five
  Mermaid diagrams: why migrating an editor's private store is the wrong shape
  (N×M adapters against path-hashed stores that reject external writers) and
  deriving identity is the right one; how a VCS remote becomes a session key and
  which fields are deliberately excluded from it; the cross-machine lifecycle
  including the fork that makes the history a DAG; and the three-tier retrieval
  ladder that separates checkpoint, locator, and archive by cost rather than by
  subject. Diagrams are inline Mermaid, so the repository still carries no
  binary assets.

## 0.1.0 — 2026-06-11

First installable library release. Extracted from the Envita production runtime and
neutralized for open-source use.

### Added

- **`agentloom_runtime.db`** — MySQL adapter (`AGENTLOOM_DB_*` / `DATABASE_URL`)
- **`agentloom_runtime.memory`** — embedding indexes (KG, DocShare, message, plan),
  RRF joint retrieval, configurable sync markers
- **`agentloom_runtime.kg`** — `search_kg()` + file→DB kg_sync pipeline
- **`agentloom_runtime.fair`** — FAIR compliance calculator (stdlib only)
- **`agentloom_runtime.quality`** — JSON Schema validation, KG integrity checks,
  bundled KG schemas, runtime health report
- **`migrations/mysql/`** — CORE schema (`001`–`003`) without instance-specific tables
- 23 pytest tests; OSS pre-release scanner gate at 0 BLOCK

### Documentation

- Memory architecture, KG-as-engine ADR, kg-sync contract, productization playbook
  (docs-first, unchanged from initial release)

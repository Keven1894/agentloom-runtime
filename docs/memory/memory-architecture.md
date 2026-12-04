# Memory Architecture: Four Tiers and Federated Retrieval

**Status:** Reference architecture (v0.2.0; replaces the three-layer model and its single-entry router)
**Part of:** AgentLoom Runtime

## Purpose

A production agent needs a memory system that can answer two different kinds of
question:

1. **Knowledge questions** — "What is the accepted architecture or procedure?"
2. **Management questions** — "What is this person or agent doing now, what is
   the task status, and what happened recently?"

These should not share one undifferentiated vector store. Stable knowledge, live
operational facts, conversation history, and planning provenance have different
freshness rules, ownership, and retrieval needs.

This document defines a deployable memory architecture: what belongs in a
**curated knowledge graph**, what belongs in a **runtime database**, what belongs
in **conversation/message semantic memory**, and how **planning records** should
be treated as manager-level provenance.

## External patterns this builds on

Current agent-memory practice generally separates memory by role rather than
putting everything into a single retrieval index:

- LangGraph's memory guidance distinguishes short-term thread state from
  long-term memory, and classifies long-term memory as **semantic** facts,
  **episodic** experiences, and **procedural** instructions — writable either on
  the hot path or asynchronously in the background.
- Retrieval guidance from major model providers treats vector stores as
  semantic-search indexes with ranking, score thresholds, hybrid search,
  chunking, and metadata/attribute filtering.
- MemGPT frames long-context agents as systems with tiered memory and explicit
  movement between prompt context and external storage; its recall/archival
  split is a useful analogy for separating message history from durable
  knowledge.

The contribution here is a clear **product boundary** between tiers, a **store
catalog** that says who may read what, and **federated retrieval** that searches
every store the caller may read, merges once, and names every store it could not
reach.

## Product boundary

An agent uses four memory tiers, divided by the question each answers:

| Tier | Answers | Authority |
|---|---|---|
| **0. Working session** | Where did we leave off here? | A resume pointer, never a decision record ([Layer 0](layer-0-session-memory.md)) |
| **1. Curated knowledge** | What is the accepted design? | Canon, after review |
| **2. Management (operational state)** | What is the team doing now? | Live state: read, never searched |
| **3. Plan / provenance** | Did we plan or decide this before? | History until promoted into canon |

A **store** is one concrete place that holds part of a tier (a set of tables, an
index, a folder). One tier usually has several stores; "tier" and "store" are
different words on purpose.

The working-session tier is **operator-only**: a deployed service that answers
other callers has no path to it (see *Store catalog and legal set* below).

These layers are exposed through tools and internal services that run in
production, independent of any IDE-local developer configuration. Editor-native
rules and skills (e.g. files an author keeps in their IDE to work on the agent)
are developer ergonomics and **must not** be required for the deployed agent's
runtime behavior.

---

## Tier 1: Curated knowledge

**Purpose:** stable institutional knowledge.

This layer answers:

- "What is the architecture?"
- "What is the accepted procedure?"
- "What standard or reusable design applies here?"
- "Which canonical document should I read?"

### Implementation shape

The curated knowledge graph is stored as a set of JSON graphs plus the markdown
files they reference. A sync job reads those graph nodes and writes semantic
chunks into a `knowledge_embeddings` table:

```text
knowledge-graphs/*.json
        +
referenced markdown files
        |
        v
   kg-sync (file → DB)
        |
        v
   knowledge_embeddings (DB)
        |
        v
   search_kg() semantic retrieval
```

### What belongs here

- Canonical architecture documents.
- Procedures that should be followed repeatedly.
- Standards and policies.
- Durable design decisions.
- Reusable skills and behaviors that are intentionally curated.

### What does not belong here

- Every markdown file in the repository.
- Raw task progress.
- Conversation history.
- Personal / editor-local configuration.
- Temporary plans not yet promoted into canonical knowledge.

### Exposure

Expose a `kg/search` tool backed by `search_kg()` so external agents and
developer sessions can query curated knowledge without filesystem search.

---

## Tier 2: Management memory

**Purpose:** human-in-the-loop agentic workflow management.

This layer answers:

- "What task is this worker agent working on now?"
- "What is the progress on this task?"
- "Who owns this project?"
- "What blockers were reported recently?"
- "Why did this task change direction?"

Management memory has two complementary parts: structured facts and semantic
message memory.

### 2.1 Structured runtime facts

Structured facts live in relational tables such as `projects`, `tasks`, `users`,
`teams`, `messages`, `message_replies`, and agent ownership/status tables.

These are the **source of truth for current state**. If a user asks "what is the
current status?", the agent should query the database first, not infer state from
an old plan or an embedding hit.

Structured retrieval should use typed tools or dashboard APIs: project lookup,
task lookup, agent/user lookup, open-message triage, and recent activity by
project, task, or agent.

### 2.2 Message semantic memory

Message semantic memory captures the narrative and reasoning *around* structured
facts, stored in a `message_embeddings` table refreshed from messages and
replies.

It answers questions like:

- "What did someone say about a given topic last week?"
- "Which messages mention a particular policy or decision?"
- "What did a worker report as blocked?"
- "What is the discussion history behind this task?"

Expose this through a `messages/search_semantic` tool with filters for agent,
project, task, category, status, date range, and `top_k`. Responses should
include message and reply ids, scores, metadata, excerpts, and links back to the
detail view.

**Freshness note:** message embeddings must be validated and drift-repaired.
Complete row coverage is not enough — chunk content can drift from the source if
an update path is missed. Repair drift before promoting this layer as a
first-class retrieval source.

---

## Tier 3: Plan / provenance memory

**Purpose:** manager-level operational record and historical design provenance.

A `plans/` directory is **not** canonical knowledge by default. It contains
todos, completion reports, checkpoints, learning records, and execution notes.
It is valuable, but it should be searched as provenance, not mixed into curated
knowledge.

This layer answers:

- "Did we ever plan something like this before?"
- "Where is the completion report for that migration?"
- "What old decision led to this implementation?"
- "Which plan produced this canonical architecture?"

### Plan registry

Maintain a lightweight registry for planning documents with fields such as
`path`, `title`, `date`, `status`, `owner`, `project_id`, `task_id`,
`lifecycle` (`todo` / `completed` / `checkpoint` / `learning` / `archive`),
`tags`, `durable_knowledge` (bool), and `promoted_to` (canonical doc path, if
any).

### Plan embeddings

Use a separate `plan_embeddings` index. **Do not** write plan chunks into
`knowledge_embeddings` by default. Plan search should support both metadata/tag
filtering (for manager workflows) and semantic search (for fuzzy historical
recall).

### Promotion policy

If a plan produces durable knowledge, extract that knowledge into a canonical
document under the appropriate long-term location, index it in the curated
knowledge layer, and leave the plan as provenance/backlink.

---

## Store catalog and legal set

Each store is a catalog entry: `{id, tier, authority, freshness, allowed_callers,
tools, time_semantics}`. An invalid catalog is refused at load (fail closed).

Each call carries a **caller class**, for example *operator session* (an author
working on the agent) or *deployed service* (the agent answering other people
and agents). `legal_set(caller, intent, budget)` returns the stores this call may
touch:

- a request for a store outside the legal set raises **before** any store is queried;
- a router may narrow the legal set, never widen it;
- items are filtered by security tier and category **before** ranking, so a
  forbidden item never takes a top-k slot;
- an untagged item gets the most restrictive tier; an unknown caller gets nothing.

The strongest enforcement is structural: the deployed service has no searcher for
operator-only stores, and the working-session store lives in a separate database.

## Federated retrieval

This replaces the single-entry router of the three-layer model, which picked one
layer by intent and missed answers that lived in another.

1. **Resolve** the entities the question names.
2. **Scope** = the legal set (a scope router may narrow it; entries marked
   `must_keep` survive narrowing).
3. **Search every store in scope in parallel**, each with its own deadline.
4. **Collapse** to one item per source document, then **fuse across stores once**
   (reciprocal rank fusion), then **rerank once**.
5. **Sort by authority**: current items before superseded ones (which stay visible
   next to their successor); for resolved entities, live status is **read** from
   the management tier and pinned above the ranked list.
6. **Return** `{state, items, scope, missing_layers, below_floor, trace}`. Every
   store that timed out or failed is named in `missing_layers`, so a partial
   answer never looks complete.

Ask back only for an ambiguous entity, a store outside the legal set, or no
evidence at all. Every call is traced.

A store the server cannot search (an operator's local session archive, for
example) is searched by the caller, and its items join the same fusion and
rerank; the caller declares how such items are keyed and read.

**Fail direction.** Stores, the reranker and the scope router are advisors and fail
open (a slow store is reported missing; a failed reranker leaves the fused order;
a failed router falls back to the full legal set). The catalog and the legal set
are authorities and fail closed.

The answer always **preserves source identity**: whether a claim came from live
state, a message, a plan, canonical knowledge or a past session.

### Deep retrieval

For questions whose answer is spread across a long document, snippets are not
enough. `retrieval.deep` runs federated retrieval, groups the hits by source, loads
each source's **full text** within a token budget (whole document, or its head plus
the sections the hits came from), and makes **one long-context read** that answers
with citations or abstains. Every cited quote is checked against its source, and a
second round searches once more for what the reader says is missing.

Expansion obeys the catalog like search does: builder-only stores are never expanded
for other callers, per-person (`scoped`) stores only with a viewer, and partitioned
stores are expanded with the caller's partition. Only sources that were hits for this
caller are expanded.

### Where questions are answered

| Question | Authoritative tier | Also searched |
|---|---|---|
| "Where did we leave off in this repository?" | 0 (checkpoint, read directly) | — |
| "When did we discuss this?" | 0 (archive, operator callers only) | 3 |
| "What is the canonical design?" | 1 | 3 |
| "What task is X doing?" | 2 (structured read) | 2 messages |
| "Why did this project change direction?" | 2 messages | 3 |
| "Did we plan this before?" | 3 | 1 if promoted |

## Write paths and freshness rules

| Tier | Written by | Trust | Frequency |
|---|---|---|---|
| Working session | the session CLI and host hooks (checkpoint, archive) | resume pointer; archive is verbatim but redacted | every session |
| Curated knowledge | manual doc/KG maintenance, rebuilt via kg-sync | high | low |
| Management DB | runtime tools, dashboards, approved admin ops | source of truth for current state | high |
| Message semantic | automatically from messages/replies, async refresh | medium (narrative, not authoritative) | high |
| Plan / provenance | humans/sessions creating plans + completion reports | medium (valuable history, may be stale) | medium |

## Anti-patterns

- Do not put all repository docs into `knowledge_embeddings`.
- Do not treat the `plans/` directory as canonical architecture.
- Do not answer "current status" from semantic search alone.
- Do not depend on editor-local rules for deployed runtime behavior.
- Do not use embeddings where a structured DB query is the authoritative path.
- Do not hide source provenance in synthesized answers.

## What this runtime ships (v0.7.0)

| Component | Module | Status |
|---|---|---|
| Working session: checkpoint, resume, park, lanes, fork, liveness guard | `session/` | Implemented, on MySQL or a local SQLite store |
| Moving a store's session history to another store | `session/migrate_store.py` | Implemented |
| Session archive, locator and presentation overlays | `session/` | Implemented (MySQL) |
| Session identity (agent, operator, workspace key from the VCS remote, lane) | `session/identity.py` | Implemented |
| Per-store vector indexes: knowledge graph (with partition filtering), messages (viewer filter, in-place patching), plans, DocShare | `memory/` | Implemented, on MySQL or SQLite; the host's own database through `set_connection_factory`; identical results to the reference deployment's indexes |
| Index invalidation across hosts (marker file + database watermark) | `memory/sync.py` | Implemented |
| Writers for the plan and message tables, with the shared section chunker (the read side above is the in-process indexes) | `memory/plan_sync.py`, `memory/message_sync.py`, `memory/embedding_sync.py`, `memory/chunking.py` | Implemented, on MySQL or SQLite; chunk ids and hashes identical to the reference deployment's scripts; see [`plan-and-message-sync.md`](plan-and-message-sync.md) |
| One-way sync of authored knowledge into the searchable copy | `kg/sync/` | Implemented, on MySQL or SQLite; file names from the instance manifest |
| Store catalog with allowed callers; legal set; scoped and partitioned stores | `retrieval/catalog.py`, `retrieval/policy.py` | Implemented; reads the reference deployment's catalog file unchanged |
| Federated retrieval with `missing_layers` (deadline, `unscoped`, `unavailable`), RRF / round-robin / CombMNZ, rerank, current first | `retrieval/federate.py`, `retrieval/fuse.py`, `retrieval/rerank.py` | Implemented: the generic pipeline; store searchers, authority annotation and the state block are plugged in by the instance. Ranks identically to the reference deployment on its evaluation sets |
| Deep retrieval: full-source expansion within budgets, one long-context read with verified citations, second round; readers for OpenAI and Anthropic | `retrieval/deep.py`, `retrieval/readers/` | Implemented; expansion follows the catalog (allowed callers, scoped, partitioned) |
| Callers established from tokens (class, viewer, partition) for scoped and partitioned stores | `service/` (`caller_for`) | Implemented; see `docs/service/service-shell.md` |
| Authority annotation and current-state block | — | Running in the reference deployment as plug-ins to `retrieval` (hooks `annotate`, `state_block`) |

## Related

- [`layer-0-session-memory.md`](layer-0-session-memory.md) — tier 0 in full.

- [`adr-001-kg-as-engine.md`](adr-001-kg-as-engine.md) — the graph-first pipeline decision.
- [`kg-sync-and-maintenance.md`](kg-sync-and-maintenance.md) — the file → DB sync contract.

# AgentLoom Runtime

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24698894.svg)](https://doi.org/10.5281/zenodo.24698894)

Reusable runtime patterns for production AI agents built on the
[AgentLoom](https://github.com/Keven1894/AgentLoom) framework: a layered memory
model, a graph-first knowledge pipeline, and the file-to-database sync that turns
authored knowledge into runtime behavior.

Where **AgentLoom** is the builder-side governance framework (knowledge graphs,
propose-review-accept, Tier-A validators), **AgentLoom Runtime** is the
production-side companion: how a deployed agent *remembers*, *retrieves*, and
keeps its knowledge faithful to what was authored. Extracted from production
research data lifecycle agent deployments (EnviStor); this repo ships
framework-neutral library code only.

> **Status:** v0.14.0 (December 2026). Installable modules: `db` (MySQL, or a zero-config
> local SQLite store), `session` (Layer 0 working-session memory, its service, and
> `migrate-store`), `hostrules`, `execution` (effect gating), `memory`, `retrieval`
> (federated and deep retrieval across an instance's stores), `service` (authenticated
> callers, tool policy, MCP over HTTP), `workflow` (code decides, models of different vendors
> judge), `teamserver` (a team's server on an empty Ubuntu machine, `agentloom-team-server`), `kg`, `fair`, `quality`, plus the migrations for both stores. See [CHANGELOG.md](CHANGELOG.md).

## Quickstart

```bash
git clone https://github.com/Keven1894/agentloom-runtime.git
cd agentloom-runtime
python -m venv .venv

# Windows
.venv\Scripts\pip install -e .[dev]
.venv\Scripts\python -m pytest -q

# macOS/Linux
# source .venv/bin/activate && pip install -e .[dev] && pytest -q
```

Or with Make: `make install && make test`

### Layer 0 in five steps (resume where you left off, on any machine)

1. **Install** (above), in any repository you work on with an agent.
2. **Connect**, in that repository's `.env` (never committed), choosing one:
   - **nothing to set up, on one machine**: `AGENTLOOM_DB_DRIVER=sqlite`, then
     `agentloom-session init` once. The store is `.agentloom/local.db` (git-ignored
     automatically). It keeps sessions, checkpoints, lanes and decisions; the
     transcript archive and search need one of the two options below, which also
     give you the same memory on every machine (`agentloom-session migrate-store
     --to mysql://...` moves the local history there later);
   - **a team server** ([set one up](docs/service/team-server.md)): the member's computer is registered with an
     emailed code, which writes the settings below for you;
   - **a team session service** (no database credentials on your machine):
     `AGENTLOOM_SESSION_URL=https://...` and your personal
     `AGENTLOOM_SESSION_TOKEN=...` from whoever runs the service;
   - **your own MySQL 8 database**: the `AGENTLOOM_DB_*` variables under
     *Configure connection* below, then `agentloom-session init` once.
3. **Name the agent**: `AGENTLOOM_AGENT_ID=my-agent` in the same `.env`.
4. **Check**: `agentloom-session doctor` exits non-zero and names the cause if
   anything is missing.
5. **Use it**: `agentloom-session resume` at the start of a session (the first time
   it reports that there is no previous session, which is normal) and
   `agentloom-session checkpoint --next "..."` before you stop. To have every
   coding assistant run `resume` first, put that instruction in one source file
   and generate the per-editor rule files with `agentloom-hostrules sync`
   (see *Cross-host session memory* below).

### Database

Configure the connection (below), then install the schema (MySQL 8+):

```bash
agentloom-session init                 # Layer 0 session memory (default)
agentloom-session init --group core    # messages, tasks, projects, KG
agentloom-session init --group all
agentloom-session init --status        # what is applied, without changing anything
```

The two groups are independent. If all you want is cross-machine session
continuity, install `session` and stop — it needs no CORE table, which is how
the reference deployment runs.

`init` applies migrations in dependency order and records each one in
`agentloom_schema_history`, so it is safe to re-run and safe to run after an
upgrade: already-applied files are skipped and only new ones execute. The ledger
also stores each file's checksum, so `doctor` can tell you when a migration was
edited after it was applied — a change that `CREATE TABLE IF NOT EXISTS`
otherwise hides completely.

**Adopting a database whose tables you created by hand**, from before `init`
existed:

```bash
agentloom-session init --baseline      # record as applied, without executing
```

Use this only when the tables really are already there. It is a separate verb
rather than an automatic fallback because guessing wrong in either direction
hurts: re-running an `ALTER` fails loudly, while skipping one that was never
applied fails much later and quietly.

**Upgrading an archive created before 008**: run `init` up to 008, then
`agentloom-session compact` until it reports zero conversions, then `init`
again for 009, then `OPTIMIZE TABLE session_transcript_chunks` — `DROP COLUMN`
leaves the freed pages inside the tablespace. On a fresh install there is
nothing to compact and `init` applies both in one pass.

The raw SQL ships inside the package, in `src/agentloom_runtime/migrations/mysql/`
(installed as `agentloom_runtime/migrations/mysql/`), if you prefer to apply it
yourself or need to review it before it runs.

Configure connection:

```bash
export AGENTLOOM_REPO_ROOT=/path/to/your/agent   # KG JSON + docs live here
export AGENTLOOM_DB_HOST=127.0.0.1
export AGENTLOOM_DB_NAME=app_db
export AGENTLOOM_DB_USER=runtime
export AGENTLOOM_DB_PASSWORD=...
# or: export DATABASE_URL=mysql://runtime:...@127.0.0.1:3306/app_db
```

Optional embedding provider (vector search):

```bash
export OPENAI_API_KEY=...
export EMBEDDING_MODEL=text-embedding-3-small
pip install -e ".[dev,embeddings]"
```

### Where configuration comes from

Every module resolves configuration through `agentloom_runtime.config`, so the
database adapter and the embedding provider can never disagree about where
settings live. Precedence:

1. The process environment. A variable already set always wins.
2. `AGENTLOOM_ENV_FILE`, if set — use this when a service or scheduled task
   runs outside the repository directory.
3. Otherwise a `.env` found by walking up from the working directory.

A `.env` only fills gaps, so a stray file cannot override injected production
configuration.

> Put `OPENAI_API_KEY` where the *runtime* will find it, not only where your
> indexing job found it. If the key resolves at index time but not at query
> time, the archive embeds fine and every search quietly falls back to
> lexical-only: no error, plausible results, worse ranking.

### Verify the install

```bash
agentloom-session doctor --agent my-agent
```

One command, and it exits non-zero if anything is actually broken. It reports
the imported package path, which `.env` was used, the database target (never the
password), connectivity, migration state, the resolved identity, whether
embeddings really work, and which hosts' transcripts are visible from here.
With a session service it asks the service, as this computer, instead of looking
for a database.

Those are the checks worth automating because each one has a failure mode that
does not announce itself:

- A stale `pip install -e` pointing at a second clone imports the wrong tree,
  and every symptom of it looks like a missing feature.
- A missing `OPENAI_API_KEY` at query time downgrades search to lexical-only —
  no error, plausible results, worse ranking.
- A pending migration surfaces as `Unknown column` from something unrelated.
- A workspace key that falls back to `local:` will never match another machine,
  which is the whole point of Layer 0.

## Python API

### Database

```python
from agentloom_runtime.db import connect

with connect() as conn:
    row = conn.execute("SELECT 1 AS ok").fetchone()
    assert row["ok"] == 1
```

### Memory & retrieval

```python
from pathlib import Path
from agentloom_runtime.memory import (
    register_embedding_sync_marker,
    search_kg_docshare_joint,
)

register_embedding_sync_marker("kg", Path("Scripts/kg_sync/last_run.json"))
register_embedding_sync_marker("docshare", Path("Scripts/docshare/last_embeddings_run.json"))

kg_hits, doc_hits, mode = search_kg_docshare_joint("how does KG sync work?")
```

### KG search & sync

```python
from agentloom_runtime.kg import search_kg, format_for_prompt

hits = search_kg("how do I validate the knowledge graph?", top_k=5)
prompt_block = format_for_prompt(hits)
```

CLI-style sync (from repo root with `agents/knowledge-graphs/`):

```bash
export AGENTLOOM_REPO_ROOT=$PWD
python -m agentloom_runtime.kg.sync.rebuild              # dry-run (default)
python -m agentloom_runtime.kg.sync.rebuild --commit     # write to DB
python -m agentloom_runtime.kg.sync.validate
python -m agentloom_runtime.kg.sync.run_graph_sync
```

**Instance manifest.** An instance can describe itself in `.agentloom/instance.json`
(written by AgentLoom's `agentloom adopt` / `agentloom init`). When it exists, the
runtime finds the instance root by walking up from the current directory to it
(`AGENTLOOM_REPO_ROOT` still wins), reads `kg.dir`, and takes graph file names from
AgentLoom's canonical layout (`*-graph.json`, including `domain-knowledge-graph.json`),
overridden entry by entry by `kg.files`; a `null` entry means the instance has no
such graph:

```json
{"schema_version": 1,
 "kg": {"dir": "agents/knowledge-graphs",
        "files": {"domain-behaviors": "domain-behaviors.json",
                  "domain-docs": "domain-docs-graph.json",
                  "domain-knowledge": null}}}
```

Without a manifest nothing changes: the root is the current directory and the
file names are the ones this runtime has always read (`domain-behaviors.json`,
`domain-docs-graph.json`).

### Cross-host session memory (Layer 0)

Resume work on a repository from a different machine or a different IDE. Session
identity comes from the VCS remote, so no editor-local path or private chat
store is ever consulted.

```bash
export AGENTLOOM_AGENT_ID=my-builder

agentloom-session resume                                    # what was I doing here?
agentloom-session checkpoint --next "Apply migration to dev" --plan docs/plan/x.md

# Fork session into a new branch across machines
agentloom-session open --fork-from <session_id> --reason host_switch
agentloom-session tree                                      # view ASCII DAG tree
```

Checkpoints load on every resume and save summary state only. This also applies
to `checkpoint --auto`. Use `checkpoint --cite <ref>` to record a reference
without reading or importing the conversation. Archive conversations separately
when you need to search or replay them:

```bash
agentloom-session archive --host claude-code --ref <conversation-id> --source-path /path/to/checkout
agentloom-session index-pending                     # run on the archive server or with an admin token
agentloom-session archive-status --id <transcript-id>
agentloom-session search --lexical "password policy"
agentloom-session replay --id <transcript-id> --around 14
```

Run capture on the machine where the IDE recorded the conversation. Install
the `events` migration on the MySQL archive before enabling uploads. Schedule
`index-pending` to process committed archive jobs without embedding calls.
See [Explicit transcript archives](docs/memory/layer-0-session-memory.md#explicit-transcript-archives)
for Cursor metadata and upgrade steps.

#### Dynamic recall for agents (MCP Server)
AI coding agents (Cursor, Cline, OpenCode, Claude Desktop) can dynamically recall past conversations on demand:

```bash
agentloom-session-mcp                # or: agentloom-session mcp
```
Provides `session_search`, `session_get_context`, `session_get_archive_status`, `session_get_checkpoint`, and `session_get_lineage`.

#### Session Web Viewer (deprecated)
Use AgentLoom's workbench instead: `agentloom ui` (AgentLoom 3.3.0 or later) shows the
resume pack, lanes, the session tree, checkpoints, decisions, transcripts and search,
next to the instance's graphs, skills and plans, and works offline.

The old viewer still starts for this minor release and prints a notice:

```bash
agentloom-session ui                 # deprecated; opens http://127.0.0.1:8766
```

The locator indexes human and agent prose only (tool-call noise is dropped), at
two granularities, and ranks with hybrid lexical + vector search. It returns
pointers; `replay --around` pages the archive at that seq. Durable decisions
still belong in the knowledge graph — this finds the discussion.

Conversations are captured by per-host read-only readers, redacted for
credential-shaped content before storage, and rendered as text, Markdown, or
JSON. What this does *not* do is repaint them as native chat bubbles in an
editor's own sidebar — that would mean writing a private chat store that is
undocumented, path-keyed, and held open by the running editor.

Same thing from Python:

```python
from agentloom_runtime.session import detect_workspace_key, render_resume_pack, resume

pack = resume("my-builder", "alice", detect_workspace_key())
print(render_resume_pack(pack))
```

To make that automatic in whatever editor you use, write the bootstrap
instruction once and generate each host's rule file from it:

```bash
agentloom-hostrules sync     # one source -> AGENTS.md, editor rule files, …
agentloom-hostrules check    # fail if any drifted (CI / pre-commit); --diff shows the change
```

A target is a path plus optional front matter, so supporting a new IDE is a
manifest entry rather than a code change. A target may also take its own
`source`, project one `section` of it (the text between `<!-- BEGIN-NAME -->` and
`<!-- END-NAME -->`, stamped with its `section-sha1`), and start with a `heading`.
Relative links are rebased so they still resolve from where the generated file
sits (`"rebase_links": false` copies them verbatim).

How this works and why it is shaped this way, in five diagrams:
[`docs/memory/memory-reconstruction.md`](docs/memory/memory-reconstruction.md).
Host-neutrality invariants, data model, and the host adapter conformance
checklist: [`docs/memory/layer-0-session-memory.md`](docs/memory/layer-0-session-memory.md).

### FAIR compliance

```python
from agentloom_runtime.fair import calculate_fair_compliance

result = calculate_fair_compliance(metadata_dict)  # Dataverse-style JSON
print(result.overall_score, result.overall_status)
```

### Quality checks

```python
from agentloom_runtime.quality import run_health_check, validate_all_schemas

passed, failed, _ = validate_all_schemas()
report = run_health_check()
print(report.overall_status)
```

## Package layout

| Module | Purpose |
|--------|---------|
| `agentloom_runtime.db` | MySQL connection adapter |
| `agentloom_runtime.session` | Layer 0 working-session memory: cross-host, IDE-independent resume |
| `agentloom_runtime.execution` | Execution boundaries: effect gating (only the master of record produces outbound effects) |
| `agentloom_runtime.hostrules` | One bootstrap instruction generated into every host's rule file |
| `agentloom_runtime.memory` | In-process embedding indexes + RRF joint retrieval |
| `agentloom_runtime.kg` | Semantic KG search + file→DB sync pipeline |
| `agentloom_runtime.retrieval` | Federated retrieval across an instance's stores: catalog, caller policy, map with deadline, rank fusion, rerank; deep retrieval (full-source expansion, one long-context read with verified citations) and its readers |
| `agentloom_runtime.service` | The service shell: caller tokens (class, audience, scopes; hashed), tool effects and a per-class policy with observe and enforce modes, MCP over HTTP (`agentloom-server`) |
| `agentloom_runtime.fair` | FAIR metadata compliance calculator |
| `agentloom_runtime.quality` | KG JSON Schema + integrity validators |
| `agentloom_runtime/migrations/mysql/` | CORE operational schema (no instance-specific tables); shipped in the wheel |

## Why this exists

A capable agent needs to answer two very different kinds of question:

1. **Knowledge questions** — "What is the accepted architecture or procedure?"
2. **Management questions** — "What is happening right now? What is the status?"

Putting both into one undifferentiated vector store is a common mistake. Stable
knowledge, live operational state, conversation history, and planning provenance
have different freshness rules, ownership, and trust levels. This project
documents a memory architecture that separates them, and a single graph-first
retrieval pipeline that serves them.

## Contents

| Doc | What it covers |
|-----|----------------|
| [`docs/execution/effect-gating.md`](docs/execution/effect-gating.md) | Effect gating: any number of running copies may serve reads; only the master of record produces outbound effects. |
| [`docs/service/service-shell.md`](docs/service/service-shell.md) | The service shell: who is calling (tokens with a caller class and audience), what each caller may do (tool effects, per-class rules), observe before enforce, and `agentloom-server` |
| [`docs/memory/memory-architecture.md`](docs/memory/memory-architecture.md) | The memory model: four tiers (working session, curated knowledge, management state, plan/provenance), a store catalog with a legal set per caller, and federated retrieval. |
| [`docs/memory/layer-0-session-memory.md`](docs/memory/layer-0-session-memory.md) | Cross-host working-session continuity: checkpoints vs. the transcript archive, why not to write the editor's chat database, the host-neutrality invariants, and the host adapter contract. |
| [`docs/memory/memory-reconstruction.md`](docs/memory/memory-reconstruction.md) | **Start here for Layer 0.** The mechanism behind cross-machine continuity, in five diagrams: why identity is derived rather than transferred, how the VCS remote becomes a session key, what happens across two machines, and the three-tier retrieval cost ladder. |
| [`docs/memory/adopting-layer-0.md`](docs/memory/adopting-layer-0.md) | **Mounting Layer 0 on your own agent**, without the CORE schema or any particular editor: install, schema, self-check, the bootstrap instruction, and how to add a reader for a host that is not yet supported. |
| [`docs/memory/adr-001-kg-as-engine.md`](docs/memory/adr-001-kg-as-engine.md) | Architecture decision: the knowledge graph is the runtime *engine* via one graph-first pipeline, not a documentation-only artifact. |
| [`docs/memory/kg-sync-and-maintenance.md`](docs/memory/kg-sync-and-maintenance.md) | The one-way file → database sync contract that keeps authored knowledge and runtime behavior in agreement. |
| [`docs/memory/team-of-instances.md`](docs/memory/team-of-instances.md) | **A team of instances**: partners sync their curated knowledge into the owner's store with a token, search their own slice plus what the owner shares, and cannot touch the owner's table. |
| [`docs/memory/team-command.md`](docs/memory/team-command.md) | **`agentloom-team`**: a person's messages and shares on their team's server, and the server tools it needs. |
| [`docs/workflow/workflow-engine.md`](docs/workflow/workflow-engine.md) | **Workflows with several models**: code decides, one vendor's model works, another's reviews; money limits, a leak check, replayable records, and why the second run is cheaper than the first. |
| [`docs/agents/operational-agent-productization-playbook.md`](docs/agents/operational-agent-productization-playbook.md) | An 8-step process for turning a manual workflow into a governed, token-protected, dispatchable MCP agent. |

## Relationship to the ecosystem

Four roles across the AgentLoom family — split by *what they are* and by *agent lifecycle phase*:

| Repo | Role | Lifecycle phase | Current release |
|------|------|-----------------|-----------------|
| [**co-agenticOS**](https://github.com/Keven1894/co-agenticOS) | Governance **spec** — culture, five governance principles every field inherits, and per-field domain packs | sets the rules | [v1.2.0](https://github.com/Keven1894/co-agenticOS/releases/tag/v1.2.0) |
| [**AgentLoom**](https://github.com/Keven1894/AgentLoom) | Build **framework** — knowledge-graph governance, validators, propose-review-accept, the skill contract (`agentloom-skills`), a general skill set, and the specification of the execution mechanisms that enforce the principles | **authoring time** (build & govern the agent) | [v3.10.0](https://github.com/Keven1894/AgentLoom/releases/tag/v3.10.0) |
| **AgentLoom Runtime** (this repo) | Runtime **library** — four-tier memory including cross-machine working-session memory, federated and deep retrieval, file→DB sync, effect gating, and authenticated callers | **run time** (the deployed agent remembers, retrieves and acts within its boundaries) | [v0.14.0](https://github.com/Keven1894/agentloom-runtime/releases/tag/v0.14.0) |
| [**agentloom-reference-instance**](https://github.com/Keven1894/agentloom-reference-instance) | A minimal, working **instance** made by `agentloom init`, with a 15-minute quick start that CI runs on three operating systems | start here: from clone to the first checkpoint | — |
| [**ucgis-agentloom-2026-workshop**](https://github.com/Keven1894/ucgis-agentloom-2026-workshop) | A frozen teaching **instance** — a worked, forkable example from the UCGIS 2026 workshop | a snapshot of an earlier release | — |

In one line:

> **co-agenticOS** sets the rules → **AgentLoom** is the framework you build and
> govern an agent with (authoring time) → **AgentLoom Runtime** is the library the
> deployed agent uses to remember, retrieve and act within its boundaries (run time) →
> **`agentloom-reference-instance`** (and the UCGIS workshop snapshot) put all of them to work.

The key boundary is **AgentLoom (authoring time) vs AgentLoom Runtime (run
time)**: AgentLoom is how you *build and govern* an agent's knowledge; this repo
is what the agent *uses while running in production*.

## Contributing

See [`CONTRIBUTORS.md`](CONTRIBUTORS.md). Report bugs or request features via [GitHub Issues](https://github.com/Keven1894/agentloom-runtime/issues/new/choose).

## License

Code: [MIT](LICENSE). Documentation and design content may be reused under the
same permissive terms.

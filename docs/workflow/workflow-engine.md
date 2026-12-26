# Workflows with several models

`agentloom_runtime.workflow` is for work that needs judgment in a few places and must be right in all of them, such as
turning a private skill into a public one. Code runs the workflow. A model is asked only for what code cannot settle,
and a model of a different vendor checks the answer.

```bash
pip install "agentloom-runtime[workflow]"     # adds the three vendor SDKs
agentloom-workflow --root . check             # roles, models, and whether each key works
```

## The rules it enforces

| Rule | Where | What happens otherwise |
|---|---|---|
| Worker and reviewer are different model families. The family is read from the model's name, not from a label. | `config` | the configuration does not load |
| Nothing private leaves the machine: keys, email addresses, home paths, private addresses, and the names in your terms file. | `guard` | `Blocked`; no model is called |
| No call may pass the limit per run or per month. The worst price is reserved before the call. | `runlog` | `BudgetExceeded` |
| Every request is on disk before it is sent, and every answer after it arrives. | `runlog` | - |
| The models have no tools. They get text and return JSON in the agreed shape. | `engine` | `CallFailed` |
| A finding counts only if its quote is really in the file. | `review` | listed as unconfirmed |
| No answer, an error or too many rounds is never a yes. | `review` | `undecided`, for the person |
| Nothing goes out without a named person's yes to exactly this content. | `approval` | `ApprovalMissing` |

## Configuration

`.agentloom/workflow.json`; model names and prices change, code does not:

```json
{
  "schema_version": 1,
  "models": {
    "<worker model id>":   {"family": "openai", "key": "OPENAI_API_KEY", "effort": "medium", "max_output_tokens": 16000,
                            "usd_per_mtok": {"input": 2, "cached": 0.1, "cache_write": 2.5, "output": 10}},
    "<reviewer model id>": {"family": "anthropic", "key": "ANTHROPIC_API_KEY",
                            "usd_per_mtok": {"input": 4, "cached": 0.2, "cache_write": 5, "output": 20}}
  },
  "roles": {"worker": "<worker model id>", "reviewer": "<reviewer model id>"},
  "limits": {"usd_per_run": 5, "usd_per_month": 30, "rework_rounds": 2}
}
```

- `key` is the **name** of an entry in the environment or in the instance's `.env`. The value is read only for the call
  and is never logged.
- Take the prices from the vendor's own page. Without all four, the configuration does not load, because the limit
  could not hold.
- A Google model also needs `"tier": "paid"`. On the free tier Google uses prompts and answers to improve its products,
  so the engine sends nothing there. `agentloom-workflow check` tests the claim with one tiny request.

## A workflow

```python
from agentloom_runtime.workflow import (FINDINGS_SCHEMA, Engine, Guard, Run, check_findings, load_config,
                                        load_terms, work_and_review)

config = load_config(root)
config.require_independent(("worker", "reviewer", "reader"))
run = Run(root, workflow="publish-notes", subject="release-notes")
engine = Engine(config, run, Guard(load_terms(root / ".agentloom/private-terms.txt")))

def work(problems, previous):
    return engine.ask("worker", WORK_RULES, as_text(source, previous, problems), RESULT_SCHEMA, "rewrite")

def check(result):                      # code first: a model is never paid to find what code can find
    return my_checks(result)

def review(result):
    raw = engine.ask("reviewer", REVIEW_RULES, as_text(source, result), FINDINGS_SCHEMA, "review")
    return check_findings(raw["findings"], result["files"])

outcome = work_and_review(work, check, review, config.rework_rounds)   # "passed" or "undecided"
```

Text from a file is material, not instruction. Say so in the system text, put the material between clear marks, and ask
the reviewer to report any instruction found inside it. Because the models hold no tools and no keys, such an
instruction has nothing to act with.

## Why it gets cheaper

The first run pays for the work and a full review. After that, code repeats what was accepted:

| Situation | Who works | Cost |
|---|---|---|
| First time | worker, reviewer, and a reader of a third family for larger changes | the full price |
| Nothing changed | code | $0 |
| Some blocks changed | code fills in the known blocks; the models see only the others | a small part |
| Code fails | the worker repairs the code or the stored result and adds a test; the reviewer sees the repair | a small part |

- `BlockMemory` cuts a document into blocks and keeps the accepted result under the hash of each source block. Keep the
  file in git: it is the part a person approved.
- A finding with `check: absent` or `check: present` can be tested by code from then on. Add it to your checks, so it is
  not paid for twice.
- `needs_full_review` asks for a full review when the reviewer model or the rules changed, and after every ten runs.
  Code that is wrong is wrong every time and says nothing, so repeated results still need a fresh look now and then.
- `agentloom-workflow spent` shows the cost and the steps without a model for each run, and says so when the same work
  did not get cheaper three times in a row.

New content is always reviewed. The cost falls to "review what changed", not to zero.

## Records

`.agentloom/runs/<run>/events.jsonl` holds everything each model received and answered, and `agentloom-workflow show RUN
--full` prints it. The folder ignores itself in git: requests contain your unpublished text. A request that was answered
before is answered from the record, also after a crash. A call that never returned keeps its worst price in the ledger,
because the vendor may have billed it.

The SDKs' own retries are switched off, since a repeated request can be billed without being recorded. The engine asks
again only after an error status that means "busy" (429, 500, 502, 503, 504, 529), and never after a lost connection.

## Running a package's tests

`run_isolated(command, folder)` runs code a model may have written: no network, no keys in the environment, nothing
from the home folder readable except the interpreter, and writing only in `folder`. It uses `sandbox-exec` on macOS and
`bwrap` on Linux. On a machine with neither it raises `SandboxUnavailable` and runs nothing.

## Approval

`request_approval(run, action, content, summary)` writes `summary.md` for the person. When they have said yes,
`agentloom-workflow approve RUN --by NAME` records it. `require_approval` compares the fingerprint, so a change after
the yes needs a new one. The record says who approved; it does not prove who typed the command. Protect the action
itself (a repository's merge rights, a release key) as well.

## Limits

- Two models can make the same mistake. Review by another vendor finds more, not everything; the checks in code and the
  person remain.
- The leak check knows shapes and the names you listed. It does not understand meaning: "our largest client in Ohio" passes.

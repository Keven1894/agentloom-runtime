"""The workflow engine: what may leave, what it costs, what is recorded, and who decides."""

from __future__ import annotations

import json
import socket
import sys
from types import SimpleNamespace as NS

import pytest

from agentloom_runtime.workflow import (
    ApprovalMissing, Blocked, BlockMemory, BudgetExceeded, CallFailed, ConfigError, Engine, FINDINGS_SCHEMA, Finding,
    Guard, Ledger, Run, approve, check_findings, fingerprint, load_config, load_terms, request_approval,
    require_approval, split_blocks, work_and_review,
)
from agentloom_runtime.workflow import cli, providers
from agentloom_runtime.workflow.config import Keyring, parse_config
from agentloom_runtime.workflow.memory import needs_full_review
from agentloom_runtime.workflow.providers import Reply, Usage
from agentloom_runtime.workflow.sandbox import SandboxUnavailable, run_isolated

PRICES = {"input": 2, "cached": 0.1, "cache_write": 2.5, "output": 10}
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answer"],
          "properties": {"answer": {"type": "string"}}}
FAKE_KEY = "not-a-real-key-but-secret"


def config(**limits):
    return {
        "schema_version": 1,
        "models": {
            "gpt-test": {"family": "openai", "key": "K1", "usd_per_mtok": PRICES, "max_output_tokens": 1000},
            "claude-test": {"family": "anthropic", "key": "K2", "usd_per_mtok": PRICES, "max_output_tokens": 1000},
            "gemini-test": {"family": "google", "key": "K3", "usd_per_mtok": PRICES, "max_output_tokens": 1000,
                            "tier": "paid"},
        },
        "roles": {"worker": "gpt-test", "reviewer": "claude-test", "reader": "gemini-test"},
        "limits": {"usd_per_run": 1, "usd_per_month": 2, "rework_rounds": 2, **limits},
    }


class Fake:
    """Stands in for the vendors: answers from a list, remembers what it was sent."""

    def __init__(self, *answers, usage=Usage(1000, 0, 0, 100)):
        self.answers, self.usage, self.sent = list(answers), usage, []

    def __call__(self, family, params, key):
        self.sent.append((family, params, key))
        a = self.answers.pop(0) if self.answers else {"answer": "ok"}
        if isinstance(a, Exception):
            raise a
        if isinstance(a, Reply):
            return a
        return Reply(json.dumps(a), self.usage, "done", params["model"], "req_1")


def engine(tmp_path, transport, *, guard=None, **limits):
    keys = Keyring(tmp_path, {"K1": FAKE_KEY, "K2": FAKE_KEY, "K3": FAKE_KEY})
    return Engine(parse_config(config(**limits)), Run(tmp_path, "demo", "a pack"), guard or Guard(), keyring=keys,
                  transport=transport, sleep=lambda _s: None)


# --- who may check whom ---------------------------------------------------------------------------

def test_a_worker_and_a_reviewer_of_one_family_do_not_start():
    data = config()
    data["models"]["gpt-other"] = {**data["models"]["gpt-test"]}
    data["roles"]["reviewer"] = "gpt-other"
    with pytest.raises(ConfigError, match="different families"):
        parse_config(data)


def test_a_wrong_family_label_does_not_get_round_the_rule():
    data = config()
    data["models"]["gpt-other"] = {**data["models"]["claude-test"]}
    data["roles"]["reviewer"] = "gpt-other"
    with pytest.raises(ConfigError, match="not the name of a model of the anthropic family"):
        parse_config(data)


def test_three_roles_can_be_required_to_differ():
    data = config()
    parse_config(data).require_independent(("worker", "reviewer", "reader"))
    data["roles"]["reader"] = "gpt-test"
    with pytest.raises(ConfigError, match="worker and reader"):
        parse_config(data).require_independent(("worker", "reviewer", "reader"))


@pytest.mark.parametrize("change, message", [
    (lambda d: d["models"]["gpt-test"].pop("usd_per_mtok"), "without prices"),
    (lambda d: d["limits"].pop("usd_per_run"), "usd_per_run"),
    (lambda d: d["limits"].update(rework_rounds=99), "rework_rounds"),
    (lambda d: d["roles"].update(worker="gpt-nobody"), "gpt-nobody"),
    (lambda d: d["models"]["gpt-test"].pop("key"), "API key"),
])
def test_an_incomplete_configuration_is_refused(change, message):
    data = config()
    change(data)
    with pytest.raises(ConfigError, match=message):
        parse_config(data)


# --- what may leave the machine --------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "key sk-" + "a" * 30, "AIza" + "b" * 35, "glpat-" + "c" * 20, "als_" + "0123abcd_ffff", "-----BEGIN PRIVATE KEY-----",
    "token" + " = 'abcdefgh1234'", "write to jane" + "@" + "corp.org", "/Users/" + "jane/repo", "host 10." + "1.2.3",
    "ask Zelda about it",
])
def test_a_leak_is_stopped_before_any_model_is_called(tmp_path, text):
    fake = Fake()
    e = engine(tmp_path, fake, guard=Guard({"Zelda": "the owner"}))
    with pytest.raises(Blocked):
        e.ask("worker", "do it", "line one\n" + text, SCHEMA, "t")
    assert fake.sent == [] and e.run.model_calls == 0 and e.run.spent == 0
    log = (e.run.dir / "events.jsonl").read_text()
    assert "blocked" in log and "a" * 30 not in log and "model_request" not in log


def test_ordinary_text_passes_the_guard():
    assert Guard({"Zelda": None}).scan("Run `team check`, see https://example.com and me@example.com; token: <yours>") == []


def test_terms_with_a_replacement_can_be_applied(tmp_path):
    path = tmp_path / "terms.txt"
    path.write_text("# people\nZelda => the owner\nAcme Corp\n")
    guard = Guard(load_terms(path))
    text = guard.replace_names("zelda met Acme Corp; Zeldas stays")
    assert text == "the owner met Acme Corp; Zeldas stays"
    assert [x.shown for x in guard.scan(text)] == ["Acme Corp"]


# --- calls, money, records ---------------------------------------------------------------------------

def test_the_record_holds_everything_the_model_saw_and_no_key(tmp_path):
    fake = Fake({"answer": "yes"})
    e = engine(tmp_path, fake)
    assert e.ask("worker", "be brief", "is it?", SCHEMA, "t") == {"answer": "yes"}
    family, params, key = fake.sent[0]
    assert key == FAKE_KEY
    (request,) = e.run.events("model_request")
    assert request["params"] == params and request["family"] == family == "openai"
    (reply,) = e.run.events("model_reply")
    assert reply["usd"] == pytest.approx((1000 * 2 + 100 * 10) / 1e6) == pytest.approx(e.run.spent)
    for path in (tmp_path / ".agentloom").rglob("*"):
        assert path.is_dir() or FAKE_KEY not in path.read_text()
    assert (tmp_path / ".agentloom/runs/.gitignore").read_text() == "*\n"


def test_the_same_request_is_not_paid_twice_not_even_by_a_later_run(tmp_path):
    fake = Fake({"answer": "first"}, {"answer": "second"})
    a = engine(tmp_path, fake)
    a.ask("worker", "s", "u", SCHEMA, "t")
    b = engine(tmp_path, fake)
    assert b.ask("worker", "s", "u", SCHEMA, "t") == {"answer": "first"}
    assert len(fake.sent) == 1 and b.run.spent == 0 and b.run.model_calls == 0
    assert b.ask("worker", "s", "u", SCHEMA, "t", fresh=True) == {"answer": "second"}


def test_a_call_that_could_pass_the_limit_is_not_made_and_the_work_resumes(tmp_path):
    fake = Fake({"answer": "1"}, {"answer": "2"}, usage=Usage(0, 0, 0, 1000))
    e = engine(tmp_path, fake, usd_per_run=0.015)
    e.ask("worker", "s", "one", SCHEMA, "t")
    with pytest.raises(BudgetExceeded, match="this run"):
        e.ask("worker", "s", "two", SCHEMA, "t")
    assert len(fake.sent) == 1
    again = engine(tmp_path, fake, usd_per_run=0.015)
    assert again.ask("worker", "s", "one", SCHEMA, "t") == {"answer": "1"}  # free
    assert again.ask("worker", "s", "two", SCHEMA, "t") == {"answer": "2"}
    assert len(fake.sent) == 2


def test_the_month_limit_counts_every_run(tmp_path):
    fake = Fake(usage=Usage(0, 0, 0, 1000))
    for i in range(3):
        engine(tmp_path, fake, usd_per_month=0.045).ask("worker", "s", str(i), SCHEMA, "t")
    with pytest.raises(BudgetExceeded, match="-"):
        engine(tmp_path, fake, usd_per_month=0.04).ask("worker", "s", "more", SCHEMA, "t")


def test_a_busy_vendor_is_asked_again_and_only_the_answer_is_paid(tmp_path):
    busy = RuntimeError("high demand")
    busy.status_code = 503
    fake = Fake(busy, busy, {"answer": "at last"})
    e = engine(tmp_path, fake)
    assert e.ask("worker", "s", "u", SCHEMA, "t") == {"answer": "at last"}
    assert len(e.run.events("model_error")) == 2 and e.run.spent == pytest.approx(0.003)
    always = engine(tmp_path, Fake(*[busy] * 9))
    with pytest.raises(CallFailed, match="high demand"):
        always.ask("worker", "s", "other", SCHEMA, "t")
    assert len(always.run.events("model_request")) == 4 and always.run.spent == 0


def test_a_timeout_is_not_repeated_because_it_may_have_been_billed(tmp_path):
    fake = Fake(TimeoutError("slow"), {"answer": "x"})
    with pytest.raises(CallFailed):
        engine(tmp_path, fake).ask("worker", "s", "u", SCHEMA, "t")
    assert len(fake.sent) == 1


@pytest.mark.parametrize("tier", ["free", None])
def test_nothing_is_sent_on_a_tier_that_keeps_the_content(tmp_path, tier):
    data = config()
    data["models"]["gemini-test"].pop("tier")
    if tier:
        data["models"]["gemini-test"]["tier"] = tier
    fake = Fake()
    e = Engine(parse_config(data), Run(tmp_path, "demo", "p"), Guard(), keyring=Keyring(tmp_path, {"K3": FAKE_KEY}),
               transport=fake)
    with pytest.raises(ConfigError, match="free tier"):
        e.ask("reader", "s", "u", SCHEMA, "t")
    assert fake.sent == []


def test_a_lost_connection_counts_at_the_worst_price_and_a_refused_request_at_zero(tmp_path):
    lost = engine(tmp_path, Fake(TimeoutError("no answer")))
    with pytest.raises(CallFailed):
        lost.ask("worker", "s", "u", SCHEMA, "t")
    assert lost.run.spent > 0.01
    error = RuntimeError("bad key sk-" + "z" * 24)
    error.status_code = 401
    refused = engine(tmp_path, Fake(error))
    with pytest.raises(CallFailed) as caught:
        refused.ask("worker", "s", "u2", SCHEMA, "t")
    assert refused.run.spent == 0 and "zzz" not in str(caught.value)
    assert "zzz" not in (refused.run.dir / "events.jsonl").read_text()


@pytest.mark.parametrize("reply", [
    Reply('{"answer": "half', Usage(1, 0, 0, 1), "length"), Reply("", Usage(1, 0, 0, 1), "refused"),
    Reply("not json", Usage(1, 0, 0, 1), "done"), Reply('{"other": 1}', Usage(1, 0, 0, 1), "done"),
])
def test_an_unusable_answer_is_a_failure_and_is_not_reused(tmp_path, reply):
    fake = Fake(reply, {"answer": "good"})
    e = engine(tmp_path, fake)
    with pytest.raises(CallFailed):
        e.ask("reviewer", "s", "u", SCHEMA, "t")
    assert e.run.spent > 0
    assert e.ask("reviewer", "s", "u", SCHEMA, "t") == {"answer": "good"}


def test_no_request_carries_tools_and_each_vendor_gets_its_own_shape():
    cfg = parse_config(config())
    shapes = {r: providers.build(cfg.model_for(r), "SYS", "USER", SCHEMA, "t") for r in cfg.roles}
    assert all("tools" not in p for p in shapes.values())
    assert shapes["worker"] == {
        "model": "gpt-test", "instructions": "SYS", "input": "USER", "store": False,
        "reasoning": {"effort": "medium"}, "max_output_tokens": 1000,
        "text": {"format": {"type": "json_schema", "name": "t", "schema": SCHEMA, "strict": True}}}
    assert shapes["reviewer"] == {
        "model": "claude-test", "system": "SYS", "messages": [{"role": "user", "content": "USER"}], "max_tokens": 1000,
        "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}}}
    assert shapes["reader"] == {
        "model": "gemini-test", "system_instruction": "SYS", "input": "USER", "store": False,
        "generation_config": {"max_output_tokens": 1000, "thinking_level": "medium"},
        "response_format": {"type": "text", "mime_type": "application/json", "schema": SCHEMA}}


def test_usage_is_read_the_same_way_from_each_vendor():
    openai = NS(usage=NS(input_tokens=100, output_tokens=7, input_tokens_details=NS(cached_tokens=60, cache_write_tokens=10)),
                output=[], output_text="x", status="completed", model="m", id="i")
    assert providers.read_openai(openai).usage == Usage(30, 60, 10, 7)
    google = NS(usage=NS(total_input_tokens=100, total_cached_tokens=60, total_output_tokens=5, total_thought_tokens=2),
                output_text="x", status="completed", model="m", id="i")
    assert providers.read_google(google).usage == Usage(40, 60, 0, 7)
    claude = NS(usage=NS(input_tokens=30, cache_read_input_tokens=60, cache_creation_input_tokens=10, output_tokens=7),
                content=[NS(type="thinking"), NS(type="text", text="x")], stop_reason="end_turn", model="m", id="i")
    assert providers.read_anthropic(claude) == Reply("x", Usage(30, 60, 10, 7), "done", "m", "i")


@pytest.mark.parametrize("reply, stop", [
    (lambda: providers.read_openai(NS(usage=NS(input_tokens=1, output_tokens=1), output=[], output_text="",
                                      status="incomplete", model="m", id="i")), "length"),
    (lambda: providers.read_openai(NS(usage=NS(input_tokens=1, output_tokens=1), output_text="", status="completed",
                                      output=[NS(content=[NS(type="refusal")])], model="m", id="i")), "refused"),
    (lambda: providers.read_google(NS(usage=NS(total_input_tokens=1, total_output_tokens=1), output_text=None,
                                      status="failed", model="m", id="i")), "refused"),
    (lambda: providers.read_anthropic(NS(usage=NS(input_tokens=1, output_tokens=1, cache_read_input_tokens=None,
                                                  cache_creation_input_tokens=None), content=[], stop_reason="refusal",
                                         model="m", id="i")), "refused"),
])
def test_an_unfinished_or_refused_answer_is_never_done(reply, stop):
    assert reply().stop == stop


# --- cheaper with use ----------------------------------------------------------------------------------

DOC = """---
name: a

description: b
---

# Title

Para one
goes on.

```bash
a

b
```

- item
"""


def test_blocks_put_together_are_the_document():
    blocks = split_blocks(DOC)
    assert "".join(b.text + b.gap for b in blocks) == DOC
    assert [b.text.splitlines()[0] for b in blocks] == ["---", "# Title", "Para one", "```bash", "- item"]
    code = "import a\n\n\ndef f():\n    x = 1\n\n    return x\n\n\nclass B:\n\n    y = 2\n"
    parts = split_blocks(code, code=True)
    assert "".join(b.text + b.gap for b in parts) == code
    assert [b.text.splitlines()[0] for b in parts] == ["import a", "def f():", "class B:"]


def test_code_repeats_what_was_accepted_and_names_what_is_new():
    memory, blocks = BlockMemory(), split_blocks(DOC)
    assert memory.unknown("f.md", blocks) == [0, 1, 2, 3, 4]
    for b in blocks:
        memory.learn("f.md", b.text, None if b.text == "- item" else b.text.replace("Para", "Paragraph"))
    assert memory.render("f.md", blocks) == DOC.replace("Para", "Paragraph").replace("\n- item\n", "")
    changed = split_blocks(DOC.replace("Para one", "Para two"))
    assert memory.unknown("f.md", changed) == [2]
    assert memory.unknown("other.md", blocks) == [0, 1, 2, 3, 4]  # the same words elsewhere are another case
    memory.keep_only([("f.md", b.text) for b in blocks[:2]])
    assert len(memory.entries) == 2


def test_a_full_review_comes_back_by_itself():
    ok = {"reviewer": "m", "rules": "r", "runs_since": 3}
    assert needs_full_review(ok, reviewer="m", rules="r") is None
    assert needs_full_review({}, reviewer="m", rules="r")
    assert "model" in needs_full_review(ok, reviewer="n", rules="r")
    assert "rules" in needs_full_review(ok, reviewer="m", rules="q")
    assert "10 runs" in needs_full_review({**ok, "runs_since": 10}, reviewer="m", rules="r")


def test_work_that_does_not_get_cheaper_is_reported(tmp_path, capsys):
    ledger = Ledger(tmp_path)
    row = {"workflow": "demo", "outcome": "passed", "steps": 3, "steps_without_model": 1}
    for n, usd in enumerate((1.0, 1.0, 1.1, 1.2)):
        assert not ledger.not_getting_cheaper("demo", "p")
        ledger.close_run(f"r{n}", subject="p", usd=usd, **row)
    assert ledger.not_getting_cheaper("demo", "p")
    assert cli.main(["--root", str(tmp_path), "spent"]) == 0
    assert capsys.readouterr().out.count("did not get cheaper") == 1
    ledger.close_run("r9", subject="p", usd=0.0, **row)
    assert not ledger.not_getting_cheaper("demo", "p")


# --- review and approval ----------------------------------------------------------------------------------

def finding(quote="old command", severity="must_fix", file="a.md"):
    return {"file": file, "quote": quote, "problem": "p", "fix": "f", "severity": severity,
            "check": {"kind": "none", "text": ""}}


def test_a_finding_without_a_true_quote_does_not_count():
    files = {"a.md": "Run the old\n  command now."}
    good, bad = check_findings([finding(), finding("invented words"), finding(file="b.md"), finding("")], files)
    assert len(good) == 1 and len(bad) == 3


def test_the_loop_reworks_then_passes_and_code_checks_come_first():
    seen, reviews = [], []

    def work(problems, previous):
        seen.append(list(problems))
        return len(seen)

    def review(value):
        reviews.append(value)
        return ([Finding("a", "q", "wrong", "fix", "must_fix")] if value == 2 else []), []

    out = work_and_review(work, lambda v: ["broken link"] if v == 1 else [], review, rounds=2)
    assert out.status == "passed" and out.value == 3 and out.rounds == 3
    assert seen[0] == [] and seen[1] == ["broken link"] and "wrong" in seen[2][0]
    assert reviews == [2, 3]  # the version code rejected was never sent to the reviewer


def test_no_agreement_goes_to_the_person():
    bad = ([Finding("a", "q", "still wrong", "fix", "must_fix")], [])
    out = work_and_review(lambda p, v: 1, lambda v: [], lambda v: bad, rounds=2)
    assert out.status == "undecided" and "still wrong" in out.open[0] and out.rounds == 3


def test_the_findings_schema_fits_the_strict_dialect():
    def walk(node):
        if node.get("type") == "object":
            assert node["additionalProperties"] is False and set(node["required"]) == set(node["properties"])
        for child in [*node.get("properties", {}).values(), *([node["items"]] if "items" in node else [])]:
            walk(child)

    walk(FINDINGS_SCHEMA)


def test_nothing_goes_out_without_a_yes_to_exactly_this_content(tmp_path, capsys):
    run = Run(tmp_path, "demo", "p")
    with pytest.raises(ApprovalMissing):
        approve(run, "Zelda")
    request_approval(run, "open a pull request", fingerprint({"a": "1"}), "# Summary")
    with pytest.raises(ApprovalMissing, match="nobody"):
        require_approval(run, "open a pull request", fingerprint({"a": "1"}))
    assert cli.main(["--root", str(tmp_path), "approve", run.id, "--by", " "]) == 1
    assert cli.main(["--root", str(tmp_path), "approve", run.id, "--by", "Zelda"]) == 0
    assert require_approval(run, "open a pull request", fingerprint({"a": "1"}))["by"] == "Zelda"
    with pytest.raises(ApprovalMissing, match="not what would go out"):
        require_approval(run, "open a pull request", fingerprint({"a": "2"}))
    with pytest.raises(ApprovalMissing):
        require_approval(run, "publish a release", fingerprint({"a": "1"}))
    assert cli.main(["--root", str(tmp_path), "show", run.id]) == 0
    assert "approved" in capsys.readouterr().out


# --- keys and the sandbox -------------------------------------------------------------------------------------

def test_keys_come_by_entry_name_and_are_never_shown(tmp_path):
    (tmp_path / ".env").write_text("# c\nmy-api-key = 'abc'\nexport OTHER=\"d\"\nEMPTY=\n")
    keys = Keyring(tmp_path, {})
    assert keys.get("my-api-key") == "abc" and keys.get("OTHER") == "d" and "abc" not in repr(keys)
    with pytest.raises(ConfigError, match="EMPTY"):
        keys.get("EMPTY")


def test_the_config_file_is_read_from_the_instance(tmp_path):
    with pytest.raises(ConfigError, match="no .agentloom/workflow.json"):
        load_config(tmp_path)
    (tmp_path / ".agentloom").mkdir()
    (tmp_path / ".agentloom/workflow.json").write_text(json.dumps(config()))
    assert load_config(tmp_path).model_for("reviewer").family == "anthropic"


def test_package_code_runs_without_keys_network_or_the_home_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", FAKE_KEY)
    server = socket.create_server(("127.0.0.1", 0))
    script = (
        "import os, socket, pathlib\n"
        "print('KEY' if 'SOME_API_KEY' in os.environ else 'nokey')\n"
        f"try:\n    socket.create_connection(('127.0.0.1', {server.getsockname()[1]}), 2); print('NET')\n"
        "except OSError: print('nonet')\n"
        f"try:\n    list(pathlib.Path({str(__import__('pathlib').Path.home())!r}).iterdir()); print('HOME')\n"
        "except OSError: print('nohome')\n"
        "pathlib.Path('made.txt').write_text('x'); print('wrote')\n"
        "try:\n    pathlib.Path('../escaped.txt').write_text('x'); print('ESCAPED')\n"
        "except OSError: print('kept in')\n")
    work = tmp_path / "work"
    work.mkdir()
    try:
        done = run_isolated([sys.executable, "-c", script], work, timeout=60)
    except SandboxUnavailable:
        pytest.skip("no sandbox on this machine")
    finally:
        server.close()
    if done.returncode and ("sandbox_apply" in done.stderr or "No permissions to create" in done.stderr):
        pytest.skip("this test itself runs in a sandbox that allows no other")
    assert done.stdout.split("\n")[:5] == ["nokey", "nonet", "nohome", "wrote", "kept in"], done.stderr
    assert (work / "made.txt").exists() and not (tmp_path / "escaped.txt").exists()


def test_without_a_sandbox_the_code_does_not_run(tmp_path, monkeypatch):
    monkeypatch.setattr("agentloom_runtime.workflow.sandbox.shutil.which", lambda _name: None)
    with pytest.raises(SandboxUnavailable):
        run_isolated([sys.executable, "-c", "print(1)"], tmp_path)

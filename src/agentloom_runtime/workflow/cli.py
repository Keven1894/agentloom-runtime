"""``agentloom-workflow``: look at the configuration, the money and the records; record a person's approval.

    agentloom-workflow check                 the roles, their models, and whether each key works (well under a cent)
    agentloom-workflow spent                 this month and the last runs
    agentloom-workflow show RUN [--full]     what each model received and answered
    agentloom-workflow approve RUN --by NAME after that person has read the run's summary.md and said yes
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional, Sequence

from agentloom_runtime.console import use_utf8
from agentloom_runtime.workflow.approval import ApprovalMissing, approve
from agentloom_runtime.workflow.config import ConfigError, Keyring, load_config
from agentloom_runtime.workflow.runlog import RUNS_DIR, Ledger, Run, now


def model_visible(family: str, model: str, key: str) -> bool:
    """Ask the vendor whether this key can use the model. Listing models is free."""
    if family == "openai":
        import openai

        return any(m.id == model for m in openai.OpenAI(api_key=key, timeout=30).models.list())
    if family == "google":
        from google import genai

        client = genai.Client(api_key=key, http_options={"timeout": 30_000})
        return any((m.name or "").split("/")[-1] == model for m in client.models.list())
    import anthropic

    return any(m.id == model for m in anthropic.Anthropic(api_key=key, timeout=30).models.list(limit=1000))


#: A Gemini model without a free tier: a free key gets "limit: 0 ... on Free Tier" for it, a paid key a tiny answer.
GOOGLE_PAID_ONLY = "gemini-4-neon"


def google_tier(key: str) -> str:
    """"paid", "free" or "unknown", from one request of a few tokens."""
    from google import genai

    client = genai.Client(api_key=key, http_options={"timeout": 60_000, "retry_options": {"attempts": 1}})
    try:
        client.interactions.create(model=GOOGLE_PAID_ONLY, input="Say yes.", store=False,
                                   generation_config={"max_output_tokens": 200, "thinking_level": "low"})
        return "paid"
    except Exception as exc:  # noqa: BLE001
        return "free" if "free tier" in str(exc).lower() else "unknown"


def open_run(root: Path, run_id: str) -> Run:
    if "/" in run_id or not (root / RUNS_DIR / run_id / "events.jsonl").is_file():
        raise SystemExit(f"no run {run_id!r} in {root / RUNS_DIR}")
    start = json.loads((root / RUNS_DIR / run_id / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    return Run(root, start["workflow"], start["subject"], run_id=run_id)


def main(argv: Optional[Sequence[str]] = None) -> int:
    use_utf8()
    ap = argparse.ArgumentParser(prog="agentloom-workflow", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=".", help="instance root (default: current folder)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("spent")
    p = sub.add_parser("show")
    p.add_argument("run")
    p.add_argument("--full", action="store_true", help="print the whole requests and answers")
    p = sub.add_parser("approve")
    p.add_argument("run")
    p.add_argument("--by", required=True)
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()

    if a.cmd == "check":
        try:
            config, keys, ok = load_config(root), Keyring(root), True
            for role, model in config.roles.items():
                spec = config.models[model]
                try:
                    seen = model_visible(spec.family, model, keys.get(spec.key))
                    note = "ready" if seen else "this key cannot use the model"
                    if seen and spec.family == "google":
                        tier = google_tier(keys.get(spec.key))
                        if tier != "paid":
                            seen, note = False, f"the key's tier is {tier}: turn on billing first, nothing is sent until then"
                    if seen and spec.refusal():
                        seen, note = False, spec.refusal()
                except ConfigError as exc:
                    seen, note = False, str(exc)
                except Exception as exc:  # noqa: BLE001
                    seen, note = False, f"{type(exc).__name__}: the key or the connection does not work"
                ok = ok and seen
                print(f"{role:<10} {model:<22} {spec.family:<10} {note}")
        except ConfigError as exc:
            print(f"[agentloom-workflow] {exc}")
            return 1
        print(f"limits     ${config.usd_per_run:g} a run, ${config.usd_per_month:g} a month")
        return 0 if ok else 1
    if a.cmd == "spent":
        ledger = Ledger(root)
        month = f"{now():%Y-%m}"
        print(f"{month}: ${ledger.spent(month=month):.2f}")
        for r in ledger.runs()[-15:]:
            print(f"  {r['at'][:16]}  ${r['usd']:.2f}  {r['steps_without_model']}/{r['steps']} steps without a model  "
                  f"{r['outcome']:<10} {r['run']}")
            latest = ledger.runs(r["workflow"], r["subject"])[-1]["run"] == r["run"]
            if latest and ledger.not_getting_cheaper(r["workflow"], r["subject"]):
                print("      ! the last three runs of this work did not get cheaper")
        return 0
    run = open_run(root, a.run)
    if a.cmd == "show":
        for e in run.events():
            detail = {k: v for k, v in e.items() if k not in ("at", "event")}
            text = json.dumps(detail, ensure_ascii=False, indent=2 if a.full else None)
            print(f"{e['at'][11:19]} {e['event']:<18} {text if a.full or len(text) < 200 else text[:200] + '…'}")
        return 0
    try:
        record = approve(run, a.by)
    except ApprovalMissing as exc:
        print(f"[agentloom-workflow] {exc}")
        return 1
    print(f"approved by {record['by']}: {record['action']} ({record['content'][:12]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

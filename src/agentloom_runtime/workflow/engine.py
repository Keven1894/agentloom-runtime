"""The only door between a workflow and a model."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Callable, Mapping, Optional

import jsonschema

from agentloom_runtime.workflow import providers
from agentloom_runtime.workflow.config import ConfigError, Keyring, ModelSpec, WorkflowConfig
from agentloom_runtime.workflow.guard import RULES, Guard, Leak
from agentloom_runtime.workflow.runlog import BudgetExceeded, Run, digest, now

#: The vendor said "busy" or "too many requests" and generated nothing, so asking again costs nothing extra.
BUSY = frozenset({429, 500, 502, 503, 504, 529})
WAITS = (5, 20, 60)
Transport = Callable[[str, Mapping[str, Any], str], providers.Reply]


class Blocked(RuntimeError):
    """The text holds something that may not leave this machine; no model was called."""

    def __init__(self, leaks: list[Leak]):
        self.leaks = leaks
        super().__init__("not sent to any model:\n  " + "\n  ".join(map(str, leaks)))


class CallFailed(RuntimeError):
    """The call gave no usable answer. A workflow treats this as "not passed", never as a yes."""


def _scrub(text: str) -> str:
    for rule, rx in RULES:
        if rule == "credential":
            text = rx.sub("[removed]", text)
    return re.sub(r"\bsk-\S+", "[removed]", text)[:300]


class Engine:
    """Ask a role for JSON in a fixed shape. The model gets text only: no tools, no files, no network, no keys."""

    def __init__(self, config: WorkflowConfig, run: Run, guard: Guard, *, keyring: Optional[Keyring] = None,
                 transport: Transport = providers.send, sleep: Callable[[float], None] = time.sleep):
        self.config, self.run, self.guard = config, run, guard
        self._keys = keyring or Keyring(run.root)
        self._transport, self._sleep = transport, sleep

    def ask(self, role: str, system: str, user: str, schema: Mapping[str, Any], name: str,
            *, fresh: bool = False) -> dict[str, Any]:
        """``fresh`` pays again for a request that was already answered (repeated trials)."""
        spec = self.config.model_for(role)
        if spec.refusal():
            raise ConfigError(spec.refusal())
        leaks = self.guard.scan(system, "instructions") + self.guard.scan(user, "text")
        if leaks:
            self.run.log("blocked", role=role, name=name, leaks=[str(x) for x in leaks])
            raise Blocked(leaks)
        params = providers.build(spec, system, user, schema, name)
        key = digest([spec.family, params])
        saved = None if fresh else self.run.saved_reply(key)
        if saved is not None:
            self.run.log("reply_reused", role=role, name=name, request=key, text=saved["text"])
            return self._parse(saved["text"], schema)

        # Bytes / 2.5 is above the real token count for English, code and Chinese on all three vendors.
        tokens_in = len(json.dumps(params, ensure_ascii=False).encode("utf-8")) / 2.5
        worst = (tokens_in * max(spec.usd["input"], spec.usd["cache_write"])
                 + spec.max_output_tokens * spec.usd["output"]) / 1_000_000
        reply = self._send(role, spec, params, key, name, worst)
        if reply.stop != "done":
            raise CallFailed(f"{role} ({spec.model}) stopped early: {reply.stop}")
        value = self._parse(reply.text, schema)
        self.run.save_reply(key, {"text": reply.text, "model": reply.model})
        return value

    def _send(self, role: str, spec: ModelSpec, params: Mapping[str, Any], key: str, name: str,
              worst: float) -> providers.Reply:
        for wait in (*WAITS, None):
            try:
                return self._send_once(role, spec, params, key, name, worst)
            except CallFailed as exc:
                if wait is None or getattr(exc, "status", None) not in BUSY:
                    raise
            self._sleep(wait)
        raise AssertionError("unreachable")

    def _send_once(self, role: str, spec: ModelSpec, params: Mapping[str, Any], key: str, name: str,
                   worst: float) -> providers.Reply:
        self._check_budget(worst)
        api_key = self._keys.get(spec.key)
        call = uuid.uuid4().hex
        self.run.log("model_request", call=call, role=role, name=name, family=spec.family, request=key, params=params)
        self.run.ledger.reserve(self.run.id, call, worst)
        self.run.model_calls += 1
        try:
            reply = self._transport(spec.family, params, api_key)
        except Exception as exc:  # noqa: BLE001 - every vendor has its own error classes
            status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
            if isinstance(status, int):  # the vendor answered with an error: nothing was generated or billed
                self.run.ledger.settle(self.run.id, call, 0)
            message = _scrub(str(exc))
            self.run.log("model_error", call=call, error=type(exc).__name__, status=status, message=message)
            failed = CallFailed(f"{role} ({spec.model}): {type(exc).__name__} {status or ''} {message}".strip())
            failed.status = status
            raise failed from None
        usd = reply.usage.usd(spec.usd)
        self.run.ledger.settle(self.run.id, call, usd)
        self.run.log("model_reply", call=call, role=role, name=name, model=reply.model, stop=reply.stop,
                     usage=reply.usage.as_dict(), usd=round(usd, 6), request_id=reply.request_id, text=reply.text)
        return reply

    def _check_budget(self, worst: float) -> None:
        month = f"{now():%Y-%m}"
        for label, spent, limit in (("this run", self.run.spent, self.config.usd_per_run),
                                    (month, self.run.ledger.spent(month=month), self.config.usd_per_month)):
            if spent + worst > limit:
                self.run.log("budget_stop", scope=label, spent=round(spent, 4), worst=round(worst, 4), limit=limit)
                raise BudgetExceeded(f"{label}: ${spent:.2f} spent, the next call could cost ${worst:.2f}, "
                                     f"the limit is ${limit:.2f}")

    @staticmethod
    def _parse(text: str, schema: Mapping[str, Any]) -> dict[str, Any]:
        try:
            value = json.loads(text)
            jsonschema.validate(value, schema)
        except (json.JSONDecodeError, jsonschema.ValidationError) as exc:
            raise CallFailed(f"the answer does not have the agreed shape: {str(exc).splitlines()[0][:200]}") from None
        return value

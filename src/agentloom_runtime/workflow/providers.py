"""One request shape, three vendors, through their official SDKs (``pip install agentloom-runtime[workflow]``).

``build`` is pure: it returns exactly the keyword arguments the SDK gets, which is what the run log keeps. ``send``
is the only function that touches a key or the network. No request carries tools, and storage at the vendor is
switched off where the API has a switch for it. The SDKs' own retries are off: a request repeated behind the caller's
back can be billed twice and is not in the record. ``Engine`` retries what is safe to retry.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Mapping

from agentloom_runtime.workflow.config import ModelSpec

TIMEOUT_SECONDS = 600


@dataclass(frozen=True)
class Usage:
    """Tokens by price class. ``input`` is what was neither read from nor written to a cache."""

    input: int = 0
    cached: int = 0
    cache_write: int = 0
    output: int = 0  # reasoning included: every vendor bills it as output

    def usd(self, prices: Mapping[str, float]) -> float:
        return sum(getattr(self, k) * prices[k] for k in ("input", "cached", "cache_write", "output")) / 1_000_000

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class Reply:
    text: str
    usage: Usage
    stop: str  # "done" | "length" | "refused"
    model: str = ""
    request_id: str = ""


def build(spec: ModelSpec, system: str, user: str, schema: Mapping[str, Any], name: str) -> dict[str, Any]:
    """The SDK call for this model, as plain data."""
    if spec.family == "openai":
        return {
            "model": spec.model, "instructions": system, "input": user, "store": False,
            "reasoning": {"effort": spec.effort}, "max_output_tokens": spec.max_output_tokens,
            "text": {"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
        }
    if spec.family == "google":
        return {
            "model": spec.model, "system_instruction": system, "input": user, "store": False,
            "generation_config": {"max_output_tokens": spec.max_output_tokens, "thinking_level": spec.effort},
            "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
        }
    return {
        "model": spec.model, "system": system, "messages": [{"role": "user", "content": user}],
        "max_tokens": spec.max_output_tokens,
        "output_config": {"effort": spec.effort, "format": {"type": "json_schema", "schema": schema}},
    }


def send(family: str, params: Mapping[str, Any], key: str) -> Reply:
    return {"openai": _openai, "google": _google, "anthropic": _anthropic}[family](params, key)


def _n(value: Any) -> int:
    return int(value or 0)


def _openai(params: Mapping[str, Any], key: str) -> Reply:
    import openai

    r = openai.OpenAI(api_key=key, timeout=TIMEOUT_SECONDS, max_retries=0).responses.create(**params)
    return read_openai(r)


def read_openai(r: Any) -> Reply:
    details = getattr(r.usage, "input_tokens_details", None)
    cached, written = _n(getattr(details, "cached_tokens", 0)), _n(getattr(details, "cache_write_tokens", 0))
    usage = Usage(max(_n(r.usage.input_tokens) - cached - written, 0), cached, written, _n(r.usage.output_tokens))
    refused = any(getattr(part, "type", "") == "refusal"
                  for item in r.output or [] for part in getattr(item, "content", None) or [])
    stop = "refused" if refused else "done" if r.status == "completed" else "length"
    return Reply(r.output_text or "", usage, stop, r.model, r.id)


def _google(params: Mapping[str, Any], key: str) -> Reply:
    from google import genai

    client = genai.Client(api_key=key, http_options={"timeout": TIMEOUT_SECONDS * 1000, "retry_options": {"attempts": 1}})
    return read_google(client.interactions.create(**params))


def read_google(r: Any) -> Reply:
    u = r.usage
    cached = _n(getattr(u, "total_cached_tokens", 0))
    usage = Usage(max(_n(u.total_input_tokens) - cached, 0), cached, 0,
                  _n(u.total_output_tokens) + _n(getattr(u, "total_thought_tokens", 0)))
    stop = {"completed": "done", "incomplete": "length"}.get(str(r.status), "refused")
    return Reply(r.output_text or "", usage, stop, str(r.model or ""), str(r.id or ""))


def _anthropic(params: Mapping[str, Any], key: str) -> Reply:
    import anthropic

    client = anthropic.Anthropic(api_key=key, timeout=TIMEOUT_SECONDS, max_retries=0)
    with client.messages.stream(**params) as stream:  # long answers must be streamed
        return read_anthropic(stream.get_final_message())


def read_anthropic(r: Any) -> Reply:
    usage = Usage(_n(r.usage.input_tokens), _n(r.usage.cache_read_input_tokens),
                  _n(r.usage.cache_creation_input_tokens), _n(r.usage.output_tokens))
    text = "".join(b.text for b in r.content if b.type == "text")
    stop = {"end_turn": "done", "stop_sequence": "done", "refusal": "refused"}.get(r.stop_reason, "length")
    return Reply(text, usage, stop, r.model, r.id)

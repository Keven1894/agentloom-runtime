"""Deep-retrieval reader on the Anthropic SDK only (``readers-anthropic`` extra).

Ported from the reference deployment: Claude Opus 5.5 (1M context), thinking
always on for that model (adaptive), depth set with ``effort``. Streaming,
because inputs are long. Server-side refusal fallback is enabled, and a refusal
is checked before content is read.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

#: First-party list prices (USD per 1M tokens: input, output), for the trace's cost estimate.
PRICES: Mapping[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
}


class AnthropicReader:
    DEFAULT_MODEL = "claude-opus-5-5"

    def __init__(self, model: str = DEFAULT_MODEL, *, effort: str = "medium", max_tokens: int = 16000,
                 client: Any = None, prices: Optional[Mapping[str, tuple[float, float]]] = None):
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.prices = dict(prices or PRICES)
        self._client = client
        self.name = f"anthropic:{model}"

    def _get_client(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic()
        return self._client

    def read(self, system: str, user: str) -> dict[str, Any]:
        """One long-context read. Returns {text, model, usage, cost_usd, refused}."""
        with self._get_client().beta.messages.stream(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            message = stream.get_final_message()
        usage = {
            "input_tokens": message.usage.input_tokens or 0,
            "output_tokens": message.usage.output_tokens or 0,
        }
        price_in, price_out = self.prices.get(message.model, self.prices.get(self.model, (0.0, 0.0)))
        cost = usage["input_tokens"] / 1e6 * price_in + usage["output_tokens"] / 1e6 * price_out
        if message.stop_reason == "refusal":
            return {"text": "", "model": message.model, "usage": usage, "cost_usd": round(cost, 4), "refused": True}
        text = "".join(block.text for block in message.content if block.type == "text")
        return {"text": text, "model": message.model, "usage": usage, "cost_usd": round(cost, 4), "refused": False}

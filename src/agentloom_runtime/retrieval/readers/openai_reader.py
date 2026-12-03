"""Deep-retrieval reader and query helper on the OpenAI SDK only (``readers-openai`` extra).

Ported from the reference deployment. The client is created on first use and reads
``OPENAI_API_KEY`` from the environment, or is passed in.
"""

from __future__ import annotations

import json
from typing import Any, Optional


class OpenAIReader:
    DEFAULT_MODEL = "gpt-5.5"

    def __init__(self, model: str = DEFAULT_MODEL, *, max_completion_tokens: int = 12000, client: Any = None):
        self.model = model
        self.max_completion_tokens = max_completion_tokens
        self._client = client
        self.name = f"openai:{model}"

    def _get_client(self):
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI()
        return self._client

    def read(self, system: str, user: str) -> dict[str, Any]:
        """One long-context read. Returns {text, model, usage, cost_usd (None: no price table), refused}."""
        resp = self._get_client().chat.completions.create(
            model=self.model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"},
            max_completion_tokens=self.max_completion_tokens,
        )
        usage = resp.usage
        return {
            "text": resp.choices[0].message.content or "",
            "model": self.model,
            "usage": {
                "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
            },
            "cost_usd": None,
            "refused": False,
        }


class OpenAIQueryHelper:
    """Cheap JSON calls for translation and reformulation."""

    DEFAULT_MODEL = "gpt-5-mini"

    def __init__(self, model: str = DEFAULT_MODEL, *, max_completion_tokens: int = 2000, client: Any = None,
                 reader: Optional[OpenAIReader] = None):
        self.model = model
        self.max_completion_tokens = max_completion_tokens
        self._client = client if client is not None else (reader._client if reader is not None else None)

    def _get_client(self):
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI()
        return self._client

    def json(self, prompt: str) -> dict[str, Any]:
        resp = self._get_client().chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            max_completion_tokens=self.max_completion_tokens,
        )
        try:
            return json.loads(resp.choices[0].message.content or "{}")
        except ValueError:
            return {}

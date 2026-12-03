"""Readers for ``agentloom_runtime.retrieval.deep``: optional, one SDK per module.

- ``openai_reader``: ``OpenAIReader`` (long-context read) and ``OpenAIQueryHelper``
  (translation and reformulation). Needs the ``readers-openai`` extra.
- ``anthropic_reader``: ``AnthropicReader``. Needs the ``readers-anthropic`` extra.

``reader_from_spec("openai:gpt-5.5")`` builds one from a ``provider:model`` string.
The SDKs are imported only when a reader is built, so the runtime has no new hard
dependency.
"""

from __future__ import annotations

from typing import Any


def reader_from_spec(spec: str, **options: Any):
    """``openai:<model>`` or ``anthropic:<model>`` (the model may be omitted for the default)."""
    provider, _, model = spec.partition(":")
    if provider == "openai":
        from agentloom_runtime.retrieval.readers.openai_reader import OpenAIReader

        return OpenAIReader(model=model or OpenAIReader.DEFAULT_MODEL, **options)
    if provider == "anthropic":
        from agentloom_runtime.retrieval.readers.anthropic_reader import AnthropicReader

        return AnthropicReader(model=model or AnthropicReader.DEFAULT_MODEL, **options)
    raise ValueError(f"unknown reader {spec!r}; want openai:<model> or anthropic:<model>")


__all__ = ["reader_from_spec"]

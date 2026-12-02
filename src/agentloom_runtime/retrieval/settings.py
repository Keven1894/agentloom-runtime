"""Retrieval settings, read once and passed explicitly.

The reference deployment read its retrieval flags from ``os.environ`` at call time, and ``deep``
changed them for the duration of a call, which is unsafe in a server that
handles requests concurrently. Here the settings are an immutable object: build
it once (``from_env`` or by hand) and pass it, or derive a variant with
``replace``. Nothing in this package reads the environment during a call.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass
from typing import Mapping, Optional

MERGE_VARIANTS = ("round_robin", "rrf", "rrf_mnz")
RERANK_MODES = ("single", "cascade")


@dataclass(frozen=True)
class RetrievalSettings:
    #: Per-store deadline for the map step. It bounds the whole map call.
    deadline_s: float = 1.0
    #: How many merged items the reranker sees.
    pool_depth: int = 100
    #: How many items are returned.
    top_k: int = 10
    merge: str = "rrf"
    rrf_k: int = 60
    #: Items below this score (rerank score if present, else fused score) are dropped and counted.
    relevance_floor: Optional[float] = None
    #: Cross-encoder model name (e.g. ``bge``); ``None`` turns reranking off.
    rerank_model: Optional[str] = None
    rerank_mode: str = "single"
    rerank_url: str = ""
    rerank_api_key: str = dataclasses.field(default="", repr=False)
    rerank_timeout_s: float = 2.5
    rerank_max_tokens: int = 1024

    def __post_init__(self) -> None:
        if self.merge not in MERGE_VARIANTS:
            raise ValueError(f"unknown merge variant {self.merge!r}; want one of {MERGE_VARIANTS}")
        if self.rerank_mode not in RERANK_MODES:
            raise ValueError(f"unknown rerank mode {self.rerank_mode!r}; want one of {RERANK_MODES}")
        object.__setattr__(self, "rerank_max_tokens", max(32, min(4096, int(self.rerank_max_tokens))))

    def replace(self, **changes) -> "RetrievalSettings":
        return dataclasses.replace(self, **changes)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "RetrievalSettings":
        """``AGENTLOOM_RETRIEVAL_*`` and ``AGENTLOOM_RERANK_*``; unset or unparsable values keep the default."""
        env = os.environ if env is None else env
        base = cls()

        def pick(name: str, cast, default):
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            try:
                return cast(raw)
            except ValueError:
                return default

        floor = (env.get("AGENTLOOM_RETRIEVAL_RELEVANCE_FLOOR") or "").strip()
        return cls(
            deadline_s=pick("AGENTLOOM_RETRIEVAL_DEADLINE_S", float, base.deadline_s),
            pool_depth=pick("AGENTLOOM_RETRIEVAL_POOL_DEPTH", int, base.pool_depth),
            top_k=pick("AGENTLOOM_RETRIEVAL_TOP_K", int, base.top_k),
            merge=pick("AGENTLOOM_RETRIEVAL_MERGE", str, base.merge).lower(),
            rrf_k=pick("AGENTLOOM_RETRIEVAL_RRF_K", int, base.rrf_k),
            relevance_floor=float(floor) if floor else None,
            rerank_model=(env.get("AGENTLOOM_RERANK_MODEL") or "").strip().lower() or None,
            rerank_mode=pick("AGENTLOOM_RERANK_MODE", str, base.rerank_mode).lower(),
            rerank_url=(env.get("AGENTLOOM_RERANK_URL") or "").strip().rstrip("/"),
            rerank_api_key=(env.get("AGENTLOOM_RERANK_API_KEY") or "").strip(),
            rerank_timeout_s=pick("AGENTLOOM_RERANK_TIMEOUT_S", float, base.rerank_timeout_s),
            rerank_max_tokens=pick("AGENTLOOM_RERANK_MAX_TOKENS", int, base.rerank_max_tokens),
        )

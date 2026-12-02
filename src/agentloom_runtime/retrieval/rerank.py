"""Cross-encoder reranking, with fallbacks reported instead of hidden.

Ported from the reference deployment's reranker: the same
request shape (``POST {url}/rerank`` with ``model``, ``query``, ``documents``,
``max_tokens``), the same ordering, and the same two-stage cascade.

One change: when the service fails or times out, the reference silently kept the
fused order. Here every call is counted in a ``RerankReport`` and a fallback is
recorded with its reason, so a caller (and an evaluation) can see that the
reranker did not run. During the G3 baseline the 2.5 s default timeout made
long-passage reranks fall back without anyone noticing.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Sequence

logger = logging.getLogger("agentloom.retrieval.rerank")

RERANK_DEPTH = 100
Item = dict[str, Any]


class Reranker(Protocol):
    def score(self, query: str, documents: Sequence[str], model: str) -> Optional[list[float]]:
        """One score per document, or ``None`` when the service is unavailable."""


@dataclass
class RerankReport:
    calls: int = 0
    fallbacks: int = 0
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"calls": self.calls, "fallbacks": self.fallbacks, "reasons": list(self.reasons)}


@dataclass
class HttpCrossEncoder:
    """A cross-encoder service: ``POST {url}/rerank`` -> ``{"scores": [...]}``."""

    url: str
    api_key: str = field(default="", repr=False)
    timeout_s: float = 2.5
    max_tokens: int = 1024
    last_error: str = ""

    def score(self, query: str, documents: Sequence[str], model: str) -> Optional[list[float]]:
        self.last_error = ""
        if not self.url or not documents:
            self.last_error = "no url" if not self.url else ""
            return None
        body = json.dumps({"model": model, "query": query, "documents": list(documents),
                           "max_tokens": self.max_tokens}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(self.url.rstrip("/") + "/rerank", data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                scores = json.loads(response.read().decode("utf-8")).get("scores")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.info("[RERANK] %s unavailable, keeping fused order: %s", model, exc)
            return None
        if not isinstance(scores, list) or len(scores) != len(documents):
            self.last_error = "malformed response"
            return None
        return [float(s) for s in scores]


def rerank_rows(
    query: str,
    rows: list[Item],
    text_of: Callable[[Item], str],
    *,
    limit: int,
    model: Optional[str],
    reranker: Optional[Reranker],
    depth: int = RERANK_DEPTH,
    report: Optional[RerankReport] = None,
) -> list[Item]:
    """Reorder the first ``depth`` rows by cross-encoder score; on failure keep the given order."""
    if not model or not rows or reranker is None:
        return rows[:limit]
    head = rows[:depth]
    if report is not None:
        report.calls += 1
    scores = reranker.score(query, [text_of(row) or "" for row in head], model)
    if scores is None:
        if report is not None:
            report.fallbacks += 1
            report.reasons.append(f"{model}: {getattr(reranker, 'last_error', '') or 'unavailable'}")
        return rows[:limit]
    ranked = sorted(zip(head, scores), key=lambda pair: pair[1], reverse=True)
    out = []
    for row, value in ranked[:limit]:
        row = dict(row)
        row["rerank_score"] = value
        row["search_mode"] = f"hybrid+{model}"
        out.append(row)
    return out


def cascade_rerank_rows(
    query: str,
    rows: list[Item],
    text_of: Callable[[Item], str],
    *,
    limit: int,
    reranker: Optional[Reranker],
    stage2_reranker: Optional[Reranker] = None,
    stage1_depth: int = RERANK_DEPTH,
    stage2_depth: int = 15,
    report: Optional[RerankReport] = None,
) -> list[Item]:
    """Two stages: ``bge`` (``stage1_depth`` -> ``stage2_depth``), then ``qwen3`` (-> ``limit``).

    Falls back to the stage-1 order when stage 2 is unavailable. ``stage2_reranker``
    lets stage 2 use a longer timeout, as the reference did (at least 4.5 s).
    """
    if not rows:
        return []
    stage1 = rerank_rows(query, rows, text_of, limit=min(stage2_depth, len(rows)), model="bge",
                         reranker=reranker, depth=min(stage1_depth, len(rows)), report=report)
    if not stage1:
        return rows[:limit]
    stage2 = rerank_rows(query, stage1, text_of, limit=limit, model="qwen3",
                         reranker=stage2_reranker or reranker, depth=len(stage1), report=report)
    return stage2 or stage1[:limit]

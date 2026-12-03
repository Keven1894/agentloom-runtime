"""Deep retrieval: a lossless multi-stage cascade on the federated core (G3 R5).

  1 recall   - the instance's retrieval for the question, and (when it is not in
               English) for its English translation;
  2 rerank   - inside that retrieval (the federated merge's cross-encoder);
  3 expand   - group hits by source and load each source's FULL text through the
               store's ``Expander``, within budgets;
  4 read     - one long-context ``Reader`` call answers with citations or abstains;
               every cited quote is verified as a substring of its source;
  5 round 2  - if the reader names something missing, one reformulated English
               query, then stages 1-4 again over the merged sources.

Ported from the reference deployment's ``deep_retrieve`` (where the ACG quiz
scored legacy retrieval 3/18 and this cascade 15/18 with ``gpt-5.5``, 17/18 with
Claude Opus), with everything instance-specific passed in:

- ``retrieve(query) -> items``: the instance's federated search for one query;
- ``expanders``: per store, how to load one source's full text;
- ``reader`` and ``helper``: the long-context model, and a cheap model for
  translation and reformulation (``agentloom_runtime.retrieval.readers``).

Safety: only sources that were retrieval hits *for this caller* are expanded, and
expansion obeys the catalog like search does. A store whose ``allowed_callers``
exclude the caller's class is never expanded, and a ``scoped`` store (per-person
data) is expanded only when the caller has a viewer. Expanders of a
``partitioned`` store receive the partition.

Settings are explicit (``DeepSettings``). Nothing here reads or changes the
process environment, so concurrent calls in one server do not interfere. (The
reference changed ``os.environ`` for the duration of a call.)
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from agentloom_runtime.retrieval.catalog import StoreCatalog
from agentloom_runtime.retrieval.policy import Caller, Partition

Item = dict[str, Any]

SYSTEM_PROMPT = """You answer questions about an organisation's software systems and projects using ONLY the SOURCES provided. Each source is a complete document or record.
Rules:
- Use only what the sources state. No outside knowledge.
- Cite every claim: give the source_id and a short VERBATIM quote (copied exactly, 5-40 words) from that source.
- If the sources contain NONE of the answer, set "abstained": true and say what is missing.
- If they contain PART of it, answer that part, set "abstained": false, and name what is missing in "missing".
- The question may be in Chinese or English. Answer in the question's language.
Reply with only a JSON object:
{"answer": str, "abstained": bool, "citations": [{"source_id": str, "quote": str}], "missing": str}"""

#: CJK Unified Ideographs (with extension A): a question with these is also searched in English.
CJK = re.compile("[㐀-鿿]")


@dataclass(frozen=True)
class DeepSettings:
    #: Hits kept per query after the federated merge.
    top_chunks: int = 20
    #: Sources expanded in round 1; round 2 may add ``round2_extra_sources`` more.
    max_sources: int = 8
    round2_extra_sources: int = 4
    #: Budget of all expanded text, and of one source, in tokens (``chars_per_token`` chars each).
    read_budget_tokens: int = 120_000
    per_source_tokens: int = 30_000
    chars_per_token: int = 4
    second_round: bool = True

    @property
    def total_chars(self) -> int:
        return self.read_budget_tokens * self.chars_per_token

    @property
    def per_source_chars(self) -> int:
        return self.per_source_tokens * self.chars_per_token


class Reader(Protocol):
    """A long-context model. ``read`` returns ``{"text", "model", "usage": {"input_tokens",
    "output_tokens"}, "cost_usd" (or None), "refused" (bool)}``."""

    name: str

    def read(self, system: str, user: str) -> dict[str, Any]: ...


class QueryHelper(Protocol):
    """A cheap model for translation and reformulation; returns parsed JSON, ``{}`` on failure."""

    def json(self, prompt: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Expansion:
    """One source's full text. ``title`` (optional) replaces the hit's title."""

    text: str
    origin: str = ""
    title: Optional[str] = None


#: (store_id, source id, the hits of that source, caller, partition) -> Expansion or None.
Expander = Callable[[str, str, list[Item], Caller, Optional[Partition]], Optional[Expansion]]


# --- helpers (exact ports) -------------------------------------------------------------


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def source_key(item: Item) -> tuple[str, str]:
    """(store, source id): the unit of expansion. Several chunks of one document are one source."""
    layer = str(item.get("layer") or "")
    ident = (item.get("node_id") or item.get("doc_id") or item.get("message_id")
             or item.get("path") or item.get("id") or "")
    return layer, str(ident)


def fit_sections(full: str, hit_texts: Sequence[str], budget_chars: int) -> tuple[str, bool]:
    """The whole document when it fits; otherwise the head, then the ``## `` sections that
    contain retrieved chunks, then further sections in order. Returns (text, cut)."""
    if len(full) <= budget_chars:
        return full, False
    sections = re.split(r"(?m)^(?=## )", full)
    probes = [norm(t)[60:260] for t in hit_texts if t]

    def has_hit(section: str) -> bool:
        ns = norm(section)
        return any(p and p[:120] in ns for p in probes)

    chosen = [0] + [i for i, s in enumerate(sections) if i and has_hit(s)]
    used = sum(len(sections[i]) for i in chosen)
    for i in range(1, len(sections)):
        if i not in chosen and used + len(sections[i]) <= budget_chars:
            chosen.append(i)
            used += len(sections[i])
    text = "\n".join(sections[i] for i in sorted(set(chosen)))
    return text[:budget_chars], True


def interleave(*lists: Sequence[Item]) -> list[Item]:
    """Rank 1 of every list, then rank 2, ...; an item (store, id) is kept once."""
    out, seen = [], set()
    for rank in range(max((len(lst) for lst in lists), default=0)):
        for lst in lists:
            if rank < len(lst):
                key = (lst[rank].get("layer"), lst[rank].get("id"))
                if key not in seen:
                    seen.add(key)
                    out.append(lst[rank])
    return out


def build_user(question: str, sources: Sequence[Item]) -> str:
    blocks = [f'<source id="{s["source_id"]}" layer="{s["layer"]}" title="{s["title"]}" origin="{s["origin"]}">\n'
              f'{s["text"]}\n</source>' for s in sources]
    return f"Question: {question}\n\nSOURCES:\n\n" + "\n\n".join(blocks) + f"\n\nQuestion (repeated): {question}"


def parse_reply(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text or "", re.S)
    try:
        return json.loads(match.group(0)) if match else {}
    except ValueError:
        return {}


def verify_citations(citations: Sequence[Mapping[str, Any]], sources: Sequence[Item]) -> list[dict[str, Any]]:
    """Mark each citation ``verified`` when its quote occurs in its source (whitespace and case folded)."""
    by_id = {s["source_id"]: norm(s["text"]) for s in sources}
    out = []
    for c in citations or []:
        quote = norm(str(c.get("quote") or "").strip(" .\"'…"))
        src = by_id.get(str(c.get("source_id")))
        out.append({**c, "verified": bool(quote and src and quote in src)})
    return out


# --- stage 3: expansion ---------------------------------------------------------------


def may_expand(catalog: StoreCatalog, store_id: str, caller: Caller) -> bool:
    """Expansion follows the catalog: the caller's class must be allowed, and a scoped store needs a viewer."""
    store = catalog.stores.get(store_id)
    if store is None or caller.caller_class not in store.allowed_callers:
        return False
    return not (store.scoped and not caller.viewer)


def expand_sources(
    items: Sequence[Item],
    *,
    catalog: StoreCatalog,
    caller: Caller,
    expanders: Mapping[str, Expander],
    max_sources: int,
    per_source_chars: int,
    total_chars: int,
    hit_text: Callable[[Item], str] = lambda hit: str(hit.get("content") or ""),
) -> list[dict[str, Any]]:
    """One entry per source, full text within budgets, in hit order."""
    grouped: dict[tuple[str, str], list[Item]] = {}
    for item in items:
        key = source_key(item)
        if key[1]:
            grouped.setdefault(key, []).append(item)

    sources: list[dict[str, Any]] = []
    used = 0
    for (layer, ident), hits in grouped.items():
        if len(sources) >= max_sources or used >= total_chars:
            break
        expander = expanders.get(layer)
        if expander is None or not may_expand(catalog, layer, caller):
            continue
        store = catalog.stores[layer]
        partition = (caller.partition or catalog.default_partition(caller.caller_class)) if store.partitioned else None
        expansion = expander(layer, ident, list(hits), caller, partition)
        if expansion is None or not expansion.text:
            continue
        title = expansion.title or hits[0].get("topic") or hits[0].get("title") or ident
        budget = min(per_source_chars, total_chars - used)
        fitted, cut = fit_sections(expansion.text, [hit_text(h) for h in hits], budget)
        used += len(fitted)
        sources.append({
            "source_id": f"S{len(sources) + 1}", "layer": layer, "id": ident, "title": title,
            "origin": expansion.origin, "text": fitted, "chars": len(fitted), "full_chars": len(expansion.text),
            "sectioned": cut, "hit_chunks": [h.get("id") for h in hits],
        })
    return sources


# --- the cascade ------------------------------------------------------------------------


def _read(reader: Reader, question: str, sources: Sequence[Item]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = reader.read(SYSTEM_PROMPT, build_user(question, sources))
    parsed = parse_reply(raw.get("text", ""))
    parsed["citations"] = verify_citations(parsed.get("citations") or [], sources)
    return parsed, raw


def deep_retrieve(
    question: str,
    *,
    retrieve: Callable[[str], list[Item]],
    catalog: StoreCatalog,
    caller: Caller,
    expanders: Mapping[str, Expander],
    reader: Reader,
    helper: Optional[QueryHelper] = None,
    settings: Optional[DeepSettings] = None,
    needs_english: Callable[[str], bool] = lambda q: bool(CJK.search(q)),
) -> dict[str, Any]:
    """Answer ``question`` from fully expanded sources, with verified citations, or abstain.

    Returns ``{"answer", "abstained", "missing", "citations", "sources", "trace"}``; sources
    are listed without their text. Without a ``helper`` there is no translation and no
    round 2.
    """
    settings = settings or DeepSettings()
    trace: dict[str, Any] = {"reader": reader.name, "stages": {}}
    t0 = time.perf_counter()
    total_chars, per_source_chars = settings.total_chars, settings.per_source_chars

    queries = [question]
    if helper is not None and needs_english(question):
        english = str(helper.json(
            f'Translate this question into English for a search engine. Keep names and identifiers. '
            f'Reply as JSON {{"query": str}}.\n\n{question}').get("query") or "")
        if english:
            queries.append(english)
    lists = [retrieve(q) for q in queries]
    items = interleave(*lists)[: settings.top_chunks * len(queries)]
    trace["stages"]["recall_rerank"] = {"queries": queries, "hits": len(items),
                                        "ms": round((time.perf_counter() - t0) * 1000)}

    def expand(hits: Sequence[Item], max_sources: int, budget: int) -> list[dict[str, Any]]:
        return expand_sources(hits, catalog=catalog, caller=caller, expanders=expanders, max_sources=max_sources,
                              per_source_chars=per_source_chars, total_chars=budget)

    t1 = time.perf_counter()
    sources = expand(items, settings.max_sources, total_chars)
    trace["stages"]["expand"] = {"sources": len(sources), "chars": sum(s["chars"] for s in sources),
                                 "ms": round((time.perf_counter() - t1) * 1000)}

    t2 = time.perf_counter()
    result, raw = _read(reader, question, sources)
    usage = [raw.get("usage")]
    cost = [raw.get("cost_usd")]
    trace["stages"]["read"] = {"ms": round((time.perf_counter() - t2) * 1000), "usage": raw.get("usage"),
                               "refused": raw.get("refused", False)}

    missing = str(result.get("missing") or "").strip()
    if settings.second_round and helper is not None and missing and not raw.get("refused"):
        t3 = time.perf_counter()
        reform = str(helper.json(
            f"A search over an internal knowledge base answered part of a question. Write ONE English search query "
            f"for the missing part. Reply as JSON {{\"query\": str}}.\n\nQuestion: {question}\nMissing: {missing}"
        ).get("query") or "")
        if reform:
            more = retrieve(reform)
            known = {(s["layer"], s["id"]) for s in sources}
            extra = [it for it in more if source_key(it) not in known]
            remaining = total_chars - sum(s["chars"] for s in sources)
            added = expand(extra, max(0, settings.max_sources + settings.round2_extra_sources - len(sources)),
                           max(0, remaining))
            for offset, src in enumerate(added, start=len(sources) + 1):
                src["source_id"] = f"S{offset}"
            if added:
                sources = sources + added
                result, raw = _read(reader, question, sources)
                usage.append(raw.get("usage"))
                cost.append(raw.get("cost_usd"))
            trace["stages"]["round2"] = {"query": reform, "added_sources": len(added),
                                         "ms": round((time.perf_counter() - t3) * 1000)}

    trace["total_ms"] = round((time.perf_counter() - t0) * 1000)
    trace["usage"] = {
        "input_tokens": sum((u or {}).get("input_tokens", 0) for u in usage),
        "output_tokens": sum((u or {}).get("output_tokens", 0) for u in usage),
    }
    known_costs = [c for c in cost if c is not None]
    trace["cost_usd"] = round(sum(known_costs), 4) if known_costs else None
    return {
        "answer": str(result.get("answer") or ""),
        "abstained": bool(result.get("abstained")),
        "missing": str(result.get("missing") or ""),
        "citations": result.get("citations") or [],
        "sources": [{k: v for k, v in s.items() if k != "text"} for s in sources],
        "trace": trace,
    }

"""Federated retrieval: legal set -> map (with deadline) -> merge -> rerank -> current first.

The skeleton of the reference deployment's ``memory/retrieve``, with
everything instance-specific passed in:

- ``StoreAdapter`` per store: how to search it, and how to key and read its items;
- ``FederationHooks``: the builder-only guard, entity resolution (lexical terms,
  temporal hints, ask-backs), scope selection, the pinned state block, authority
  annotation, link boosts for CombMNZ, and which stores the temporal tie-break uses.

Safety (G3 design note §3.4): a ``scoped`` store runs only when the caller has a
viewer, otherwise it is reported in ``missing_layers`` as ``unscoped``; a
``partitioned`` store's searcher always receives a partition. A searcher that finds
its backing tables or index absent raises ``StoreUnavailable`` and the store is
reported as ``unavailable`` instead of failing the call.

The map deadline bounds the whole map call: late searchers finish in the
background and their results are discarded. Searchers run in a copy of the
caller's ``contextvars`` context. (The reference waited for them; see
the G3 note, "the map deadline did not bound the call".)
"""

from __future__ import annotations

import contextvars
import logging
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union

from agentloom_runtime.retrieval.catalog import StoreCatalog
from agentloom_runtime.retrieval.fuse import (
    apply_boosts,
    current_first,
    fuse,
    round_robin,
    temporal_tiebreak,
)
from agentloom_runtime.retrieval.policy import Caller, Partition
from agentloom_runtime.retrieval.rerank import (
    HttpCrossEncoder,
    RerankReport,
    Reranker,
    cascade_rerank_rows,
    rerank_rows,
)
from agentloom_runtime.retrieval.settings import RetrievalSettings

logger = logging.getLogger("agentloom.retrieval.federate")

Item = dict[str, Any]
UNSCOPED = "unscoped: no viewer"


class StoreUnavailable(RuntimeError):
    """The store's tables or index are absent here (e.g. a store a local SQLite instance lacks)."""


@dataclass(frozen=True)
class SearchContext:
    """What a searcher receives. ``query`` is the expanded query (question + lexical terms)."""

    query: str
    caller: Caller
    partition: Optional[Partition]
    settings: RetrievalSettings
    message: Mapping[str, Any] = field(default_factory=dict)
    extracted: Mapping[str, Any] = field(default_factory=dict)


def _default_key(item: Item) -> str:
    return str(item.get("id") or "")


def _default_text(item: Item) -> str:
    return str(item.get("content") or item.get("title") or "")


@dataclass(frozen=True)
class StoreAdapter:
    """How to search one store, and how to identify and read its items.

    ``search=None`` marks a store this process does not search itself: the caller
    searches it locally (a session archive on the operator's machine, for example)
    and passes its items in ``federated_search(extra_store_items=...)``. It is listed
    in ``local_layers`` and never mapped, but its ``key`` and ``text`` still apply when
    its items are merged.
    """

    search: Optional[Callable[[SearchContext], Any]] = None
    key: Callable[[Item], str] = _default_key
    text: Callable[[Item], str] = _default_text

    @property
    def local(self) -> bool:
        return self.search is None


Searchers = Mapping[str, Union[StoreAdapter, Callable[[SearchContext], Any]]]


def _adapter(value: Union[StoreAdapter, Callable[[SearchContext], Any]]) -> StoreAdapter:
    return value if isinstance(value, StoreAdapter) else StoreAdapter(search=value)


# --- map ------------------------------------------------------------------------------


def _timed(search: Callable[[SearchContext], Any], ctx: SearchContext) -> tuple[Any, float, Optional[str]]:
    started = time.perf_counter()
    try:
        return search(ctx), (time.perf_counter() - started) * 1000, None
    except StoreUnavailable as exc:
        return None, (time.perf_counter() - started) * 1000, f"unavailable: {exc}"
    except Exception as exc:  # noqa: BLE001 - one failing store must not fail the call
        return None, (time.perf_counter() - started) * 1000, f"error: {exc}"


def map_stores(
    store_ids: Sequence[str],
    query: str,
    *,
    catalog: StoreCatalog,
    caller: Caller,
    searchers: Searchers,
    settings: RetrievalSettings,
    message: Optional[Mapping[str, Any]] = None,
    extracted: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Search each store concurrently within ``settings.deadline_s``.

    Returns ``{"results": {store: {"items": [...]} | {"state": ...}}, "missing_layers": [...],
    "timing_ms": {...}}``. ``missing_layers`` reasons: ``no searcher``, ``unscoped: ...``,
    ``deadline``, ``unavailable: ...``, ``error: ...``. Unknown store ids raise ``ValueError``.
    """
    unknown = [s for s in store_ids if s not in catalog.stores]
    if unknown:
        raise ValueError(f"unknown stores {unknown}; the catalog lists {sorted(catalog.stores)}")
    default_partition = catalog.default_partition(caller.caller_class)
    results: dict[str, Any] = {}
    timing_ms: dict[str, float] = {}
    missing: list[dict[str, str]] = []
    runnable: list[tuple[str, StoreAdapter, SearchContext]] = []
    for sid in store_ids:
        store = catalog.stores[sid]
        if sid not in searchers or _adapter(searchers[sid]).local:
            missing.append({"layer": sid, "reason": "no searcher"})
            continue
        if store.scoped and not caller.viewer:
            missing.append({"layer": sid, "reason": UNSCOPED})
            continue
        partition = (caller.partition or default_partition) if store.partitioned else None
        ctx = SearchContext(query=query, caller=caller, partition=partition, settings=settings,
                            message=dict(message or {}), extracted=dict(extracted or {}))
        runnable.append((sid, _adapter(searchers[sid]), ctx))
    if not runnable:
        return {"results": results, "missing_layers": missing, "timing_ms": timing_ms}

    pool = ThreadPoolExecutor(max_workers=len(runnable))
    try:
        # Each searcher runs in a copy of the caller's context, so context variables (per-request
        # settings, tracing) reach it; a plain pool thread starts with an empty context.
        futures = {pool.submit(contextvars.copy_context().run, _timed, adapter.search, ctx): sid
                   for sid, adapter, ctx in runnable}
        done, _ = wait(futures, timeout=settings.deadline_s)
        late = []
        for future, sid in futures.items():  # store order, so the report is deterministic
            if future not in done:
                late.append(sid)
                timing_ms[sid] = round(settings.deadline_s * 1000, 1)
                missing.append({"layer": sid, "reason": "deadline"})
                continue
            result, elapsed_ms, reason = future.result()
            timing_ms[sid] = round(elapsed_ms, 1)
            if reason is not None:
                missing.append({"layer": sid, "reason": reason})
                logger.warning("[FEDERATED] %s failed: %s", sid, reason)
            elif catalog.stores[sid].kind == "state":
                results[sid] = {"state": result}
            else:
                results[sid] = {"items": result if isinstance(result, list) else []}
        if late:
            logger.warning("[FEDERATED] %s missed the %.1fs deadline", late, settings.deadline_s)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return {"results": results, "missing_layers": missing, "timing_ms": timing_ms}


# --- merge ------------------------------------------------------------------------------


def merge_items(
    query: str,
    store_items: Mapping[str, Sequence[Item]],
    *,
    catalog: StoreCatalog,
    searchers: Searchers,
    settings: RetrievalSettings,
    reranker: Optional[Reranker] = None,
    annotate: Optional[Callable[[dict[str, list[Item]]], None]] = None,
    link_boosts: Optional[Callable[[list[Item]], dict[int, int]]] = None,
    temporal: Optional[dict[str, Any]] = None,
    temporal_stores: Iterable[str] = (),
    reference_now: Any = None,
    rerank: bool = True,
) -> dict[str, Any]:
    """Reduce per-store lists to one ranked list.

    Order of steps (as in the reference): annotate -> per-store rank -> fuse
    (``round_robin`` | ``rrf`` | ``rrf_mnz``) -> pool of ``pool_depth`` -> rerank ->
    relevance floor -> temporal tie-break -> current first -> ``top_k``.
    """
    timing_ms: dict[str, float] = {}
    order = catalog.merge_order
    adapters = {sid: _adapter(v) for sid, v in searchers.items()}

    def key_of(item: Item) -> str:
        sid = str(item.get("layer"))
        adapter = adapters.get(sid)
        return f"{sid}:{(adapter.key if adapter else _default_key)(item)}"

    def text_of(item: Item) -> str:
        adapter = adapters.get(str(item.get("layer")))
        return (adapter.text if adapter else _default_text)(item)

    started = time.perf_counter()
    tagged = {sid: [dict(item) for item in store_items.get(sid, [])] for sid in order}
    if annotate is not None:
        annotate(tagged)
    for sid, items in tagged.items():
        for rank, item in enumerate(items, start=1):
            item.setdefault("layer", sid)
            item["layer_rank"] = rank
    timing_ms["annotate"] = round((time.perf_counter() - started) * 1000, 1)

    started = time.perf_counter()
    if settings.merge == "round_robin":
        ordered = round_robin(tagged, order)
    else:
        lists = [tagged.get(sid) or [] for sid in order]
        ordered = fuse(lists, key_of, limit=sum(len(rows) for rows in lists), rrf_k=settings.rrf_k)
        if settings.merge == "rrf_mnz" and link_boosts is not None and ordered:
            try:
                boosts = link_boosts(ordered)
            except Exception as exc:  # noqa: BLE001 - the reference fell back to plain RRF
                logger.warning("[FEDERATED] link lookup failed, skipping CombMNZ: %s", exc)
                boosts = {}
            ordered = apply_boosts(ordered, boosts)
    timing_ms["merge"] = round((time.perf_counter() - started) * 1000, 1)

    pool = ordered[: settings.pool_depth]
    started = time.perf_counter()
    report = RerankReport()
    active_model: Optional[str] = None
    if rerank and pool:
        if reranker is None and settings.rerank_url:
            reranker = HttpCrossEncoder(settings.rerank_url, settings.rerank_api_key,
                                        settings.rerank_timeout_s, settings.rerank_max_tokens)
        if settings.rerank_mode == "cascade":
            active_model = "cascade"
            stage2 = (HttpCrossEncoder(settings.rerank_url, settings.rerank_api_key,
                                       max(settings.rerank_timeout_s, 4.5), settings.rerank_max_tokens)
                      if isinstance(reranker, HttpCrossEncoder) else None)
            pool = cascade_rerank_rows(query, pool, text_of, limit=min(15, len(pool)), reranker=reranker,
                                       stage2_reranker=stage2, stage1_depth=len(pool), report=report)
        elif settings.rerank_model:
            active_model = settings.rerank_model
            pool = rerank_rows(query, pool, text_of, limit=len(pool), model=active_model,
                               reranker=reranker, depth=len(pool), report=report)
    timing_ms["rerank"] = round((time.perf_counter() - started) * 1000, 1)

    below_floor = 0
    if settings.relevance_floor is not None:
        kept = []
        for item in pool:
            basis = item.get("rerank_score", item.get("score", 0.0)) or 0.0
            if float(basis) >= settings.relevance_floor:
                kept.append(item)
            else:
                below_floor += 1
        pool = kept

    pool = temporal_tiebreak(pool, temporal, stores=temporal_stores, reference_now=reference_now)
    items = current_first(pool)[: settings.top_k]
    for rank, item in enumerate(items, start=1):
        item["final_rank"] = rank
    return {
        "items": items,
        "below_floor": below_floor,
        "variant": settings.merge,
        "pool_depth": settings.pool_depth,
        "rerank_model": active_model,
        "rerank": report.as_dict(),
        "timing_ms": timing_ms,
    }


# --- the whole pipeline ------------------------------------------------------------------


@dataclass
class FederationHooks:
    """Instance-specific steps; every one is optional.

    - ``guard(question, caller, legal)`` -> a reason string when only stores this
      caller may not use can answer (ask back instead of searching), else ``""``.
    - ``resolve(question, message, caller)`` -> a dict. Recognized keys:
      ``ask_back`` ({"reason", "candidates", ...}: stop and ask), ``lexical_terms``
      (appended to the search query), ``temporal`` (for the tie-break),
      ``must_keep`` (stores the scope step may not drop), and anything the state
      hook or the summary needs.
    - ``scope(question, legal, caller, must_keep)`` -> {"search": [...], ...}; default:
      the whole legal set.
    - ``state_block(state, resolution)`` -> pinned rows from a ``state`` store's result.
    - ``annotate(tagged)``, ``link_boosts(ordered)``: see ``merge_items``.
    - ``temporal_stores``: stores the temporal tie-break may reorder.
    - ``summary_keys``: resolution keys copied into the result's ``resolution``.
    """

    guard: Optional[Callable[[str, Caller, list[str]], str]] = None
    resolve: Optional[Callable[[str, Mapping[str, Any], Caller], dict[str, Any]]] = None
    scope: Optional[Callable[[str, list[str], Caller, list[str]], dict[str, Any]]] = None
    state_block: Optional[Callable[[Any, dict[str, Any]], list[Item]]] = None
    annotate: Optional[Callable[[dict[str, list[Item]]], None]] = None
    link_boosts: Optional[Callable[[list[Item]], dict[int, int]]] = None
    temporal_stores: tuple[str, ...] = ()
    summary_keys: tuple[str, ...] = ()


def federated_search(
    question: str,
    *,
    caller: Caller,
    catalog: StoreCatalog,
    searchers: Searchers,
    settings: Optional[RetrievalSettings] = None,
    intent: str = "answer_question",
    budget: str = "standard",
    hooks: Optional[FederationHooks] = None,
    reranker: Optional[Reranker] = None,
    message: Optional[Mapping[str, Any]] = None,
    extracted: Optional[Mapping[str, Any]] = None,
    scope: Optional[dict[str, Any]] = None,
    extra_store_items: Optional[Mapping[str, Sequence[Item]]] = None,
    reference_now: Any = None,
) -> dict[str, Any]:
    """Resolve, scope, map, merge. Returns the reference's result shape.

    Stores in the scope without a searcher, or with ``StoreAdapter(search=None)``, are
    listed in ``local_layers``: the caller searches them itself and passes their items
    in ``extra_store_items`` (a session archive on the operator's machine, for
    example), so they join the same merge. Give such a store a ``StoreAdapter`` with
    ``search=None`` when its items need their own ``key`` or ``text``.
    """
    question = (question or "").strip()
    if not question:
        raise ValueError("question is empty")
    settings = settings or RetrievalSettings()
    hooks = hooks or FederationHooks()
    message = dict(message or {})
    timing_ms: dict[str, float] = {}
    legal = catalog.legal_set(intent, budget, caller.caller_class)

    def ask_back(reason: str, **extra: Any) -> dict[str, Any]:
        out = {"ask_back": True, "reason": reason, "candidates": [],
               "scope": {"search": [], "skipped": list(legal)}, "timing_ms": timing_ms}
        out.update(extra)
        return out

    if hooks.guard is not None:
        blocked = hooks.guard(question, caller, legal)
        if blocked:
            return ask_back(blocked)

    resolution: dict[str, Any] = {}
    if hooks.resolve is not None:
        started = time.perf_counter()
        resolution = dict(hooks.resolve(question, message, caller) or {})
        timing_ms["resolve"] = round((time.perf_counter() - started) * 1000, 1)
        if resolution.get("ask_back"):
            stop = dict(resolution["ask_back"])
            return ask_back(stop.pop("reason", "The question needs clarification."),
                            candidates=stop.pop("candidates", []), resolution=resolution, **stop)

    started = time.perf_counter()
    if scope is None:
        must_keep = list(resolution.get("must_keep") or [])
        scope = (hooks.scope(question, legal, caller, must_keep) if hooks.scope is not None
                 else {"search": list(legal), "skipped": [], "reason": "legal_set"})
    timing_ms["scope"] = round((time.perf_counter() - started) * 1000, 1)

    query_terms = (extracted or {}).get("query_terms") or question
    lexical = " ".join(dict.fromkeys(str(t) for t in resolution.get("lexical_terms", [])))
    down = {**(extracted or {}), "query_terms": f"{query_terms} {lexical}".strip(), "resolved_entities": resolution}
    remote = [s for s in scope["search"] if s in searchers and not _adapter(searchers[s]).local]
    local = [s for s in scope["search"] if s not in remote]
    mapped = map_stores(remote, down["query_terms"], catalog=catalog, caller=caller, searchers=searchers,
                        settings=settings, message=message, extracted=down)
    timing_ms.update({f"map.{k}": v for k, v in mapped["timing_ms"].items()})

    state_stores = {s for s in mapped["results"] if catalog.stores[s].kind == "state"}
    store_items = {s: r["items"] for s, r in mapped["results"].items() if s not in state_stores}
    for sid, items in (extra_store_items or {}).items():
        store_items.setdefault(sid, []).extend(items)
    merged = merge_items(question, store_items, catalog=catalog, searchers=searchers, settings=settings,
                         reranker=reranker, annotate=hooks.annotate, link_boosts=hooks.link_boosts,
                         temporal=resolution.get("temporal"), temporal_stores=hooks.temporal_stores,
                         reference_now=reference_now)
    timing_ms.update({f"merge.{k}": v for k, v in merged["timing_ms"].items()})

    state: list[Item] = []
    for sid in sorted(state_stores):
        raw = mapped["results"][sid].get("state") or {}
        state.extend(hooks.state_block(raw, resolution) if hooks.state_block is not None else [])
    hit_counts = {s: len(r.get("items", [])) for s, r in mapped["results"].items() if s not in state_stores}
    for sid in state_stores:
        hit_counts[sid] = len(state)
    summary = {k: resolution.get(k, []) for k in hooks.summary_keys}

    if not merged["items"] and not state:
        return {"ask_back": True, "reason": "No layer holds evidence for this question.", "candidates": [],
                "scope": scope, "resolution": summary, "missing_layers": mapped["missing_layers"],
                "hit_counts": hit_counts, "rerank": merged["rerank"], "timing_ms": timing_ms}
    return {
        "ask_back": False,
        "state": state,
        "items": merged["items"],
        "scope": scope,
        "local_layers": local,
        "resolution": summary,
        "missing_layers": mapped["missing_layers"],
        "hit_counts": hit_counts,
        "below_floor": merged["below_floor"],
        "merge": settings.merge,
        "rerank": merged["rerank"],
        "timing_ms": timing_ms,
    }

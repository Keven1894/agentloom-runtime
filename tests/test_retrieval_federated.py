"""agentloom_runtime.retrieval (G3 R1): catalog, policy, fusion, rerank, map, merge, pipeline.

The map, merge, catalog and reranker cases are ported from the reference deployment's
tests (federated map, merge and search, the catalog, the reranker) onto fake searchers, so none of them needs a database.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentloom_runtime.retrieval import (
    UNSCOPED,
    Caller,
    CatalogError,
    FederationHooks,
    HttpCrossEncoder,
    Partition,
    RerankReport,
    RetrievalSettings,
    StoreAdapter,
    StoreCatalog,
    StoreUnavailable,
    cascade_rerank_rows,
    current_first,
    federated_search,
    fuse,
    map_stores,
    merge_items,
    rerank_rows,
    round_robin,
    temporal_tiebreak,
)
from agentloom_runtime.retrieval.fuse import apply_boosts


def catalog_data(**overrides):
    data = {
        "version": 1,
        "scope_default": "legal_set",
        "merge_order": ["kg", "docs", "messages", "plans", "archive"],
        "callers": {"domain": {"default_partition": {"max_visibility": "internal_ops"}}},
        "entries": [
            {"id": "kg", "allowed_callers": ["builder", "domain"], "partitioned": True, "summary": "graph"},
            {"id": "docs", "allowed_callers": ["builder", "domain"]},
            {"id": "messages", "allowed_callers": ["builder", "domain"], "scoped": True},
            {"id": "plans", "allowed_callers": ["builder", "domain"]},
            {"id": "state", "allowed_callers": ["builder", "domain"], "kind": "state"},
            {"id": "archive", "allowed_callers": ["builder"]},
        ],
        "intent_routes": {
            "answer_question": {
                "standard": {"builder": ["kg", "docs", "messages", "plans", "state", "archive"],
                             "domain": ["kg", "docs", "messages", "plans", "state"]},
            },
        },
    }
    data.update(overrides)
    return data


@pytest.fixture
def catalog():
    return StoreCatalog.from_dict(catalog_data())


BUILDER = Caller("builder")
DOMAIN = Caller("domain")
FAST = RetrievalSettings(deadline_s=1.0)


# --- catalog ------------------------------------------------------------------------------

def test_catalog_loads_and_keeps_route_order(catalog):
    assert catalog.legal_set("answer_question", "standard", "domain") == ["kg", "docs", "messages", "plans", "state"]
    assert catalog.stores["messages"].scoped and catalog.stores["kg"].partitioned
    assert catalog.stores["state"].kind == "state"
    assert catalog.stores["kg"].raw["summary"] == "graph"
    assert catalog.default_partition("domain") == Partition(max_visibility="internal_ops")
    assert catalog.default_partition("builder") is None
    assert catalog.merge_order == ("kg", "docs", "messages", "plans", "archive")


def test_merge_order_defaults_to_item_stores_in_entry_order():
    data = catalog_data()
    del data["merge_order"]
    assert StoreCatalog.from_dict(data).merge_order == ("kg", "docs", "messages", "plans", "archive")


@pytest.mark.parametrize("change,message", [
    ({"scope_default": "everything"}, "scope_default"),
    ({"entries": []}, "non-empty"),
    ({"merge_order": ["kg", "nope"]}, "merge_order"),
    ({"callers": {"ghost": {}}}, "ghost"),
    ({"intent_routes": {}}, "intent_routes"),
])
def test_catalog_validation_fails_closed(change, message):
    with pytest.raises(CatalogError, match=message):
        StoreCatalog.from_dict(catalog_data(**change))


@pytest.mark.parametrize("mutate,message", [
    (lambda d: d["entries"][0].update(allowed_callers=[]), "allowed_callers"),
    (lambda d: d["entries"].append(dict(d["entries"][0])), "duplicate"),
    (lambda d: d["entries"][0].update(kind="vector"), "unknown kind"),
    (lambda d: d["entries"][0].update(scoped="yes"), "true or false"),
    (lambda d: d["intent_routes"]["answer_question"]["standard"]["domain"].append("archive"), "may not use"),
    (lambda d: d["intent_routes"]["answer_question"]["standard"]["domain"].append("missing"), "unknown ids"),
    (lambda d: d["intent_routes"]["answer_question"]["standard"].update(domain=[]), "empty route"),
])
def test_entry_and_route_errors(mutate, message):
    data = catalog_data()
    mutate(data)
    with pytest.raises(CatalogError, match=message):
        StoreCatalog.from_dict(data)


def test_unknown_route_raises(catalog):
    with pytest.raises(CatalogError, match="no route"):
        catalog.legal_set("summarize_work", "standard", "domain")


def test_load_from_instance(tmp_path):
    path = tmp_path / "agents" / "retrieval" / "retrieval-catalog.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(catalog_data()), encoding="utf-8")
    assert "kg" in StoreCatalog.for_instance(tmp_path).stores
    with pytest.raises(CatalogError, match="no retrieval catalog"):
        StoreCatalog.for_instance(tmp_path / "elsewhere")
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(CatalogError, match="not readable"):
        StoreCatalog.for_instance(tmp_path)


# --- settings ------------------------------------------------------------------------------

def test_settings_from_env_and_validation():
    s = RetrievalSettings.from_env({
        "AGENTLOOM_RETRIEVAL_DEADLINE_S": "2.5", "AGENTLOOM_RETRIEVAL_TOP_K": "7", "AGENTLOOM_RETRIEVAL_MERGE": "RRF_MNZ",
        "AGENTLOOM_RERANK_MODEL": "BGE", "AGENTLOOM_RERANK_URL": "http://h:1/", "AGENTLOOM_RERANK_API_KEY": "sekret",
        "AGENTLOOM_RERANK_MAX_TOKENS": "99999", "AGENTLOOM_RETRIEVAL_POOL_DEPTH": "not a number",
    })
    assert (s.deadline_s, s.top_k, s.merge, s.rerank_model, s.rerank_url) == (2.5, 7, "rrf_mnz", "bge", "http://h:1")
    assert s.rerank_max_tokens == 4096 and s.pool_depth == 100
    assert "sekret" not in repr(s)
    assert RetrievalSettings.from_env({}) == RetrievalSettings()
    with pytest.raises(ValueError, match="merge variant"):
        RetrievalSettings(merge="borda")
    assert FAST.replace(top_k=3).top_k == 3


# --- fusion ------------------------------------------------------------------------------------

def test_fuse_matches_reciprocal_rank_fusion():
    a = [{"id": "x"}, {"id": "y"}]
    b = [{"id": "y"}, {"id": "z"}]
    out = fuse([a, b], lambda r: r["id"], limit=10)
    assert [r["id"] for r in out] == ["y", "x", "z"]
    assert out[0]["score"] == pytest.approx(1 / 62 + 1 / 61)
    assert all(r["search_mode"] == "hybrid" for r in out)


def test_fuse_ties_keep_first_seen_order_and_count_once_per_list():
    a = [{"id": "p"}, {"id": "p", "dup": True}, {"id": "q"}]
    b = [{"id": "r"}]
    out = fuse([a, b], lambda r: r["id"], limit=10)
    assert [r["id"] for r in out] == ["p", "r", "q"]  # p and r tie at 1/61: list order decides
    assert "dup" not in out[0]


def test_round_robin_and_current_first_and_boosts():
    tagged = {"a": [{"id": "a1"}, {"id": "a2"}], "b": [{"id": "b1"}]}
    assert [r["id"] for r in round_robin(tagged, ["a", "b"])] == ["a1", "b1", "a2"]
    assert [r["id"] for r in current_first([{"id": "old", "superseded_by": "new"}, {"id": "new"}])] == ["new", "old"]
    boosted = apply_boosts([{"id": "1", "score": 0.5}, {"id": "2", "score": 0.4}], {1: 2})
    assert [r["id"] for r in boosted] == ["2", "1"] and boosted[0]["mnz_layers"] == 2


def test_temporal_tiebreak_breaks_near_ties_only():
    pool = [{"layer": "plans", "score": 0.50, "as_of": "2026-01-03"},
            {"layer": "plans", "score": 0.49, "as_of": "2026-11-20"},
            {"layer": "kg", "score": 0.30, "as_of": "2026-11-30"}]
    out = temporal_tiebreak(pool, {"target_ym": "2026-11"}, stores=["plans"], reference_now="2026-12-01")
    assert [r["as_of"] for r in out] == ["2026-11-20", "2026-01-03", "2026-11-30"]
    assert temporal_tiebreak(pool, None, stores=["plans"]) is pool
    # Recency is gentler than a month match: a 0.01 gap stands, a 0.003 gap is a near-tie.
    recent = temporal_tiebreak(pool, {"prefer_recent": True}, stores=["plans"], reference_now=datetime(2026, 12, 1))
    assert recent[0]["as_of"] == "2026-01-03"
    near = [dict(pool[0]), dict(pool[1], score=0.497)]
    recent = temporal_tiebreak(near, {"prefer_recent": True}, stores=["plans"], reference_now=datetime(2026, 12, 1))
    assert recent[0]["as_of"] == "2026-11-20"


# --- rerank ----------------------------------------------------------------------------------------

class FakeReranker:
    def __init__(self, scores=None, fail=False):
        self.scores, self.fail, self.calls = scores, fail, []
        self.last_error = ""

    def score(self, query, documents, model):
        self.calls.append(model)
        if self.fail:
            self.last_error = "TimeoutError: timed out"
            return None
        return self.scores[: len(documents)] if self.scores else [float(i) for i in range(len(documents))]


ROWS = [{"id": "a", "content": "A"}, {"id": "b", "content": "B"}, {"id": "c", "content": "C"}]


def test_rerank_off_keeps_order():
    assert rerank_rows("q", ROWS, lambda r: r["content"], limit=2, model=None, reranker=FakeReranker()) == ROWS[:2]


def test_rerank_scores_reorder_and_mark_mode():
    report = RerankReport()
    out = rerank_rows("q", ROWS, lambda r: r["content"], limit=3, model="bge",
                      reranker=FakeReranker([0.1, 0.9, 0.5]), report=report)
    assert [r["id"] for r in out] == ["b", "c", "a"] and out[0]["search_mode"] == "hybrid+bge"
    assert report.as_dict() == {"calls": 1, "fallbacks": 0, "reasons": []}


def test_rerank_failure_is_reported_not_hidden():
    report = RerankReport()
    out = rerank_rows("q", ROWS, lambda r: r["content"], limit=3, model="bge",
                      reranker=FakeReranker(fail=True), report=report)
    assert out == ROWS
    assert report.fallbacks == 1 and "timed out" in report.reasons[0]


def test_cascade_falls_back_to_stage_one():
    report = RerankReport()
    out = cascade_rerank_rows("q", ROWS, lambda r: r["content"], limit=2, reranker=FakeReranker([0.1, 0.9, 0.5]),
                              stage2_reranker=FakeReranker(fail=True), report=report)
    assert [r["id"] for r in out] == ["b", "c"]
    assert (report.calls, report.fallbacks) == (2, 1)


def _scoring_server(delay=0.0):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            time.sleep(delay)
            data = json.dumps({"scores": [float(len(d)) for d in body["documents"]],
                               "auth": self.headers.get("Authorization")}).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data)
            except OSError:  # the client already gave up (the timeout case)
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_http_cross_encoder_round_trip_and_timeout():
    server = _scoring_server()
    try:
        enc = HttpCrossEncoder(f"http://127.0.0.1:{server.server_address[1]}", api_key="k", timeout_s=5)
        assert enc.score("q", ["a", "bbb"], "bge") == [1.0, 3.0]
    finally:
        server.shutdown()
    slow = _scoring_server(delay=1.0)
    try:
        enc = HttpCrossEncoder(f"http://127.0.0.1:{slow.server_address[1]}", timeout_s=0.2)
        assert enc.score("q", ["a"], "bge") is None and enc.last_error
    finally:
        slow.shutdown()
    assert HttpCrossEncoder("").score("q", ["a"], "bge") is None


# --- map ------------------------------------------------------------------------------------------

def _run_map(catalog, stores, searchers, caller=BUILDER, settings=FAST, **kw):
    return map_stores(stores, "compound flooding", catalog=catalog, caller=caller, searchers=searchers,
                      settings=settings, **kw)


def test_slow_store_is_missing_and_the_deadline_bounds_the_call(catalog):
    def slow(ctx):
        time.sleep(2.0)
        return [{"id": "too-late"}]

    started = time.perf_counter()
    out = _run_map(catalog, ["kg", "plans"], {"kg": lambda ctx: [{"id": "kg-1"}], "plans": slow},
                   settings=RetrievalSettings(deadline_s=0.3))
    assert time.perf_counter() - started < 1.0
    assert out["results"]["kg"] == {"items": [{"id": "kg-1"}]}
    assert "plans" not in out["results"]
    assert out["missing_layers"] == [{"layer": "plans", "reason": "deadline"}]


def test_errors_unavailable_and_no_searcher_are_reported(catalog):
    def boom(ctx):
        raise RuntimeError("index offline")

    def absent(ctx):
        raise StoreUnavailable("plan_embeddings table not found")

    out = _run_map(catalog, ["kg", "docs", "plans", "archive"],
                   {"kg": lambda ctx: [], "docs": boom, "plans": absent})
    assert out["results"]["kg"] == {"items": []}
    assert out["missing_layers"] == [
        {"layer": "archive", "reason": "no searcher"},
        {"layer": "docs", "reason": "error: index offline"},
        {"layer": "plans", "reason": "unavailable: plan_embeddings table not found"},
    ]


def test_unknown_stores_are_rejected(catalog):
    with pytest.raises(ValueError, match="unknown stores"):
        _run_map(catalog, ["kg", "watermelon"], {})


def test_state_store_and_empty_scope(catalog):
    out = _run_map(catalog, ["state"], {"state": lambda ctx: {"project_candidates": []}})
    assert out == {"results": {"state": {"state": {"project_candidates": []}}}, "missing_layers": [],
                   "timing_ms": out["timing_ms"]}
    assert _run_map(catalog, [], {}) == {"results": {}, "missing_layers": [], "timing_ms": {}}


def test_scoped_store_needs_a_viewer(catalog):
    ran = []
    searchers = {"messages": lambda ctx: ran.append(ctx.caller.viewer) or [{"id": "m"}]}
    out = _run_map(catalog, ["messages"], searchers, caller=DOMAIN)
    assert ran == [] and out["missing_layers"] == [{"layer": "messages", "reason": UNSCOPED}]
    out = _run_map(catalog, ["messages"], searchers, caller=Caller("domain", viewer="alice"))
    assert ran == ["alice"] and out["results"]["messages"]["items"] == [{"id": "m"}]


def test_partitioned_store_always_gets_a_partition(catalog):
    seen = {}
    searchers = {"kg": lambda ctx: seen.setdefault("kg", []).append(ctx.partition) or [],
                 "docs": lambda ctx: seen.setdefault("docs", []).append(ctx.partition) or []}
    _run_map(catalog, ["kg", "docs"], searchers, caller=DOMAIN)
    own = Partition(max_visibility="public", allowed_categories=("cat-guides",))
    _run_map(catalog, ["kg"], searchers, caller=Caller("domain", partition=own))
    assert seen["kg"] == [Partition(max_visibility="internal_ops"), own]
    assert seen["docs"] == [None]  # not partitioned


# --- merge -------------------------------------------------------------------------------------------

def _items():
    return {
        "kg": [{"node_id": "n1", "content": "kg one", "score": 0.9}, {"node_id": "n2", "content": "kg two", "score": 0.8}],
        "docs": [{"doc_id": "d1", "title": "doc one", "content": "doc", "score": 0.85}],
        "messages": [{"message_id": "MSG-1", "title": "m one", "excerpt": "m", "score": 0.7}],
        "plans": [],
    }


ADAPTERS = {
    "kg": StoreAdapter(search=lambda ctx: [], key=lambda it: str(it.get("node_id") or it.get("id") or "")),
    "docs": StoreAdapter(search=lambda ctx: [], key=lambda it: str(it.get("doc_id") or "")),
    "messages": StoreAdapter(search=lambda ctx: [], key=lambda it: str(it.get("message_id") or "")),
    "plans": StoreAdapter(search=lambda ctx: [], key=lambda it: str(it.get("path") or "")),
}


def _merge(catalog, items=None, **settings):
    return merge_items("q", _items() if items is None else items, catalog=catalog, searchers=ADAPTERS,
                       settings=RetrievalSettings(**settings))


def test_round_robin_interleaves_by_rank(catalog):
    out = _merge(catalog, merge="round_robin")
    assert [(it["layer"], it["layer_rank"]) for it in out["items"]] == [("kg", 1), ("docs", 1), ("messages", 1), ("kg", 2)]
    assert [it["final_rank"] for it in out["items"]] == [1, 2, 3, 4]


def test_rrf_puts_first_ranks_first(catalog):
    out = _merge(catalog)
    assert [it["layer_rank"] for it in out["items"]] == [1, 1, 1, 2]
    assert out["items"][0]["layer"] == "kg"


def test_empty_input_and_floor(catalog):
    assert _merge(catalog, items={})["items"] == []
    out = _merge(catalog, relevance_floor=0.02)  # rank-1 RRF score is 1/61 ~ 0.0164
    assert out["items"] == [] and out["below_floor"] == 4
    assert len(_merge(catalog, relevance_floor=0.0)["items"]) == 4


def test_the_store_key_decides_what_collapses(catalog):
    items = {"kg": [{"node_id": "n1", "id": "c1"}, {"node_id": "n1", "id": "c2"}]}
    assert len(_merge(catalog, items=items)["items"]) == 1
    by_chunk = dict(ADAPTERS, kg=StoreAdapter(search=lambda ctx: [], key=lambda it: str(it["id"])))
    out = merge_items("q", items, catalog=catalog, searchers=by_chunk, settings=RetrievalSettings())
    assert len(out["items"]) == 2


def test_rerank_in_merge_reports_calls_and_fallbacks(catalog):
    out = merge_items("q", _items(), catalog=catalog, searchers=ADAPTERS,
                      settings=RetrievalSettings(rerank_model="bge"), reranker=FakeReranker(fail=True))
    assert len(out["items"]) == 4 and all("rerank_score" not in it for it in out["items"])
    assert out["rerank"]["fallbacks"] == 1 and out["rerank_model"] == "bge"
    out = merge_items("q", _items(), catalog=catalog, searchers=ADAPTERS,
                      settings=RetrievalSettings(rerank_model="bge"), reranker=FakeReranker([0.1, 0.2, 0.3, 0.9]))
    assert out["items"][0]["rerank_score"] == 0.9 and out["rerank"]["fallbacks"] == 0
    assert _merge(catalog)["rerank"] == {"calls": 0, "fallbacks": 0, "reasons": []}  # no model: no call


def test_annotate_and_link_boost_hooks(catalog):
    def annotate(tagged):
        for item in tagged["docs"]:
            item["superseded_by"] = "d2"

    out = merge_items("q", _items(), catalog=catalog, searchers=ADAPTERS, settings=RetrievalSettings(merge="rrf_mnz"),
                      annotate=annotate, link_boosts=lambda ordered: {len(ordered) - 1: 3})
    assert out["items"][-1]["layer"] == "docs"  # superseded goes last
    assert any(it.get("mnz_layers") == 3 for it in out["items"])
    failing = merge_items("q", _items(), catalog=catalog, searchers=ADAPTERS, settings=RetrievalSettings(merge="rrf_mnz"),
                          link_boosts=lambda ordered: 1 / 0)
    assert len(failing["items"]) == 4  # a failing boost lookup falls back to plain RRF


# --- the pipeline --------------------------------------------------------------------------------------

def _searchers(seen=None):
    def record(name, items):
        def search(ctx):
            if seen is not None:
                seen[name] = ctx
            return items
        return search

    return {
        "kg": StoreAdapter(record("kg", [{"node_id": "n1", "content": "flood design"}]),
                           key=lambda it: str(it.get("node_id") or "")),
        "docs": StoreAdapter(record("docs", [{"doc_id": "d1", "content": "doc"}]), key=lambda it: str(it.get("doc_id") or "")),
        "messages": StoreAdapter(record("messages", [{"message_id": "M1", "excerpt": "hi"}]),
                                 key=lambda it: str(it.get("message_id") or "")),
        "plans": StoreAdapter(record("plans", []), key=lambda it: str(it.get("path") or "")),
        "state": record("state", {"project_candidates": [{"id": "p1"}]}),
    }


def test_pipeline_for_a_domain_caller_without_a_viewer(catalog):
    seen = {}
    out = federated_search("compound flooding?", caller=DOMAIN, catalog=catalog, searchers=_searchers(seen), settings=FAST)
    assert out["ask_back"] is False
    assert {it["layer"] for it in out["items"]} == {"kg", "docs"}
    assert {"layer": "messages", "reason": UNSCOPED} in out["missing_layers"]
    assert seen["kg"].partition == Partition(max_visibility="internal_ops")
    assert out["local_layers"] == [] and out["merge"] == "rrf"


def test_pipeline_hooks(catalog):
    seen = {}
    hooks = FederationHooks(
        resolve=lambda q, message, caller: {"lexical_terms": ["proj-7", "proj-7"], "projects": [{"id": "p1"}],
                                            "must_keep": ["state"]},
        scope=lambda q, legal, caller, must_keep: {"search": ["kg", *must_keep], "skipped": [], "kept": must_keep},
        state_block=lambda state, resolution: [{"layer": "state", "id": r["id"]} for r in state["project_candidates"]],
        summary_keys=("projects",),
    )
    out = federated_search("status of the flood project", caller=BUILDER, catalog=catalog, searchers=_searchers(seen),
                           settings=FAST, hooks=hooks)
    assert seen["kg"].query == "status of the flood project proj-7"
    assert out["scope"]["kept"] == ["state"]
    assert out["state"] == [{"layer": "state", "id": "p1"}] and out["hit_counts"]["state"] == 1
    assert out["resolution"] == {"projects": [{"id": "p1"}]}


def test_pipeline_ask_backs(catalog):
    guard = FederationHooks(guard=lambda q, caller, legal: "Only Builder memory can answer this." if "left off" in q else "")
    out = federated_search("where did we leave off? we left off here", caller=DOMAIN, catalog=catalog,
                           searchers=_searchers(), hooks=guard)
    assert out["ask_back"] and out["scope"]["search"] == [] and "Builder" in out["reason"]
    ambiguous = FederationHooks(resolve=lambda q, m, c: {"ask_back": {"reason": "Two projects match.",
                                                                       "candidates": ["a", "b"]}})
    out = federated_search("status?", caller=BUILDER, catalog=catalog, searchers=_searchers(), hooks=ambiguous)
    assert out["ask_back"] and out["candidates"] == ["a", "b"]
    empty = {sid: StoreAdapter(lambda ctx: []) for sid in ("kg", "docs", "plans")}
    out = federated_search("anything", caller=BUILDER, catalog=catalog, searchers=empty, settings=FAST)
    assert out["ask_back"] and out["reason"].startswith("No layer holds evidence")
    with pytest.raises(ValueError, match="empty"):
        federated_search("  ", caller=BUILDER, catalog=catalog, searchers={})


def test_local_stores_join_the_same_merge(catalog):
    searchers = {k: v for k, v in _searchers().items() if k != "messages"}
    out = federated_search("design", caller=BUILDER, catalog=catalog, searchers=searchers, settings=FAST,
                           extra_store_items={"archive": [{"id": "chunk-9", "content": "said earlier"}]})
    assert "archive" in out["local_layers"] and "messages" in out["local_layers"]
    assert any(it["layer"] == "archive" for it in out["items"])


def test_local_store_adapter_keys_and_reads_its_items_without_being_mapped(catalog):
    """G3 R6: a store searched by the caller keeps its own key and text in the merge."""
    keyed, read = [], []
    archive = StoreAdapter(search=None,
                           key=lambda it: keyed.append(it) or str(it.get("chunk_id")),
                           text=lambda it: read.append(it) or str(it.get("excerpt")))
    assert archive.local and not StoreAdapter(lambda ctx: []).local
    searchers = {**_searchers(), "archive": archive}
    items = [{"chunk_id": "c1", "excerpt": "first", "score": 0.9}, {"chunk_id": "c1", "excerpt": "dup", "score": 0.8},
             {"chunk_id": "c2", "excerpt": "second", "score": 0.7}]
    out = federated_search("design", caller=BUILDER, catalog=catalog, searchers=searchers, settings=FAST,
                           extra_store_items={"archive": items})
    assert "archive" in out["local_layers"]
    assert "archive" not in out["timing_ms"] and "map.archive" not in out["timing_ms"]  # never mapped
    merged = [it for it in out["items"] if it["layer"] == "archive"]
    assert [it["chunk_id"] for it in merged] == ["c1", "c2"]  # keyed by chunk_id: the duplicate collapsed
    assert keyed  # the adapter's key, not the default "id" (absent here, which would merge c1 and c2)


def test_map_reports_a_local_store_as_having_no_searcher(catalog):
    out = map_stores(["kg", "archive"], "q", catalog=catalog, caller=BUILDER,
                     searchers={"kg": lambda ctx: [{"id": "k"}], "archive": StoreAdapter(search=None)},
                     settings=FAST)
    assert out["results"] == {"kg": {"items": [{"id": "k"}]}}
    assert out["missing_layers"] == [{"layer": "archive", "reason": "no searcher"}]


def test_local_store_text_reaches_the_reranker(catalog):
    seen = []

    class Recorder:
        def score(self, query, documents, model):
            seen.extend(documents)
            return [1.0 - i * 0.1 for i in range(len(documents))]

    searchers = {"kg": StoreAdapter(lambda ctx: [{"id": "k1", "content": "kg text", "score": 0.5}]),
                 "archive": StoreAdapter(search=None, key=lambda it: it["chunk_id"], text=lambda it: it["excerpt"])}
    federated_search("q", caller=BUILDER, catalog=catalog, searchers=searchers,
                     settings=RetrievalSettings(deadline_s=5, rerank_model="bge"), reranker=Recorder(),
                     extra_store_items={"archive": [{"chunk_id": "a1", "excerpt": "archive excerpt", "score": 0.4}]})
    assert "archive excerpt" in seen and "kg text" in seen

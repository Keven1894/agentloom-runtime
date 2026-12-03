"""agentloom_runtime.retrieval.deep (G3 R5): the deep cascade on fake retrieval, expanders and readers."""

from __future__ import annotations

import contextvars
import json

import pytest

from agentloom_runtime.retrieval import (
    Caller,
    DeepSettings,
    Expansion,
    Partition,
    RetrievalSettings,
    StoreCatalog,
    deep_retrieve,
    expand_sources,
    map_stores,
)
from agentloom_runtime.retrieval.deep import (
    fit_sections,
    interleave,
    parse_reply,
    source_key,
    verify_citations,
)
from agentloom_runtime.retrieval.readers import reader_from_spec

CATALOG = StoreCatalog.from_dict({
    "scope_default": "legal_set",
    "callers": {"domain": {"default_partition": {"max_visibility": "internal_ops"}}},
    "entries": [
        {"id": "kg", "allowed_callers": ["builder", "domain"], "partitioned": True},
        {"id": "docs", "allowed_callers": ["builder", "domain"]},
        {"id": "messages", "allowed_callers": ["builder", "domain"], "scoped": True},
        {"id": "archive", "allowed_callers": ["builder"]},
    ],
    "intent_routes": {"answer_question": {"standard": {"builder": ["kg", "docs", "messages", "archive"],
                                                       "domain": ["kg", "docs", "messages"]}}},
})
BUILDER = Caller("builder", viewer="builder")
DOMAIN = Caller("domain")

DOCS = {
    ("kg", "n1"): "# Node one\nThe ingest pipeline validates every manifest before upload.",
    ("docs", "d1"): "Doc one says the archive is replicated nightly to the second site.",
    ("messages", "m1"): "Message: please rotate the key on Friday.",
    ("archive", "a1"): "Builder-only session notes.",
    ("kg", "n2"): "# Node two\nThe catalog lists every store and its callers.",
}


class Expanders(dict):
    """Expanders for every store, recording each call."""

    def __init__(self):
        super().__init__()
        self.calls = []
        for store in ("kg", "docs", "messages", "archive"):
            self[store] = self._expand

    def _expand(self, store, ident, hits, caller, partition):
        self.calls.append((store, ident, len(hits), caller.caller_class, partition))
        text = DOCS.get((store, ident))
        return Expansion(text=text, origin=f"{store}/{ident}") if text else None


def hit(store, ident, chunk=0, **extra):
    key = {"kg": "node_id", "docs": "doc_id", "messages": "message_id"}.get(store, "id")
    return {"layer": store, key: ident, "id": f"{ident}#{chunk}", "content": DOCS.get((store, ident), ""), **extra}


class FakeReader:
    name = "fake:reader"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.users = []

    def read(self, system, user):
        self.users.append(user)
        reply = self.replies.pop(0) if self.replies else {}
        return {"text": json.dumps(reply), "model": "fake", "usage": {"input_tokens": 100, "output_tokens": 10},
                "cost_usd": 0.01, "refused": False}


class FakeHelper:
    def __init__(self, **answers):
        self.answers = answers
        self.prompts = []

    def json(self, prompt):
        self.prompts.append(prompt)
        kind = "translate" if prompt.startswith("Translate") else "reform"
        return {"query": self.answers.get(kind, "")}


# --- helpers ---------------------------------------------------------------------------


def test_source_key_groups_chunks_of_one_document():
    assert source_key(hit("kg", "n1", 0)) == source_key(hit("kg", "n1", 3)) == ("kg", "n1")
    assert source_key({"layer": "plans", "path": "docs/p.md", "id": "x"}) == ("plans", "docs/p.md")


def test_fit_sections_keeps_whole_document_or_head_plus_hit_sections():
    doc = "# Title\nintro\n" + "".join(f"## S{i}\n" + ("filler " * 40) + "\n" for i in range(6))
    assert fit_sections(doc, [], len(doc)) == (doc, False)
    hit_section = "## S4\n" + ("filler " * 40)
    text, cut = fit_sections(doc, ["x" * 60 + "## s4 " + "filler " * 30], 700)
    assert cut is True and text.startswith("# Title") and "## S4" in text and len(text) <= 700
    assert hit_section[:20] in text


def test_interleave_and_parse_and_verify():
    a = [{"layer": "kg", "id": "1"}, {"layer": "kg", "id": "2"}]
    b = [{"layer": "kg", "id": "1"}, {"layer": "docs", "id": "3"}]
    assert [i["id"] for i in interleave(a, b)] == ["1", "2", "3"]
    assert parse_reply('noise {"answer": "x"} tail') == {"answer": "x"}
    assert parse_reply("not json") == {}
    sources = [{"source_id": "S1", "text": "The  Archive is replicated   nightly."}]
    out = verify_citations([{"source_id": "S1", "quote": "archive is replicated nightly."},
                            {"source_id": "S1", "quote": "weekly"}, {"source_id": "S9", "quote": "archive"}], sources)
    assert [c["verified"] for c in out] == [True, False, False]


# --- expansion follows the catalog ------------------------------------------------------


def expand(items, caller, **kw):
    ex = Expanders()
    out = expand_sources(items, catalog=CATALOG, caller=caller, expanders=ex,
                         max_sources=kw.get("max_sources", 8), per_source_chars=kw.get("per_source", 10_000),
                         total_chars=kw.get("total", 100_000))
    return out, ex


def test_expansion_groups_hits_by_source_in_hit_order():
    out, ex = expand([hit("kg", "n1", 0), hit("docs", "d1"), hit("kg", "n1", 1)], BUILDER)
    assert [(s["layer"], s["id"], s["source_id"]) for s in out] == [("kg", "n1", "S1"), ("docs", "d1", "S2")]
    assert out[0]["hit_chunks"] == ["n1#0", "n1#1"] and out[0]["origin"] == "kg/n1"
    assert ex.calls[0][2] == 2  # both chunks reach the expander


def test_builder_only_store_is_never_expanded_for_a_domain_caller():
    out, ex = expand([hit("archive", "a1"), hit("docs", "d1")], DOMAIN)
    assert [s["layer"] for s in out] == ["docs"]
    assert all(call[0] != "archive" for call in ex.calls)


def test_scoped_store_needs_a_viewer():
    out, _ = expand([hit("messages", "m1")], DOMAIN)
    assert out == []
    out, _ = expand([hit("messages", "m1")], Caller("domain", viewer="alice"))
    assert [s["layer"] for s in out] == ["messages"]


def test_partitioned_store_expander_receives_the_partition():
    _, ex = expand([hit("kg", "n1")], DOMAIN)
    assert ex.calls[0][4] == Partition(max_visibility="internal_ops")
    _, ex = expand([hit("kg", "n1")], Caller("domain", partition=Partition(max_visibility="public")))
    assert ex.calls[0][4] == Partition(max_visibility="public")
    _, ex = expand([hit("docs", "d1")], DOMAIN)
    assert ex.calls[0][4] is None


def test_budgets_bound_sources_and_characters():
    items = [hit("kg", "n1"), hit("docs", "d1"), hit("kg", "n2")]
    out, _ = expand(items, BUILDER, max_sources=2)
    assert len(out) == 2
    out, _ = expand(items, BUILDER, per_source=10)
    assert all(s["chars"] <= 10 for s in out) and all(s["sectioned"] for s in out)
    out, _ = expand(items, BUILDER, total=70)
    assert sum(s["chars"] for s in out) <= 70


def test_store_without_expander_or_empty_text_is_skipped():
    ex = Expanders()
    del ex["docs"]
    out = expand_sources([hit("docs", "d1"), hit("kg", "missing"), hit("kg", "n1")], catalog=CATALOG,
                         caller=BUILDER, expanders=ex, max_sources=8, per_source_chars=1000, total_chars=10_000)
    assert [(s["layer"], s["id"]) for s in out] == [("kg", "n1")]


# --- the cascade ------------------------------------------------------------------------


def test_cascade_answers_with_verified_citations_and_trace():
    seen = []

    def retrieve(query):
        seen.append(query)
        return [hit("kg", "n1"), hit("docs", "d1")]

    reader = FakeReader({"answer": "Manifests are validated.", "abstained": False, "missing": "",
                         "citations": [{"source_id": "S1", "quote": "validates every manifest before upload"},
                                       {"source_id": "S2", "quote": "never said"}]})
    out = deep_retrieve("How is ingest checked?", retrieve=retrieve, catalog=CATALOG, caller=BUILDER,
                        expanders=Expanders(), reader=reader, helper=FakeHelper())
    assert seen == ["How is ingest checked?"]  # English: no translation
    assert out["answer"] == "Manifests are validated." and out["abstained"] is False
    assert [c["verified"] for c in out["citations"]] == [True, False]
    assert [s["id"] for s in out["sources"]] == ["n1", "d1"] and "text" not in out["sources"][0]
    assert out["trace"]["reader"] == "fake:reader" and out["trace"]["cost_usd"] == 0.01
    assert out["trace"]["usage"] == {"input_tokens": 100, "output_tokens": 10}
    assert '<source id="S1" layer="kg"' in reader.users[0] and "Question (repeated)" in reader.users[0]


def test_chinese_question_is_also_searched_in_english():
    seen = []

    def retrieve(query):
        seen.append(query)
        return [hit("kg", "n1")] if query.startswith("How") else [hit("docs", "d1")]

    out = deep_retrieve("数据如何校验？", retrieve=retrieve, catalog=CATALOG, caller=BUILDER, expanders=Expanders(),
                        reader=FakeReader({"answer": "x"}), helper=FakeHelper(translate="How is data checked?"))
    assert seen == ["数据如何校验？", "How is data checked?"]
    assert {s["id"] for s in out["sources"]} == {"d1", "n1"}
    assert out["trace"]["stages"]["recall_rerank"]["queries"] == seen


def test_round_two_adds_sources_for_what_is_missing():
    def retrieve(query):
        return [hit("kg", "n1")] if query == "q" else [hit("kg", "n1"), hit("kg", "n2")]

    reader = FakeReader({"answer": "part", "missing": "the store list", "citations": []},
                        {"answer": "full", "missing": "", "citations": []})
    out = deep_retrieve("q", retrieve=retrieve, catalog=CATALOG, caller=BUILDER, expanders=Expanders(),
                        reader=reader, helper=FakeHelper(reform="store catalog callers"))
    assert out["answer"] == "full"
    assert [(s["id"], s["source_id"]) for s in out["sources"]] == [("n1", "S1"), ("n2", "S2")]
    assert out["trace"]["stages"]["round2"]["added_sources"] == 1
    assert out["trace"]["usage"]["input_tokens"] == 200 and out["trace"]["cost_usd"] == 0.02


def test_no_helper_means_no_translation_and_no_round_two():
    calls = []
    reader = FakeReader({"answer": "part", "missing": "more"})
    out = deep_retrieve("数据？", retrieve=lambda q: calls.append(q) or [hit("kg", "n1")], catalog=CATALOG,
                        caller=BUILDER, expanders=Expanders(), reader=reader, helper=None,
                        settings=DeepSettings(second_round=True))
    assert calls == ["数据？"] and "round2" not in out["trace"]["stages"] and len(reader.users) == 1


def test_refusal_skips_round_two():
    class Refusing(FakeReader):
        def read(self, system, user):
            return {"text": "", "model": "fake", "usage": {}, "cost_usd": None, "refused": True}

    helper = FakeHelper(reform="x")
    out = deep_retrieve("q", retrieve=lambda q: [hit("kg", "n1")], catalog=CATALOG, caller=BUILDER,
                        expanders=Expanders(), reader=Refusing(), helper=helper)
    assert out["trace"]["stages"]["read"]["refused"] is True and helper.prompts == []
    assert out["trace"]["cost_usd"] is None


def test_domain_caller_cascade_never_reads_builder_only_or_unscoped_sources():
    reader = FakeReader({"answer": "x"})
    out = deep_retrieve("q", retrieve=lambda q: [hit("archive", "a1"), hit("messages", "m1"), hit("docs", "d1")],
                        catalog=CATALOG, caller=DOMAIN, expanders=Expanders(), reader=reader)
    assert [s["layer"] for s in out["sources"]] == ["docs"]
    assert "Builder-only" not in reader.users[0] and "rotate the key" not in reader.users[0]


def test_reader_spec():
    assert reader_from_spec("openai:gpt-5.5").name == "openai:gpt-5.5"
    assert reader_from_spec("openai").model == "gpt-5.5"
    assert reader_from_spec("anthropic:claude-opus-5-5").name == "anthropic:claude-opus-5-5"
    with pytest.raises(ValueError):
        reader_from_spec("llama:7b")


# --- map_stores carries the caller's context into searcher threads ------------------------

PROFILE = contextvars.ContextVar("profile", default="process default")


def test_map_searchers_see_the_callers_context_variables():
    catalog = StoreCatalog.from_dict({"entries": [{"id": "a", "allowed_callers": ["builder"]},
                                                  {"id": "b", "allowed_callers": ["builder"]}],
                                      "intent_routes": {"q": {"s": {"builder": ["a", "b"]}}}})
    token = PROFILE.set("deep")
    try:
        out = map_stores(["a", "b"], "q", catalog=catalog, caller=BUILDER,
                         searchers={"a": lambda ctx: [{"id": PROFILE.get()}], "b": lambda ctx: [{"id": PROFILE.get()}]},
                         settings=RetrievalSettings(deadline_s=5))
    finally:
        PROFILE.reset(token)
    assert out["results"]["a"]["items"] == [{"id": "deep"}] and out["results"]["b"]["items"] == [{"id": "deep"}]
    assert PROFILE.get() == "process default"

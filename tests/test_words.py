"""Search by words (agentloom_runtime.kg.words): any language, common words count little, nothing is hidden by a score."""

from __future__ import annotations

import pytest

from agentloom_runtime.kg import words

ROWS = [(key, words.fold(text)) for key, text in {
    "invoice": "Invoice terms: Acme pays within 30 days",
    "vpn": "How to reach the VPN: ask IT for the key",
    "trip": "We book the trip for the team, and the hotel",
    "zh": "\u6211\u4eec\u7684\u53d1\u7968\u7531\u5c0f\u738b\u5904\u7406",      # who handles invoices
    "zh2": "\u6211\u4eec\u6bcf\u5468\u4e00\u5f00\u4f1a",                          # we meet on Mondays
    "ko": "\uc1a1\uc7a5\uc740 \ub9e4\uc6d4 \ub9d0\uc5d0 \ubcf4\ub0c5\ub2c8\ub2e4",
    "ja": "\u8acb\u6c42\u66f8\u306f\u6708\u672b\u306b\u9001\u308a\u307e\u3059",
    "ru": "\u0421\u0447\u0435\u0442\u0430 \u043e\u0442\u043f\u0440\u0430\u0432\u043b\u044f\u0435\u043c \u0432 \u043a\u043e\u043d\u0446\u0435 \u043c\u0435\u0441\u044f\u0446\u0430",
    "ar": "\u0646\u0631\u0633\u0644 \u0627\u0644\u0641\u0648\u0627\u062a\u064a\u0631 \u0641\u064a \u0646\u0647\u0627\u064a\u0629 \u0627\u0644\u0634\u0647\u0631",
    "hi": "\u091a\u093e\u0932\u093e\u0928 \u092e\u0939\u0940\u0928\u0947 \u0915\u0947 \u0905\u0902\u0924 \u092e\u0947\u0902",
}.items()]


@pytest.mark.parametrize("question, first", [
    ("How do we handle the invoices for Acme?", "invoice"),
    ("what is the vpn", "vpn"),
    ("\uff36\uff30\uff2e", "vpn"),                                                     # full-width letters
    ("\u6211\u4eec\u600e\u4e48\u5904\u7406\u53d1\u7968", "zh"),                       # how do we handle invoices
    ("\uc1a1\uc7a5\uc744 \uc5b8\uc81c", "ko"),                                        # the ending differs from the text
    ("\u8acb\u6c42\u66f8\u306f\u3044\u3064", "ja"),
    ("\u043a\u043e\u0433\u0434\u0430 \u0441\u0447\u0435\u0442\u0430", "ru"),
    ("\u0627\u0644\u0641\u0648\u0627\u062a\u064a\u0631", "ar"),
    ("\u091a\u093e\u0932\u093e\u0928", "hi"),
])
def test_a_question_finds_its_row_in_any_script(question, first):
    ranked = words.rank(question, ROWS)
    assert ranked[0][0] == first and 0 < ranked[0][1] <= 1


@pytest.mark.parametrize("one, many", [
    ("invoice", "invoices"), ("address", "addresses"), ("copy", "copies"), ("policy", "policies"), ("branch", "branches"),
    ("box", "boxes"), ("license", "licenses"), ("status", "status"), ("day", "days")])
def test_one_and_many_are_the_same_word(one, many):
    for asked, written in ((one, many), (many, one)):
        assert words.rank(asked, [("row", words.fold(f"The {written} of Acme"))]) == [("row", 1.0)], (asked, written)


def test_a_question_of_common_words_or_none():
    assert {key for key, _ in words.rank("the", ROWS)} == {"vpn", "trip"}  # nothing else was asked for
    assert words.rank("zebra", ROWS) == words.rank("?!", ROWS) == words.rank("invoice", []) == []


def test_rare_words_decide_and_the_odd_common_word_is_cut():
    rows = [(f"n{i}", words.fold(f"weekly report number {i}")) for i in range(50)] + [("x", "report on the harbour crane")]
    ranked = words.rank("report about the harbour crane", rows)
    assert ranked == [ranked[0]] and ranked[0][0] == "x"
    assert len(words.rank("report", rows)) == 51


def test_an_excerpt_shows_the_place_that_answers():
    page = "# Handbook\n\n" + "Nothing about it here. " * 60 + "\nThe spare key hangs behind the blue cabinet. Ask Ana.\n" + "More. " * 90
    shown = words.excerpt("where is the spare key", page, 200)
    assert shown.startswith("... The spare key hangs behind the blue cabinet.") and len(shown) == 200
    assert words.excerpt("handbook", page, 200) == page[:200], "it is at the beginning"
    assert words.excerpt("zebra", page, 200) == page[:200], "found by meaning, not by words"
    assert words.excerpt("spare key", "short", 200) == "short" and words.excerpt("key", page, 0) == ""
    zh = "\u6ca1\u6709\u5173\u7cfb\u7684\u8bdd\u3002" * 60 + "\u4ed8\u6b3e\u540e\u4e09\u5929\u5185\u5f00\u53d1\u7968\u3002"
    assert "\u5f00\u53d1\u7968" in words.excerpt("\u600e\u4e48\u5f00\u53d1\u7968", zh, 60)

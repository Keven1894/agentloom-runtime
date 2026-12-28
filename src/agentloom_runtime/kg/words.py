"""Matching by words, for a team that sends no text to an embedding provider.

A question is cut into words, whatever its script. Text written without spaces between words (Chinese,
Japanese, Thai ...) and Korean, whose endings are attached to the word, is cut into pairs of characters.
A row scores by how much of the question it contains, and a word counts for more the fewer rows have it. That
settles common words in any language once there are many rows; for the first weeks of a team, ``COMMON``
names the usual ones in English and Chinese. Only rows the reader may see are counted, so a score tells
nothing about others.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Iterable

COMMON = frozenset((
    "a about an and any are as at be been but by can could did do does for from had has have how i if in into is it "
    "its me my no not of on or our please should so some tell than that the their them then there these they this "
    "those to us was we were what when where which who whom whose why will with would you your "
    "我们 你们 他们 咱们 怎么 什么 如何 哪些 哪个 哪里 是否 可以 这个 那个 一个 没有 请问 关于 以及").split())
_PAIRED = re.compile("([\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af"
                     "\uf900-\ufaff\U00020000-\U0003ffff]+)")
CUT = 1 / 3  # of the best score: a row below it shares only an odd word with the question
_SENTENCE = re.compile(r"[^\n.!?\u3002\uff01\uff1f]*[\n.!?\u3002\uff01\uff1f]*")


def fold(text: str) -> str:
    """Upper and lower case, and full and half width, are the same."""
    return unicodedata.normalize("NFKC", text or "").casefold()


def terms(question: str) -> list[str]:
    """The question's words, each once."""
    clean = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in fold(question))
    out: list[str] = []
    for word in clean.split():
        for part in filter(None, _PAIRED.split(word)):
            if _PAIRED.match(part):
                out += [part[i:i + 2] for i in range(len(part) - 1)] or [part]
            elif len(part) > 1:
                out.append(part)
    return list(dict.fromkeys([t for t in out if t not in COMMON] or out))


def forms(term: str) -> tuple[str, ...]:
    """What to look for. It is looked for inside words, so ``invoice`` finds ``invoices``; this is for the
    other direction, and for the English plurals that change the word."""
    if re.search(r"[a-z]{2}ies$", term):
        return term, term[:-3] + "y"
    if re.search(r"[a-z][b-df-hj-np-tv-z]y$", term):
        return term, term[:-1] + "ies"
    if re.search(r"[a-z](?:ss|x|ch|sh)es$", term):
        return (term[:-2],)
    if re.search(r"[a-z]{2}[a-rt-z]s$", term):
        return (term[:-1],)
    return (term,)


def excerpt(question: str, text: str, limit: int) -> str:
    """At most ``limit`` characters of ``text``: its beginning, or, when the sentence with most of the question's
    words lies further on, what starts there."""
    if len(text) <= limit:
        return text
    wanted, best, start = [forms(term) for term in terms(question)], 0, 0
    for sentence in _SENTENCE.finditer(text):
        folded = fold(sentence.group())
        score = sum(any(form in folded for form in each) for each in wanted)
        if score > best:
            best, start, end = score, sentence.start(), sentence.end()
    if not best or end <= limit:
        return text[:limit]
    return ("... " + text[start:].lstrip())[:limit]


def rank(question: str, rows: Iterable[tuple[str, str]]) -> list[tuple[str, float]]:
    """``(key, score)`` of the rows that answer ``question`` best, best first; ``rows`` are ``(key, folded text)``."""
    wanted, rows = terms(question), list(rows)
    holds = {term: {key for key, text in rows if any(form in text for form in forms(term))} for term in wanted}
    weight = {term: math.log(1 + len(rows) / (1 + len(keys))) for term, keys in holds.items()}
    total = sum(weight.values())
    scored = [(key, sum(weight[t] for t in wanted if key in holds[t]) / total) for key, _ in rows] if total else []
    best = max((score for _, score in scored), default=0.0)
    return sorted(((key, score) for key, score in scored if score and score >= best * CUT), key=lambda x: -x[1])

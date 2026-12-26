"""Findings that can be checked, and the loop between the one who works and the ones who check."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

#: A finding quotes the text it is about. ``check`` turns it into something code can test from then on.
FINDINGS_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["findings"],
    "properties": {"findings": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["file", "quote", "problem", "fix", "severity", "check"],
        "properties": {
            "file": {"type": "string", "description": "path of the file, exactly as given"},
            "quote": {"type": "string", "description": "the words the finding is about, copied exactly"},
            "problem": {"type": "string"},
            "fix": {"type": "string"},
            "severity": {"type": "string", "enum": ["must_fix", "should_fix"]},
            "check": {
                "type": "object", "additionalProperties": False, "required": ["kind", "text"],
                "properties": {
                    "kind": {"type": "string", "enum": ["none", "absent", "present"],
                             "description": "absent/present: this exact text must never/always be in the file"},
                    "text": {"type": "string"}}}}}}},
}


@dataclass(frozen=True)
class Finding:
    file: str
    quote: str
    problem: str
    fix: str
    severity: str
    check: Mapping[str, str] = field(default_factory=lambda: {"kind": "none", "text": ""})

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def __str__(self) -> str:
        return f"{self.file}: {self.problem} (quote: {self.quote!r}; suggested: {self.fix})"


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def check_findings(raw: Sequence[Mapping[str, Any]], files: Mapping[str, str]) -> tuple[list[Finding], list[Finding]]:
    """``(confirmed, unconfirmed)``: a finding counts only if its quote really is in the file it names."""
    good, bad = [], []
    for item in raw:
        f = Finding(**{k: item[k] for k in ("file", "quote", "problem", "fix", "severity", "check")})
        quote = _flat(f.quote)
        (good if quote and quote in _flat(files.get(f.file, "")) else bad).append(f)
    return good, bad


@dataclass
class Outcome:
    status: str  # "passed" | "undecided"
    value: Any
    rounds: int
    open: list[str] = field(default_factory=list)  # what is still not settled, for the person
    notes: list[Finding] = field(default_factory=list)  # should_fix findings that did not block
    unconfirmed: list[Finding] = field(default_factory=list)


def work_and_review(work: Callable[[list[str], Any], Any], check: Callable[[Any], list[str]],
                    review: Callable[[Any], tuple[list[Finding], list[Finding]]], rounds: int,
                    start: Optional[Any] = None) -> Outcome:
    """Work, check by code, review by another family; repeat at most ``rounds`` times, then ask the person.

    ``work(problems, previous)`` gets the open problems (empty the first time) and its previous result. With
    ``start`` the first round reviews that instead of working. ``check`` runs before every review, so a model is never
    paid to find what code can find. There is no path that turns "undecided" into "passed".
    """
    problems: list[str] = []
    value = start
    notes: list[Finding] = []
    unconfirmed: list[Finding] = []
    for n in range(rounds + 1):
        if value is None or problems:
            value = work(problems, value)
        problems = check(value)
        if problems:
            continue
        confirmed, unconfirmed = review(value)
        notes = [f for f in confirmed if f.severity != "must_fix"]
        problems = [str(f) for f in confirmed if f.severity == "must_fix"]
        if not problems:
            # A serious finding whose quote is wrong is no proof, but the person hears about it.
            return Outcome("passed", value, n + 1, notes=notes, unconfirmed=unconfirmed)
    return Outcome("undecided", value, rounds + 1, open=problems, notes=notes, unconfirmed=unconfirmed)

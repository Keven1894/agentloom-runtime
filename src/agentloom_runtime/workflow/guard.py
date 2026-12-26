"""What may not leave this machine: checked by code, on every text, before any model sees it.

The built-in rules know shapes (keys, private keys, emails, machine paths, private addresses). Names of people,
clients and hosts are the instance's business: they come from a local terms file, one per line, which must stay out
of public repositories. ``=> replacement`` after a term says what may stand in its place (used by workflows that
rewrite text; the guard itself only refuses).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional

RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("credential", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}")),
    ("credential", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}")),
    ("credential", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("credential", re.compile(r"\b(?:gh[pousr]_|github_pat_|glpat-)[A-Za-z0-9_-]{16,}")),
    ("credential", re.compile(r"\bxox[abps]-[A-Za-z0-9-]{10,}")),
    ("credential", re.compile(r"\bals_[A-Za-z0-9_-]{8,}")),
    ("credential", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("credential", re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?key|token)\b\s*[:=]\s*"
                              r"['\"][^'\"\s<>{}$]{8,}['\"]")),
    ("email address", re.compile(r"\b[\w.+-]+@(?!example\.(?:com|org|net)\b)[\w-]+\.[A-Za-z][\w.-]*\b")),
    ("machine path", re.compile(r"(?<![\w./-])/(?:home|Users|root)/[\w.-]+")),
    ("machine path", re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/](?:Users|projects)[\\/]", re.I)),
    ("private address", re.compile(r"\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
                                   r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})\b")),
)


@dataclass(frozen=True)
class Leak:
    rule: str
    line: int
    shown: str  # enough to find it, never the whole secret
    where: str = ""

    def __str__(self) -> str:
        return f"{self.where + ':' if self.where else ''}line {self.line}: {self.rule} ({self.shown})"


def load_terms(path: Path | str) -> dict[str, Optional[str]]:
    """``term`` or ``term => replacement`` per line; ``#`` starts a comment line."""
    out: dict[str, Optional[str]] = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        term, arrow, new = line.partition("=>")
        out[term.strip()] = new.strip() if arrow else None
    return out


@dataclass
class Guard:
    terms: Mapping[str, Optional[str]] = field(default_factory=dict)
    allow: Iterable[str] = ()  # exact strings that look private and are not (a public author's address)

    def __post_init__(self) -> None:
        self._terms = [(t, re.compile(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])", re.I))
                       for t in self.terms]

    def scan(self, text: str, where: str = "", names: bool = True) -> list[Leak]:
        """Every leak in ``text``. ``names=False`` skips the terms file and checks shapes only."""
        out = []
        for rule, rx in RULES:
            for m in rx.finditer(text):
                if m.group(0) not in self.allow:
                    shown = m.group(0)[:4] + "…" if rule == "credential" else m.group(0)
                    out.append(Leak(rule, text.count("\n", 0, m.start()) + 1, shown, where))
        for term, rx in self._terms if names else ():
            for m in rx.finditer(text):
                out.append(Leak("private name", text.count("\n", 0, m.start()) + 1, term, where))
        return sorted(out, key=lambda x: (x.where, x.line))

    def replace_names(self, text: str) -> str:
        """Apply the terms that carry a replacement; the others stay and are refused by ``scan``."""
        for term, rx in self._terms:
            if self.terms[term] is not None:
                text = rx.sub(lambda _m, new=self.terms[term]: new, text)
        return text

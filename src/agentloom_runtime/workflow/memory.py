"""Accepted results, kept so that code can repeat them: this is why a workflow gets cheaper with use.

A document is cut into blocks (paragraphs, headings, whole code fences, top-level code). The accepted result of each
block is stored under the hash of its source. Next time code fills in every block it knows, and a model sees only the
blocks that are new or changed.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

FULL_REVIEW_EVERY = 10
_FENCE = re.compile(r"^\s*(```+|~~~+)")


@dataclass(frozen=True)
class Block:
    text: str
    gap: str  # the line ends and blank lines that follow it; "".join(text + gap) is the document


def split_blocks(text: str, code: bool = False) -> list[Block]:
    """Cut at blank lines, but never inside a fence, front matter or (``code=True``) an indented body."""
    lines = text.splitlines(keepends=True)
    blocks: list[Block] = []
    current: list[str] = []
    fence: Optional[str] = None
    front = bool(lines) and not code and lines[0].rstrip() == "---"
    i = 0
    while i < len(lines):
        line = lines[i]
        if front:
            current.append(line)
            front = not (len(current) > 1 and line.rstrip() == "---")
            i += 1
            continue
        if not code:
            m = _FENCE.match(line)
            if m and fence is None:
                fence = m.group(1)
            elif m and m.group(1).startswith(fence or "") and line.strip() == m.group(1):
                fence = None
        if line.strip() or fence is not None or not current:
            current.append(line)
            i += 1
            continue
        j = i
        while j < len(lines) and not lines[j].strip():
            j += 1
        if code and j < len(lines) and lines[j][:1] in " \t":  # still inside the same function or class
            current.extend(lines[i:j])
        else:
            blocks.append(_block(current, lines[i:j]))
            current = []
        i = j
    if current:
        blocks.append(_block(current, []))
    return blocks


def _block(lines: list[str], blanks: list[str]) -> Block:
    text = "".join(lines)
    body = text.rstrip("\n")
    return Block(body, text[len(body):] + "".join(blanks))


def fingerprint(files: Mapping[str, str]) -> str:
    """One hash for a set of files (path -> text), independent of order and line ends."""
    h = hashlib.sha256()
    for path in sorted(files):
        body = hashlib.sha256(files[path].replace("\r\n", "\n").encode("utf-8")).hexdigest()
        h.update(f"{path}\0{body}\n".encode("utf-8"))
    return h.hexdigest()


class BlockMemory:
    """source block -> accepted text (``None``: the block is left out)."""

    def __init__(self, entries: Optional[Mapping[str, Optional[str]]] = None):
        self.entries: dict[str, Optional[str]] = dict(entries or {})

    @staticmethod
    def key(scope: str, text: str) -> str:
        return hashlib.sha256(f"{scope}\0{text}".encode("utf-8")).hexdigest()[:24]

    def knows(self, scope: str, text: str) -> bool:
        return self.key(scope, text) in self.entries

    def get(self, scope: str, text: str) -> Optional[str]:
        return self.entries[self.key(scope, text)]

    def learn(self, scope: str, text: str, result: Optional[str]) -> None:
        self.entries[self.key(scope, text)] = result

    def unknown(self, scope: str, blocks: Iterable[Block]) -> list[int]:
        return [i for i, b in enumerate(blocks) if not self.knows(scope, b.text)]

    def render(self, scope: str, blocks: Iterable[Block]) -> str:
        """The whole document from memory; raises ``KeyError`` when a block is not covered."""
        out = []
        for b in blocks:
            text = self.get(scope, b.text)
            if text is not None:
                out.append(text + (b.gap or "\n"))
        return "".join(out).rstrip("\n") + "\n" if out else ""

    def keep_only(self, used: Iterable[tuple[str, str]]) -> None:
        """Forget what the current sources no longer use."""
        live = {self.key(scope, text) for scope, text in used}
        self.entries = {k: v for k, v in self.entries.items() if k in live}


def needs_full_review(record: Mapping[str, Any], *, reviewer: str, rules: str) -> Optional[str]:
    """Why everything must be reviewed again although little changed, or ``None``.

    ``record`` is what the last full review left: ``{"reviewer", "rules", "runs_since"}``.
    """
    if not record:
        return "never reviewed in full"
    if record.get("reviewer") != reviewer:
        return "the reviewer model changed"
    if record.get("rules") != rules:
        return "the rules changed"
    if int(record.get("runs_since", 0)) >= FULL_REVIEW_EVERY:
        return f"{FULL_REVIEW_EVERY} runs since the last full review"
    return None


def dumps(value: Any) -> str:
    """JSON the way records are kept in git: stable order, readable text."""
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

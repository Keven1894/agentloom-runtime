"""Section-aware Markdown chunking, shared by the memory pipelines.

Every pipeline that embeds Markdown (the knowledge graph, plan provenance, document
shares) must agree on what a chunk *is*, because a document that is one chunk in one layer
and five in another retrieves differently depending on which layer answers, for no reason
a reader could predict. They must also agree on the id scheme: each writes ``#0001``-suffixed
continuation rows into its own table and diffs against those ids.

This module is that one definition. Behaviour is moved, not rewritten, from the reference
deployment, where it was extracted after the knowledge graph gained section chunking and
plan memory kept clipping documents at 12,000 characters for another day, silently.
"""

from __future__ import annotations

# Sections are packed up to TARGET, and a single section larger than MAX is
# split rather than clipped. TARGET below MAX leaves room for a section to be
# kept whole instead of being cut at an arbitrary offset.
CHUNK_TARGET_CHARS = 4000
CHUNK_MAX_CHARS = 6000

# A trailing fragment shorter than this is appended to the previous chunk: on its
# own it is a row that retrieves badly and dilutes the neighbour it belongs to.
# Not to be confused with a pipeline's own "too short to embed at all" floor,
# which is that pipeline's policy about whole documents.
MIN_TAIL_CHARS = 30

#: What a pipeline that clips a document writes where it stopped, so that a reader can tell.
CLIPPED = "...(truncated)"


def split_sections(body: str) -> list[str]:
    """Split a Markdown body on top-level '##' headings.

    Section boundaries rather than fixed offsets, because a chunk should be a unit
    a reader would cite, and because inserting a paragraph in section 2 must not
    shift every chunk after it and force a re-embed of the whole document.
    """
    lines = body.splitlines(keepends=True)
    sections: list[str] = []
    current: list[str] = []
    in_fence = False

    for line in lines:
        stripped = line.lstrip()
        # Headings inside fenced code blocks are not headings.
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
        if not in_fence and stripped.startswith("## ") and current:
            sections.append("".join(current))
            current = [line]
        else:
            current.append(line)

    if current:
        sections.append("".join(current))
    return [s for s in sections if s.strip()]


def hard_split(text: str, size: int) -> list[str]:
    """Last resort for a single section larger than one chunk.

    Prefers a paragraph break near the limit so a chunk does not end mid-sentence.
    """
    pieces: list[str] = []
    remaining = text
    while len(remaining) > size:
        window = remaining[:size]
        cut = window.rfind("\n\n")
        if cut < size // 2:
            cut = window.rfind("\n")
        if cut < size // 2:
            cut = size
        pieces.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    if remaining.strip():
        pieces.append(remaining)
    return pieces


def chunk_markdown(title: str, body: str) -> list[str]:
    """Pack a document into title-prefixed chunks of at most CHUNK_MAX_CHARS."""
    units: list[str] = []
    for section in split_sections(body):
        if len(section) > CHUNK_MAX_CHARS:
            units.extend(hard_split(section, CHUNK_MAX_CHARS))
        else:
            units.append(section)

    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for unit in units:
        if buf and buf_len + len(unit) > CHUNK_TARGET_CHARS:
            chunks.append("".join(buf).strip())
            buf, buf_len = [], 0
        buf.append(unit)
        buf_len += len(unit)
    if buf:
        chunks.append("".join(buf).strip())

    # A trailing scrap is worth less as its own row than appended to its neighbour.
    if len(chunks) > 1 and len(chunks[-1]) < MIN_TAIL_CHARS:
        tail = chunks.pop()
        chunks[-1] = f"{chunks[-1]}\n\n{tail}"

    # Every chunk carries the document title, so a fragment retrieved on its own
    # still says what document it belongs to.
    return [f"{title}\n\n{c}" for c in chunks if c.strip()]


def split_exact(body: str, largest: int = CHUNK_MAX_CHARS) -> list[str]:
    """Cut like ``chunk_markdown``, but the parts joined are ``body`` again, for a page that is read whole later.

    A section longer than ``largest`` ends after a paragraph, else a line, a sentence or a word, else anywhere.
    What is left of a section, or of the page, stays with the part before it when it is shorter than
    ``MIN_TAIL_CHARS``, so a part has less than ``largest + 2 * MIN_TAIL_CHARS`` characters.
    """
    sections = split_sections(body) or [""]
    sections[0] = body[:len(body) - sum(map(len, sections))] + sections[0]  # blank lines before the first heading
    units: list[str] = []
    for section in sections:
        cut = len(section) > largest
        while len(section) > largest:
            end = _last_break(section[:largest])
            units.append(section[:end])
            section = section[end:]
        if cut and len(section) < MIN_TAIL_CHARS:
            units[-1] += section
        else:
            units.append(section)
    parts: list[str] = []
    for unit in units:
        if parts and len(parts[-1]) + len(unit) <= min(CHUNK_TARGET_CHARS, largest):
            parts[-1] += unit
        else:
            parts.append(unit)
    if len(parts) > 1 and len(parts[-1]) < MIN_TAIL_CHARS:
        tail = parts.pop()
        parts[-1] += tail
    return [p for p in parts if p]


def _last_break(window: str) -> int:
    for marks in (("\n\n",), ("\n",), ("。", "！", "？", ". ", "! ", "? "), (" ", "，", "、")):
        end = max(window.rfind(mark) + len(mark) if mark in window else 0 for mark in marks)
        if end >= len(window) // 2:
            return end
    return len(window)


def chunk_id(base_id: str, index: int) -> str:
    """Row id for chunk `index` of a document whose single-chunk id is `base_id`.

    Chunk 0 keeps the unsuffixed id on purpose. Existing rows are referenced
    elsewhere by that id - `docshare_memory_links.memory_id`, for one - so
    keeping it makes adding chunks an insert plus a content update, not a
    delete-and-reinsert of the whole corpus.
    """
    return base_id if index == 0 else f"{base_id}#{index:04d}"


# Contextual ## + ### breadcrumb chunking parameters (P2-2a shadow gate).
# Sized to ~450-700 tokens so every chunk fits cleanly inside bge@1024 without
# tail truncation, while preserving parent `## > ###` section hierarchy.
CONTEXTUAL_TARGET_CHARS = 1800
CONTEXTUAL_MAX_CHARS = 2800


def split_sections_contextual(body: str) -> list[tuple[str, str]]:
    """Split a Markdown body on '## ' and '### ' headings (outside code fences).

    Returns ``[(breadcrumb, section_text), ...]`` where ``breadcrumb`` tracks the
    enclosing ``##`` and optional ``###`` heading (e.g. ``"5. How a retrieve runs > 5.2 Scope"``).
    """
    lines = body.splitlines(keepends=True)
    sections: list[tuple[str, str]] = []
    current: list[str] = []
    h2 = ""
    h3 = ""
    current_crumb = ""
    in_fence = False

    def _flush() -> None:
        text = "".join(current)
        if text.strip():
            sections.append((current_crumb, text))

    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
        if not in_fence and stripped.startswith("## "):
            if current:
                _flush()
                current = []
            h2 = stripped[3:].strip()
            h3 = ""
            current_crumb = h2
            current.append(line)
        elif not in_fence and stripped.startswith("### "):
            if current:
                _flush()
                current = []
            h3 = stripped[4:].strip()
            current_crumb = f"{h2} > {h3}" if h2 else h3
            current.append(line)
        else:
            current.append(line)

    if current:
        _flush()
    return sections


def chunk_markdown_contextual(
    title: str,
    body: str,
    *,
    target_chars: int = CONTEXTUAL_TARGET_CHARS,
    max_chars: int = CONTEXTUAL_MAX_CHARS,
) -> list[str]:
    """Pack a document into breadcrumb-prefixed chunks bounded by ``max_chars``."""
    units: list[tuple[str, str]] = []
    for crumb, section in split_sections_contextual(body):
        if len(section) > max_chars:
            for piece in hard_split(section, max_chars):
                units.append((crumb, piece))
        else:
            units.append((crumb, section))

    if not units:
        return []

    packed: list[tuple[list[str], str]] = []
    buf: list[str] = []
    crumbs: list[str] = []
    buf_len = 0
    for crumb, unit in units:
        if buf and buf_len + len(unit) > target_chars:
            packed.append((crumbs, "".join(buf).strip()))
            buf, crumbs, buf_len = [], [], 0
        buf.append(unit)
        buf_len += len(unit)
        if crumb and crumb not in crumbs:
            crumbs.append(crumb)
    if buf:
        packed.append((crumbs, "".join(buf).strip()))

    if len(packed) > 1 and len(packed[-1][1]) < MIN_TAIL_CHARS:
        tail_crumbs, tail_text = packed.pop()
        prev_crumbs, prev_text = packed[-1]
        for c in tail_crumbs:
            if c not in prev_crumbs:
                prev_crumbs.append(c)
        packed[-1] = (prev_crumbs, f"{prev_text}\n\n{tail_text}")

    out: list[str] = []
    for chunk_crumbs, text in packed:
        if not text.strip():
            continue
        if chunk_crumbs:
            # Keep at most first + last breadcrumb if several small subsections packed together
            label = chunk_crumbs[0] if len(chunk_crumbs) == 1 else f"{chunk_crumbs[0]} … {chunk_crumbs[-1]}"
            header = f"{title}\n[Section: {label}]"
        else:
            header = title
        out.append(f"{header}\n\n{text}")
    return out

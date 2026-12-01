"""Distribute one canonical bootstrap instruction to every host's rule file.

Each AI coding host auto-loads a different file: one reads ``AGENTS.md``,
another a file under its own dot-directory, another something else entirely.
The instruction itself is identical in all of them, so it should be written once
and generated everywhere.

This module knows about **no specific IDE**. A target is a path plus optional
front matter; the path is the entire host binding. Supporting an editor that
does not exist yet is a one-line manifest entry, not a code change and not an
upstream release.

Manifest (JSON), conventionally ``.agentloom/hostrules.json``::

    {
      "source": "agents/AGENT_BOOTSTRAP.md",
      "targets": [
        {"path": "AGENTS.md"},
        {"path": ".some-editor/rules/agentloom-session.md",
         "front_matter": {"alwaysApply": true, "description": "..."}},
        {"path": ".some-editor/rules/01-prompt.md",
         "source": "docs/prompt.md", "section": "PROMPT",
         "heading": "# 01 — Builder Agent System Prompt"}
      ]
    }

Per target:

* ``source`` overrides the manifest's source for that target.
* ``section`` projects only the text between ``<!-- BEGIN-<name> -->`` and
  ``<!-- END-<name> -->`` (stripped), and the header records ``section-sha1``,
  the first 10 hex digits of its SHA-1 (the same id AgentLoom's
  ``load_system_prompt`` reports as ``prompt_version``).
* ``heading`` is written as the file's first line, after any front matter.

Relative Markdown links are **rebased**: a link is resolved from the source's
folder and rewritten relative to the target's, so ``[x](CHECKLIST.md)`` in
``agents/BOOTSTRAP.md`` becomes ``[x](agents/CHECKLIST.md)`` in ``AGENTS.md``.
URLs, in-page anchors and root-absolute links are left alone. Set
``"rebase_links": false`` in the manifest to copy links verbatim.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

__all__ = [
    "Manifest",
    "Target",
    "TargetStatus",
    "load_manifest",
    "render",
    "status",
    "sync",
]

GENERATED_MARKER = "agentloom-hostrules"
DEFAULT_MANIFEST = Path(".agentloom") / "hostrules.json"
_LINK = re.compile(r"(\]\()([^)\s]+)(\))")


@dataclass(frozen=True)
class Target:
    path: str
    front_matter: Optional[dict[str, Any]] = None
    note: Optional[str] = None
    source: Optional[str] = None
    section: Optional[str] = None
    heading: Optional[str] = None


@dataclass(frozen=True)
class Manifest:
    root: Path
    source: str
    targets: tuple[Target, ...]
    rebase_links: bool = True

    @property
    def source_path(self) -> Path:
        return self.root / self.source

    def source_for(self, target: Target) -> str:
        return target.source or self.source


@dataclass(frozen=True)
class TargetStatus:
    target: Target
    exists: bool
    current: bool

    @property
    def state(self) -> str:
        if not self.exists:
            return "missing"
        return "ok" if self.current else "stale"


def load_manifest(path: Path, root: Optional[Path] = None) -> Manifest:
    data = json.loads(path.read_text(encoding="utf-8"))
    source = data.get("source")
    if not source:
        raise ValueError(f"{path}: manifest requires a 'source' path")

    raw_targets = data.get("targets") or []
    if not raw_targets:
        raise ValueError(f"{path}: manifest lists no targets")

    targets = []
    for entry in raw_targets:
        if not entry.get("path"):
            raise ValueError(f"{path}: every target requires a 'path'")
        targets.append(
            Target(
                path=entry["path"],
                front_matter=entry.get("front_matter"),
                note=entry.get("note"),
                source=entry.get("source"),
                section=entry.get("section"),
                heading=entry.get("heading"),
            )
        )

    manifest_root = root or path.parent.parent
    manifest = Manifest(
        root=manifest_root,
        source=source,
        targets=tuple(targets),
        rebase_links=bool(data.get("rebase_links", True)),
    )
    for src in {source, *(t.source for t in targets if t.source)}:
        if not (manifest_root / src).is_file():
            raise FileNotFoundError(f"source not found: {manifest_root / src}")
    return manifest


def _source_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _format_front_matter(values: dict[str, Any]) -> list[str]:
    """Emit flat YAML front matter.

    Deliberately minimal: host rule files use scalar keys, and depending on a
    YAML library for that would be a heavier contract than the format needs.
    """
    lines = ["---"]
    for key, value in values.items():
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, (int, float)):
            rendered = str(value)
        elif isinstance(value, list):
            rendered = "[" + ", ".join(json.dumps(str(v)) for v in value) + "]"
        else:
            rendered = json.dumps(str(value))
        lines.append(f"{key}: {rendered}")
    lines.append("---")
    return lines


def extract_section(text: str, name: str, where: str = "source") -> str:
    """The text between ``<!-- BEGIN-<name> -->`` and ``<!-- END-<name> -->``, stripped."""
    begin, end = f"<!-- BEGIN-{name} -->", f"<!-- END-{name} -->"
    if begin not in text or end not in text.split(begin, 1)[1]:
        raise ValueError(f"{where}: section {name!r} needs {begin} ... {end}")
    return text.split(begin, 1)[1].split(end, 1)[0].strip()


def section_id(body: str) -> str:
    """First 10 hex digits of the section's SHA-1 (AgentLoom's ``prompt_version``)."""
    return hashlib.sha1(body.encode("utf-8")).hexdigest()[:10]


def rebase_links(text: str, source: str, target: str) -> str:
    """Rewrite relative Markdown links so they still resolve from the target's folder."""
    source_dir = posixpath.dirname(source.replace("\\", "/"))
    target_dir = posixpath.dirname(target.replace("\\", "/"))
    if source_dir == target_dir:
        return text

    def fix(match: re.Match) -> str:
        link = match.group(2)
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", link) or link.startswith(("#", "/", "<")):
            return match.group(0)
        path, sep, anchor = link.partition("#")
        if not path:
            return match.group(0)
        resolved = posixpath.normpath(posixpath.join(source_dir, path))
        if resolved.startswith("../"):
            return match.group(0)  # points outside the repository; leave it as written
        rebased = posixpath.relpath(resolved, target_dir or ".")
        return f"{match.group(1)}{rebased}{sep}{anchor}{match.group(3)}"

    return _LINK.sub(fix, text)


def render(manifest: Manifest, target: Target) -> str:
    """Render the file content for one target."""
    source = manifest.source_for(target)
    source_text = (manifest.root / source).read_text(encoding="utf-8")
    digest = _source_digest(source_text)
    body = source_text.strip()
    origin = source
    stamp = f"source-sha256: {digest}"
    if target.section:
        body = extract_section(source_text, target.section, source)
        origin = f"{source} (section {target.section})"
        stamp += f" section-sha1: {section_id(body)}"
    if manifest.rebase_links:
        body = rebase_links(body, source, target.path)

    parts: list[str] = []
    if target.front_matter:
        parts.extend(_format_front_matter(target.front_matter))
        parts.append("")
    if target.heading:
        parts.append(target.heading)
        parts.append("")
    parts.append(f"<!-- Generated by {GENERATED_MARKER} from {origin}. -->")
    parts.append(f"<!-- Edit that file, then re-run sync. {stamp} -->")
    parts.append("")
    parts.append(body)
    parts.append("")
    return "\n".join(parts)


def status(manifest: Manifest) -> list[TargetStatus]:
    results = []
    for target in manifest.targets:
        path = manifest.root / target.path
        if not path.is_file():
            results.append(TargetStatus(target, exists=False, current=False))
            continue
        current = path.read_text(encoding="utf-8") == render(manifest, target)
        results.append(TargetStatus(target, exists=True, current=current))
    return results


def sync(manifest: Manifest) -> list[tuple[Target, str]]:
    """Write every out-of-date target. Returns (target, action) pairs."""
    actions = []
    for entry in status(manifest):
        path = manifest.root / entry.target.path
        if entry.current:
            actions.append((entry.target, "unchanged"))
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render(manifest, entry.target), encoding="utf-8")
        actions.append((entry.target, "created" if not entry.exists else "updated"))
    return actions

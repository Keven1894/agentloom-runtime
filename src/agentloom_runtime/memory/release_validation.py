"""Source and row validation for a release candidate, before any live writes."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class CandidateError(ValueError):
    """A release candidate is incomplete or contains unapproved data."""


def release_digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def checked_release_vector(vector: object, dimensions: int) -> list[float]:
    if not isinstance(vector, list) or len(vector) != dimensions:
        raise CandidateError("Release vector has the wrong dimension")
    try:
        if all(type(item) in (int, float) and math.isfinite(item) for item in vector):
            return [float(item) for item in vector]
    except OverflowError:
        pass
    raise CandidateError("Release vector must contain finite numbers")


@dataclass(frozen=True)
class CandidateSources:
    root: Path
    approved_paths: frozenset[str]

    def require(self, relative_path: str) -> Path:
        name = PurePosixPath(relative_path.replace("\\", "/"))
        if name.is_absolute() or ".." in name.parts or name.as_posix() not in self.approved_paths:
            raise CandidateError(f"Source is not approved: {relative_path}")
        path = self.root.resolve() / name
        if not path.is_file() or path.resolve() != path:
            raise CandidateError(f"Approved source is missing or indirect: {name}")
        return path


def validate_candidate_ids(
    ids: Iterable[str],
    *,
    previous_ids: Collection[str],
    approved_deletions: Collection[str],
    layer: str,
) -> None:
    seen: set[str] = set()
    for row_id in ids:
        if row_id in seen:
            raise CandidateError(f"Duplicate {layer} ID: {row_id}")
        seen.add(row_id)
    if not seen:
        raise CandidateError(f"Empty {layer} candidate")
    deleted = set(previous_ids) - seen - set(approved_deletions)
    if deleted:
        raise CandidateError(f"Unapproved {layer} deletions: {', '.join(sorted(deleted))}")

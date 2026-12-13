"""Versioned Owner storage. Install the opt-in ``owner`` schema before using it."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any

from agentloom_runtime.db import dialect
from agentloom_runtime.kg.store_owner import check_owner
from agentloom_runtime.memory.embedding_sync import valid_vector
from agentloom_runtime.memory.release_preview import LAYERS, ReleaseCandidate
from agentloom_runtime.memory.release_validation import CandidateError, release_digest

_VISIBLE = (
    "v.rejected_reason IS NULL AND NOT EXISTS ("
    "SELECT 1 FROM owner_release_revocations AS blocked "
    "WHERE blocked.instance_id = v.instance_id AND blocked.permission_scope = v.permission_scope)"
)


class ReleaseConflict(CandidateError):
    """The source ref or publish state changed while a candidate was being built."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


class LegacyCoverageError(CandidateError):
    """The first release would hide part of the existing Owner catalog."""

    def __init__(self, knowledge: int, plans: int):
        super().__init__(f"First Owner release would omit {knowledge} legacy knowledge entries "
                         f"and {plans} legacy plan documents")
        self.knowledge = knowledge
        self.plans = plans


@dataclass(frozen=True)
class ReleaseState:
    instance_id: str
    active_release: str | None = None
    previous_release: str | None = None
    generation: int = 0
    last_checked_commit: str | None = None


@dataclass
class ReleaseRow:
    layer: str
    row_id: str
    payload: dict[str, Any]
    embedding: list[float] | None = None


@dataclass(frozen=True)
class ReleaseRead:
    store: ReleaseStore
    state: ReleaseState

    def rows(self, layer: str) -> list[ReleaseRow]:
        """Read the pinned release, checking current revocations on every query."""
        return self.store._visible_rows(self.state, layer)

    def manifest(self) -> dict[str, Any] | None:
        return self.store._visible_manifest(self.state)


def _state(conn: Any, instance: str, *, lock: bool = False) -> ReleaseState:
    suffix = " FOR UPDATE" if lock and dialect.of(conn) == dialect.MYSQL else ""
    row = conn.execute(
        "SELECT active_release, previous_release, generation, last_checked_commit "
        "FROM owner_release_state WHERE instance_id = ?" + suffix,
        [instance],
    ).fetchone()
    return ReleaseState(instance, *row) if row is not None else ReleaseState(instance)


def _read_rows(rows: Any) -> list[ReleaseRow]:
    return [
        ReleaseRow(
            row["layer"], row["row_id"], json.loads(row["payload_json"]),
            json.loads(row["embedding_json"]) if row["embedding_json"] is not None else None,
        )
        for row in rows
    ]


def _same_embedding(actual: list[float] | None, expected: list[float] | None) -> bool:
    if expected is None:
        return actual is None
    if not valid_vector(actual, len(expected)):
        return False
    # MySQL JSON can round a finite double by one ULP while serializing it.
    return all(abs(left - right) <= 2 * max(math.ulp(left), math.ulp(right))
               for left, right in zip(actual, expected))


def _readback_matches(stored: list[ReleaseRow], expected: dict[tuple[str, str], ReleaseRow]) -> bool:
    observed = {(row.layer, row.row_id): row for row in stored}
    return observed.keys() == expected.keys() and all(
        observed[key].payload == row.payload and _same_embedding(observed[key].embedding, row.embedding)
        for key, row in expected.items()
    )


def _require_legacy_coverage(conn: Any, candidate: ReleaseCandidate) -> None:
    """Check legacy entities, allowing chunk boundaries to change in the first release."""
    if not check_owner(conn, candidate.manifest["source"]["instance"]).ok:
        raise CandidateError("The legacy knowledge catalog belongs to another instance")
    catalogs = (
        ("knowledge", "knowledge_embeddings", "node_id"),
        ("plans", "plan_embeddings", "path"),
    )
    missing: dict[str, int] = {}
    for layer, table, key in catalogs:
        missing[layer] = 0
        if not dialect.table_exists(conn, table):
            continue
        incoming = candidate.chunks[layer]
        covered = {(key, getattr(chunk, key)) for chunk in incoming}
        covered.update(("id", chunk.id) for chunk in incoming)
        approved = candidate.approved_deletions[layer]
        legacy = {
            (key, row[key]) if row[key] else ("id", row["id"])
            for row in conn.execute(f"SELECT id, {key} FROM {table}").fetchall()
            if row["id"] not in approved
        }
        missing[layer] = len(legacy - covered)
    if missing["knowledge"] or missing["plans"]:
        raise LegacyCoverageError(missing["knowledge"], missing["plans"])


def _candidate_rows(
    candidate: ReleaseCandidate, vectors: Mapping[str, Mapping[str, str]],
) -> dict[tuple[str, str], ReleaseRow]:
    manifest = candidate.manifest
    result = {}
    for layer in LAYERS:
        trusted = {row["id"]: row["sha256"] for row in manifest["rows"][layer]}
        embedded = vectors.get(layer, {})
        observed = {chunk.id: chunk.content_hash for chunk in candidate.chunks[layer]}
        if not trusted or observed != trusted or embedded.keys() != trusted.keys():
            raise CandidateError(f"Candidate {layer} rows or vectors differ from the manifest")
        for chunk in candidate.chunks[layer]:
            vector = json.loads(embedded[chunk.id])
            if not valid_vector(vector, manifest["dimensions"]):
                raise CandidateError(f"Invalid staged vector in {layer}")
            payload = asdict(chunk)
            payload.pop("updated_at", None)
            if layer == "plans":
                payload["embedded"] = True
            result[layer, chunk.id] = ReleaseRow(layer, chunk.id, payload, vector)
    if release_digest(candidate.graphs) != manifest["graph_fingerprint"]:
        raise CandidateError("Candidate graph differs from the manifest")
    registry = [[plan.id, plan.path, plan.content_hash, plan.chunk_total] for plan in candidate.plans]
    if release_digest(registry) != manifest["registry_fingerprint"]:
        raise CandidateError("Candidate registry differs from the manifest")
    for row_id, graph in candidate.graphs.items():
        result["graph", row_id] = ReleaseRow("graph", row_id, graph)
    for plan in candidate.plans:
        payload = plan.registry_row("embedded")
        payload.pop("updated_at", None)
        result["registry", plan.id] = ReleaseRow("registry", plan.id, payload)
    if any(len(row_id) > 255 for _, row_id in result):
        raise CandidateError("A release row ID exceeds the storage limit")
    return result


class ReleaseStore:
    """One writer per instance. Each method opens and owns its database connection."""

    def __init__(self, connect: Callable[[], Any]):
        self._connect = connect

    @contextmanager
    def _write(self) -> Iterator[Any]:
        with self._connect() as conn:
            if dialect.of(conn) == dialect.SQLITE:
                conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def state(self, instance: str) -> ReleaseState:
        with self._connect() as conn:
            return _state(conn, instance)

    def pin(self, instance: str) -> ReleaseRead:
        return ReleaseRead(self, self.state(instance))

    def require_first_release_coverage(self, candidate: ReleaseCandidate) -> None:
        """Refuse an incomplete first release before any embedding calls."""
        with self._connect() as conn:
            if _state(conn, candidate.manifest["source"]["instance"]).active_release is None:
                _require_legacy_coverage(conn, candidate)

    def legacy_plan_vectors(self, candidate: ReleaseCandidate, *, reviewed_scope: str) -> dict[str, str]:
        """Read exact, model-labelled plan vectors in the reviewed Owner scope."""
        manifest = candidate.manifest
        if reviewed_scope != manifest["permission_fingerprint"]:
            raise CandidateError("Legacy plan reuse approval names a different permission scope")
        instance = manifest["source"]["instance"]
        requested = {chunk.id: chunk for chunk in candidate.chunks["plans"]}
        verified: dict[str, str] = {}
        with self._connect() as conn:
            if _state(conn, instance).active_release is not None:
                return verified
            if check_owner(conn, instance).marker != instance:
                raise CandidateError("Legacy plan reuse requires the same confirmed Owner instance")
            if not dialect.table_exists(conn, "plan_embeddings"):
                return verified
            ids = sorted(requested)
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                marks = ",".join("?" for _ in batch)
                rows = conn.execute(
                    "SELECT id, path, content, content_hash, embedding, embedding_model "
                    f"FROM plan_embeddings WHERE id IN ({marks}) AND embedding_model = ?",
                    [*batch, manifest["model"]],
                ).fetchall()
                for row in rows:
                    chunk = requested.get(row["id"])
                    content = row["content"]
                    if (chunk is None or chunk.path != row["path"] or not isinstance(content, str)
                            or row["embedding_model"] != manifest["model"]
                            or chunk.content_hash != row["content_hash"]
                            or chunk.content_hash != hashlib.sha256(content.encode("utf-8")).hexdigest()):
                        continue
                    try:
                        vector = json.loads(row["embedding"])
                    except (TypeError, ValueError):
                        continue
                    if valid_vector(vector, manifest["dimensions"]):
                        verified[chunk.id] = json.dumps(vector)
        return verified

    def require_scope(self, instance: str, permission_scope: str) -> None:
        """Refuse revoked material before sending candidate text to a provider."""
        with self._connect() as conn:
            if conn.execute(
                "SELECT 1 FROM owner_release_revocations WHERE instance_id = ? AND permission_scope = ?",
                [instance, permission_scope],
            ).fetchone():
                raise CandidateError("Candidate permission scope was revoked")

    def _visible_manifest(self, state: ReleaseState) -> dict[str, Any] | None:
        if state.active_release is None:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT v.manifest_json FROM owner_releases AS v "
                "WHERE v.instance_id = ? AND v.release_id = ? AND " + _VISIBLE,
                [state.instance_id, state.active_release],
            ).fetchone()
        return json.loads(row["manifest_json"]) if row is not None else None

    def _visible_rows(self, state: ReleaseState, layer: str) -> list[ReleaseRow]:
        if state.active_release is None:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT r.layer, r.row_id, r.payload_json, r.embedding_json "
                "FROM owner_release_rows AS r "
                "JOIN owner_releases AS v "
                "ON v.instance_id = r.instance_id AND v.release_id = r.release_id "
                "WHERE r.instance_id = ? AND r.release_id = ? AND r.layer = ? AND " + _VISIBLE + " ORDER BY r.row_id",
                [state.instance_id, state.active_release, layer],
            ).fetchall()
        return _read_rows(rows)

    def _advance(
        self, conn: Any, current: ReleaseState, active: str | None, previous: str | None, commit: str | None,
    ) -> ReleaseState:
        result = conn.execute(
            "UPDATE owner_release_state SET active_release = ?, previous_release = ?, "
            "generation = generation + 1, last_checked_commit = ? "
            "WHERE instance_id = ? AND generation = ?",
            [active, previous, commit, current.instance_id, current.generation],
        )
        if result.rowcount != 1:
            raise ReleaseConflict("Owner release changed during activation")
        return ReleaseState(current.instance_id, active, previous, current.generation + 1, commit)

    def _stage(
        self, conn: Any, instance: str, release: str, manifest: dict[str, Any],
        candidate_rows: dict[tuple[str, str], ReleaseRow],
    ) -> None:
        existing = conn.execute(
            "SELECT rejected_reason FROM owner_releases WHERE instance_id = ? AND release_id = ?",
            [instance, release],
        ).fetchone()
        if existing is not None:
            if existing["rejected_reason"]:
                raise CandidateError("This Owner release is quarantined")
            return
        conn.execute(
            "INSERT INTO owner_releases (instance_id, release_id, permission_scope, manifest_json) VALUES (?, ?, ?, ?)",
            [instance, release, manifest["permission_fingerprint"], json.dumps(manifest)],
        )
        conn.executemany(
            "INSERT INTO owner_release_rows "
            "(instance_id, release_id, layer, row_id, payload_json, embedding_json) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (instance, release, row.layer, row.row_id, json.dumps(row.payload),
                 json.dumps(row.embedding) if row.embedding is not None else None)
                for row in candidate_rows.values()
            ],
        )

    def _reject(self, conn: Any, instance: str, release: str) -> None:
        conn.execute(
            "UPDATE owner_releases SET rejected_reason = ? WHERE instance_id = ? AND release_id = ?",
            ["readback_failed", instance, release],
        )

    def _check_publish_state(
        self, conn: Any, *, expected: ReleaseState, source: str, permission_scope: str, release: str, commit: str,
    ) -> ReleaseState:
        instance = expected.instance_id
        current = _state(conn, instance, lock=True)
        actual_source = conn.execute(
            "SELECT source_fingerprint FROM owner_release_state WHERE instance_id = ?", [instance],
        ).fetchone()
        if actual_source["source_fingerprint"] != source:
            raise ReleaseConflict("Candidate source differs from the registered Owner source", retryable=False)
        suffix = " FOR UPDATE" if dialect.of(conn) == dialect.MYSQL else ""
        if conn.execute(
            "SELECT 1 FROM owner_release_revocations WHERE instance_id = ? AND permission_scope = ?" + suffix,
            [instance, permission_scope],
        ).fetchone():
            raise CandidateError("Candidate permission scope was revoked")
        duplicate = current.active_release == release and current.last_checked_commit == commit
        if expected != current and not duplicate:
            raise ReleaseConflict("Owner release changed while the candidate was built")
        return current

    def publish(
        self,
        candidate: ReleaseCandidate,
        vectors: Mapping[str, Mapping[str, str]],
        *,
        expected: ReleaseState,
        trusted_head: Callable[[], str],
        is_ancestor: Callable[[str, str], bool],
    ) -> ReleaseState:
        """Verify an immutable staged release, then recheck the trusted source before activation."""
        manifest = candidate.manifest
        instance = manifest["source"]["instance"]
        if not isinstance(instance, str) or not 0 < len(instance) <= 64 or instance != expected.instance_id:
            raise CandidateError("Candidate instance does not match the publish state")
        commit = manifest["commit"]
        source = release_digest(manifest["source"])
        permission_scope = manifest["permission_fingerprint"]
        release = release_digest({key: value for key, value in manifest.items() if key != "commit"})
        rows = _candidate_rows(candidate, vectors)
        prior_commit = expected.last_checked_commit
        if prior_commit and prior_commit != commit and not is_ancestor(prior_commit, commit):
            raise ReleaseConflict("Source history diverged from the last checked commit", retryable=False)
        if trusted_head() != commit:
            raise ReleaseConflict("Candidate commit is no longer the trusted branch head")

        check = {
            "expected": expected, "source": source, "permission_scope": permission_scope,
            "release": release, "commit": commit,
        }
        with self._write() as conn:
            insert_state = dialect.upsert(
                dialect.of(conn), ["instance_id"], {"source_fingerprint": "owner_release_state.source_fingerprint"},
            )
            conn.execute(
                "INSERT INTO owner_release_state (instance_id, source_fingerprint) VALUES (?, ?) " + insert_state,
                [instance, source],
            )
            current = self._check_publish_state(conn, **check)
            if current.active_release is None:
                _require_legacy_coverage(conn, candidate)
            self._stage(conn, instance, release, manifest, rows)
            raw_rows = conn.execute(
                "SELECT layer, row_id, payload_json, embedding_json FROM owner_release_rows "
                "WHERE instance_id = ? AND release_id = ?",
                [instance, release],
            ).fetchall()
            try:
                stored = _read_rows(raw_rows)
            except ValueError:
                stored = []
            matches = _readback_matches(stored, rows)
            if not matches:
                self._reject(conn, instance, release)
                if current.active_release == release:
                    self._advance(conn, current, current.previous_release, None, current.last_checked_commit)
        if not matches:
            raise CandidateError("Owner release readback failed")

        if trusted_head() != commit:
            raise ReleaseConflict("Candidate commit is no longer the trusted branch head")
        with self._write() as conn:
            current = self._check_publish_state(conn, **check)
            if current.active_release is None:
                _require_legacy_coverage(conn, candidate)
            quarantined = conn.execute(
                "SELECT rejected_reason FROM owner_releases WHERE instance_id = ? AND release_id = ?",
                [instance, release],
            ).fetchone()
            if quarantined["rejected_reason"]:
                raise CandidateError("This Owner release is quarantined")
            already_active = current.active_release == release
            if already_active and current.last_checked_commit == commit:
                return current
            previous = current.previous_release if already_active else current.active_release
            return self._advance(conn, current, release, previous, commit)

    def rollback(self, failed: ReleaseState) -> ReleaseState:
        """Quarantine a failed activation and restore its predecessor if still current."""
        with self._write() as conn:
            current = _state(conn, failed.instance_id, lock=True)
            if failed != current or current.active_release is None:
                raise ReleaseConflict("Failed Owner release is no longer current")
            self._reject(conn, current.instance_id, current.active_release)
            return self._advance(conn, current, current.previous_release, None, current.last_checked_commit)

    def revoke_scope(self, instance: str, permission_scope: str) -> None:
        """Revoke a permission fingerprint independently of the active version."""
        with self._write() as conn:
            upsert = dialect.upsert(dialect.of(conn), ["instance_id", "permission_scope"],
                                    {"permission_scope": "owner_release_revocations.permission_scope"})
            conn.execute(
                "INSERT INTO owner_release_revocations (instance_id, permission_scope) VALUES (?, ?) " + upsert,
                [instance, permission_scope],
            )

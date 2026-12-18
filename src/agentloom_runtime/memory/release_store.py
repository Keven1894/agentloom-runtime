"""Stage and activate one reviewed catalog with a versioned, scoped pointer."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
from typing import Any

from agentloom_runtime.db import dialect
from agentloom_runtime.kg.store_owner import check_owner
from agentloom_runtime.memory.release_preview import LAYERS, SHA256, ReleaseCandidate
from agentloom_runtime.memory.release_validation import (
    CandidateError, checked_release_vector, release_digest, validate_candidate_ids,
)

_VISIBLE = (
    "v.rejected_reason IS NULL AND NOT EXISTS ("
    "SELECT 1 FROM owner_release_revocations AS r "
    "WHERE r.instance_id = v.instance_id AND r.permission_scope = v.permission_scope)"
)


class ReleaseConflict(CandidateError):
    """A candidate no longer matches the trusted source or release state.

    ``retryable`` is False when another attempt cannot succeed without a person: the trusted
    history diverged, the registered source identity differs, or the permission scope was revoked.
    A moved head or a concurrent publisher is retryable.
    """

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class ReleaseState:
    instance_id: str
    active_release: str | None = None
    previous_release: str | None = None
    generation: int = 0
    last_checked_commit: str | None = None


@dataclass(frozen=True)
class ReleaseRow:
    layer: str
    row_id: str
    payload: dict[str, Any]
    embedding: list[float] | None = None


@dataclass(frozen=True)
class ReleaseRead:
    store: ReleaseStore
    state: ReleaseState

    def manifest(self) -> dict[str, Any] | None:
        """Read the pinned manifest subject to current revocations."""
        return self.store._visible_manifest(self.state.instance_id, self.state.active_release)

    def rows(self, layer: str) -> list[ReleaseRow]:
        return self.store._visible_rows(self.state, layer)


def _candidate_rows(
    candidate: ReleaseCandidate, vectors: Mapping[str, Mapping[str, list[float]]] | None,
) -> dict[tuple[str, str], ReleaseRow]:
    manifest = candidate.manifest
    result = {}
    if vectors is not None and set(vectors) != set(LAYERS):
        raise CandidateError("Supplied vectors must cover both text layers")
    for layer in LAYERS:
        expected = {row["id"]: (row["path"], row["sha256"]) for row in manifest["rows"][layer]}
        supplied = vectors[layer] if vectors is not None else {}
        if not expected or (vectors is not None and supplied.keys() != expected.keys()):
            raise CandidateError(f"Release {layer} inventory is incomplete")
        for chunk in candidate.chunks[layer]:
            path = chunk.path if layer == "plans" else chunk.md_path or chunk.source_file
            key = (layer, chunk.id)
            if key in result or expected.get(chunk.id) != (path, chunk.content_hash):
                raise CandidateError(f"Release {layer} rows do not match the manifest")
            vector = checked_release_vector(supplied[chunk.id], manifest["dimensions"]) if vectors is not None else None
            payload = asdict(chunk)
            payload.pop("updated_at", None)
            if layer == "plans":
                payload["embedded"] = vector is not None
            result[key] = ReleaseRow(layer, chunk.id, payload, vector)
        if len(candidate.chunks[layer]) != len(expected):
            raise CandidateError(f"Release {layer} inventory is incomplete")
    graphs = deepcopy(candidate.graphs)
    if release_digest(graphs) != manifest["graph_fingerprint"]:
        raise CandidateError("Release graph does not match the manifest")
    registry = [[plan.id, plan.path, plan.content_hash, plan.chunk_total] for plan in candidate.documents]
    if release_digest(registry) != manifest["registry_fingerprint"]:
        raise CandidateError("Release registry does not match the manifest")
    for path, graph in graphs.items():
        result["graph", path] = ReleaseRow("graph", path, graph)
    for plan in candidate.documents:
        payload = plan.registry_row("embedded" if vectors is not None else "disabled")
        payload.pop("updated_at", None)
        result["registry", plan.id] = ReleaseRow("registry", plan.id, payload)
    if any(len(row_id) > 255 for _, row_id in result):
        raise CandidateError("Release row ID exceeds the storage limit")
    return result


def _decode_row(row: Any) -> ReleaseRow:
    return ReleaseRow(row["layer"], row["row_id"], json.loads(row["payload_json"]),
                      json.loads(row["embedding_json"]) if row["embedding_json"] is not None else None)


def _same_embedding(actual: list[float] | None, expected: list[float] | None) -> bool:
    if expected is None:
        return actual is None
    try:
        actual = checked_release_vector(actual, len(expected))
    except CandidateError:
        return False
    # MySQL JSON can round a finite double when it serializes it.
    return all(abs(left - right) <= 2 * max(math.ulp(left), math.ulp(right))
               for left, right in zip(actual, expected))


def _snapshot(conn: Any, instance: str, *, lock: bool = False) -> tuple[ReleaseState, str | None]:
    suffix = " FOR UPDATE" if lock and dialect.of(conn) == dialect.MYSQL else ""
    row = conn.execute(
        "SELECT active_release, previous_release, generation, last_checked_commit, source_fingerprint "
        "FROM owner_release_state WHERE instance_id = ?" + suffix, [instance],
    ).fetchone()
    if row is None:
        return ReleaseState(instance), None
    return ReleaseState(instance, row["active_release"], row["previous_release"],
                        row["generation"], row["last_checked_commit"]), row["source_fingerprint"]


def _scope_allowed(conn: Any, instance: str, scope: str) -> bool:
    suffix = " FOR UPDATE" if dialect.of(conn) == dialect.MYSQL else ""
    return conn.execute(
        "SELECT 1 FROM owner_release_revocations WHERE instance_id = ? AND permission_scope = ?" + suffix,
        [instance, scope],
    ).fetchone() is None


def _check_coverage(conn: Any, state: ReleaseState, candidate: ReleaseCandidate) -> None:
    if state.active_release is not None:
        row = conn.execute("SELECT manifest_json FROM owner_releases WHERE instance_id = ? AND release_id = ?",
                           [state.instance_id, state.active_release]).fetchone()
        previous = json.loads(row["manifest_json"])
        for layer in LAYERS:
            validate_candidate_ids((chunk.id for chunk in candidate.chunks[layer]),
                                   previous_ids={item["id"] for item in previous["rows"][layer]},
                                   approved_deletions=candidate.approved_deletions[layer], layer=layer)
        return
    if not check_owner(conn, state.instance_id).ok:
        raise CandidateError("The legacy knowledge catalog belongs to another instance")
    for layer, table, key in (("knowledge", "knowledge_embeddings", "node_id"),
                              ("plans", "plan_embeddings", "path")):
        if not dialect.table_exists(conn, table):
            continue
        incoming = candidate.chunks[layer]
        ids = {chunk.id for chunk in incoming} | set(candidate.approved_deletions[layer])
        entities = {getattr(chunk, key) for chunk in incoming}
        for row in conn.execute(f"SELECT id, {key} FROM {table}").fetchall():
            if row["id"] not in ids and row[key] not in entities:
                raise CandidateError(f"First release would omit legacy {layer} entries")


class ReleaseStore:
    """Release storage for a trusted application, with no implicit provider calls."""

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
            return _snapshot(conn, instance)[0]

    def pin(self, instance: str) -> ReleaseRead:
        return ReleaseRead(self, self.state(instance))

    def require_publishable(self, candidate: ReleaseCandidate, expected: ReleaseState) -> None:
        """Check source, permission, generation and coverage before provider work."""
        manifest = candidate.manifest
        instance = manifest["source"]["instance"]
        _validate_instance(instance)
        with self._connect() as conn:
            current, source = _snapshot(conn, instance)
            if source not in (None, release_digest(manifest["source"])):
                raise ReleaseConflict("Release source identity differs from the registered source", retryable=False)
            if current != expected:
                raise ReleaseConflict("Release state changed before vector preparation")
            if not _scope_allowed(conn, instance, manifest["permission_fingerprint"]):
                raise ReleaseConflict("Release permission was revoked", retryable=False)
            _check_coverage(conn, current, candidate)

    def _visible_manifest(self, instance: str, release: str | None) -> dict[str, Any] | None:
        if release is None:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT v.manifest_json FROM owner_releases AS v "
                               "WHERE v.instance_id = ? AND v.release_id = ? AND " + _VISIBLE,
                               [instance, release]).fetchone()
        return json.loads(row["manifest_json"]) if row else None

    def _visible_rows(self, state: ReleaseState, layer: str) -> list[ReleaseRow]:
        if state.active_release is None:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT p.layer, p.row_id, p.payload_json, p.embedding_json FROM owner_release_rows AS p "
                "JOIN owner_releases AS v ON v.instance_id = p.instance_id AND v.release_id = p.release_id "
                "WHERE p.instance_id = ? AND p.release_id = ? AND p.layer = ? AND " + _VISIBLE + " ORDER BY p.row_id",
                [state.instance_id, state.active_release, layer],
            ).fetchall()
        return [_decode_row(row) for row in rows]

    def _stage(self, conn: Any, instance: str, release: str, manifest: dict[str, Any],
               rows: Mapping[tuple[str, str], ReleaseRow]) -> None:
        if conn.execute("SELECT 1 FROM owner_releases WHERE instance_id = ? AND release_id = ?",
                        [instance, release]).fetchone() is not None:
            return
        conn.execute(
            "INSERT INTO owner_releases (instance_id, release_id, permission_scope, manifest_json) VALUES (?, ?, ?, ?)",
            [instance, release, manifest["permission_fingerprint"], json.dumps(manifest, allow_nan=False)],
        )
        conn.executemany(
            "INSERT INTO owner_release_rows (instance_id, release_id, layer, row_id, payload_json, embedding_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(instance, release, row.layer, row.row_id, json.dumps(row.payload, allow_nan=False),
              json.dumps(row.embedding) if row.embedding is not None else None) for row in rows.values()],
        )

    def _verify_staged(self, conn: Any, instance: str, release: str, manifest: dict[str, Any],
                       expected: Mapping[tuple[str, str], ReleaseRow]) -> None:
        header = conn.execute(
            "SELECT permission_scope, manifest_json, rejected_reason FROM owner_releases "
            "WHERE instance_id = ? AND release_id = ?", [instance, release],
        ).fetchone()
        if header is None or header["rejected_reason"] is not None:
            raise CandidateError("Staged release is missing or quarantined")
        observed_manifest = json.loads(header["manifest_json"])
        if (header["permission_scope"] != manifest["permission_fingerprint"]
                or _manifest_identity(observed_manifest) != _manifest_identity(manifest)):
            raise CandidateError("Staged release manifest failed readback")
        decoded = [_decode_row(row) for row in conn.execute(
            "SELECT layer, row_id, payload_json, embedding_json FROM owner_release_rows "
            "WHERE instance_id = ? AND release_id = ?", [instance, release],
        ).fetchall()]
        observed = {(row.layer, row.row_id): row for row in decoded}
        if observed.keys() != expected.keys() or any(
            observed[key].payload != wanted.payload or not _same_embedding(observed[key].embedding, wanted.embedding)
            for key, wanted in expected.items()
        ):
            raise CandidateError("Staged release rows failed readback")

    def _advance(self, conn: Any, current: ReleaseState, active: str | None,
                 previous: str | None, commit: str | None) -> ReleaseState:
        result = conn.execute(
            "UPDATE owner_release_state SET active_release = ?, previous_release = ?, generation = generation + 1, "
            "last_checked_commit = ? WHERE instance_id = ? AND generation = ?",
            [active, previous, commit, current.instance_id, current.generation],
        )
        if result.rowcount != 1:
            raise ReleaseConflict("Active release changed during the pointer update")
        return ReleaseState(current.instance_id, active, previous, current.generation + 1, commit)

    def publish(
        self, candidate: ReleaseCandidate, *, expected: ReleaseState,
        trusted_head: Callable[[Mapping[str, str]], str], is_ancestor: Callable[[str, str], bool],
        vectors: Mapping[str, Mapping[str, list[float]]] | None = None,
    ) -> ReleaseState:
        """Stage reviewed rows, then revalidate the source, scope and expected pointer."""
        manifest = deepcopy(candidate.manifest)
        source = manifest["source"]
        instance, commit = source["instance"], manifest["commit"]
        _validate_instance(instance)
        if instance != expected.instance_id:
            raise CandidateError("Candidate belongs to a different instance")
        scope = manifest["permission_fingerprint"]
        manifest["embedding_mode"] = "disabled" if vectors is None else "supplied"
        release = release_digest(_manifest_identity(manifest))
        source_fingerprint = release_digest(source)
        rows = _candidate_rows(candidate, vectors)
        if expected.last_checked_commit not in (None, commit) and not is_ancestor(expected.last_checked_commit, commit):
            raise ReleaseConflict("Trusted source diverged from the previous release", retryable=False)
        if trusted_head(dict(source)) != commit:
            raise ReleaseConflict("Candidate is no longer at the trusted head")

        def check(conn):
            current, registered = _snapshot(conn, instance, lock=True)
            if registered != source_fingerprint or not _scope_allowed(conn, instance, scope):
                raise ReleaseConflict("Source identity changed or release permission was revoked", retryable=False)
            duplicate = current.active_release == release and current.last_checked_commit == commit
            if current != expected and not duplicate:
                raise ReleaseConflict("Active release changed while staging the candidate")
            _check_coverage(conn, current, candidate)
            return current, duplicate

        with self._write() as conn:
            upsert = dialect.upsert(dialect.of(conn), ("instance_id",),
                                    {"source_fingerprint": "owner_release_state.source_fingerprint"})
            conn.execute("INSERT INTO owner_release_state (instance_id, source_fingerprint) VALUES (?, ?) " + upsert,
                         [instance, source_fingerprint])
            check(conn)
            self._stage(conn, instance, release, manifest, rows)
            self._verify_staged(conn, instance, release, manifest, rows)

        with self._write() as conn:
            current, duplicate = check(conn)
            self._verify_staged(conn, instance, release, manifest, rows)
            if trusted_head(dict(source)) != commit:
                raise ReleaseConflict("Trusted head changed before activation")
            if duplicate:
                return current
            previous = current.previous_release if current.active_release == release else current.active_release
            return self._advance(conn, current, release, previous, commit)

    def revoke_scope(self, instance: str, scope: str) -> None:
        """Make the scope invisible to current and previously pinned readers."""
        _validate_instance(instance)
        if not SHA256.fullmatch(scope):
            raise CandidateError("Expected a permission fingerprint")
        with self._write() as conn:
            upsert = dialect.upsert(dialect.of(conn), ("instance_id", "permission_scope"),
                                    {"permission_scope": "owner_release_revocations.permission_scope"})
            conn.execute("INSERT INTO owner_release_revocations (instance_id, permission_scope) VALUES (?, ?) "
                         + upsert, [instance, scope])

    def rollback(self, expected: ReleaseState) -> ReleaseState:
        """Reject the failed release and restore a predecessor only while authorized."""
        with self._write() as conn:
            current, _ = _snapshot(conn, expected.instance_id, lock=True)
            if current != expected or current.active_release is None:
                raise ReleaseConflict("The failed release is no longer current")
            previous = current.previous_release
            predecessor = conn.execute(
                "SELECT permission_scope, rejected_reason FROM owner_releases WHERE instance_id = ? AND release_id = ?",
                [current.instance_id, previous],
            ).fetchone() if previous is not None else None
            if (predecessor is None or predecessor["rejected_reason"] is not None
                    or not _scope_allowed(conn, current.instance_id, predecessor["permission_scope"])):
                previous = None
            conn.execute(
                "UPDATE owner_releases SET rejected_reason = ? WHERE instance_id = ? AND release_id = ?",
                ["rolled_back", current.instance_id, current.active_release],
            )
            return self._advance(conn, current, previous, None, current.last_checked_commit)


def _manifest_identity(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in manifest.items() if key != "commit"}


def _validate_instance(instance: str) -> None:
    if not isinstance(instance, str) or not instance.strip() or len(instance) > 64:
        raise CandidateError("A valid release instance ID is required")

"""Publish the latest reviewed catalog through one entry point for any trigger."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agentloom_runtime.memory.embedding_sync import BATCH_SIZE
from agentloom_runtime.memory.release_preview import (
    COMMIT_ID, LAYERS, VECTOR_IDENTITY, ReleaseCandidate, build_release_candidate, manifest_schema_version,
)
from agentloom_runtime.memory.release_store import ReleaseConflict, ReleaseRead, ReleaseState, ReleaseStore
from agentloom_runtime.memory.release_validation import CandidateError, checked_release_vector


@dataclass(frozen=True)
class TrustedGitHead:
    """Resolve an operator-configured remote branch without using checkout configuration."""

    repository: str
    branch: str
    remote_url: str

    def __call__(self, source: Mapping[str, str]) -> str:
        if (source["repository"], source["branch"]) != (self.repository, self.branch):
            raise CandidateError("The policy does not match the configured release source")
        if not self.branch or any(char.isspace() or ord(char) < 32 for char in self.branch):
            raise CandidateError("A single configured release branch is required")
        url = urlsplit(self.remote_url)
        if url.scheme not in ("https", "ssh", "file") or url.password is not None or url.query or url.fragment:
            raise CandidateError("Use a configured HTTPS, SSH or local file repository URL")
        if url.scheme == "https" and url.username is not None:
            raise CandidateError("Release source URLs must not contain credentials")
        if url.scheme == "file" and (url.netloc or not url.path.startswith("/")):
            raise CandidateError("File release sources must name an absolute local repository")
        ref = f"refs/heads/{self.branch}"
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
                   GIT_ALLOW_PROTOCOL=url.scheme)
        with tempfile.TemporaryDirectory(prefix="agentloom-release-ref-") as directory:
            env["GIT_CEILING_DIRECTORIES"] = str(Path(directory).resolve().parent)
            result = _run_git(Path(directory), env, "-c", "http.followRedirects=false", "ls-remote",
                              "--exit-code", "--refs", "--", self.remote_url, ref)
        sha, separator, matched = result.stdout.rstrip("\n").partition("\t")
        if result.returncode or not separator or matched != ref or not COMMIT_ID.fullmatch(sha):
            raise ReleaseConflict("The configured release ref could not be resolved")
        return sha


def _run_git(cwd: Path, env: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", "--no-replace-objects", *arguments], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReleaseConflict("Unable to verify the release source with Git") from exc


def _ancestor(repo: Path, before: str, after: str) -> bool:
    if not all(COMMIT_ID.fullmatch(commit) for commit in (before, after)):
        raise CandidateError("Release history requires full commit IDs")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    result = _run_git(repo, env, "merge-base", "--is-ancestor", before, after)
    if result.returncode not in (0, 1):
        raise ReleaseConflict("The local checkout cannot verify release ancestry")
    return result.returncode == 0


def _reusable_vectors(candidate: ReleaseCandidate, pinned: ReleaseRead,
                      previous: dict[str, Any] | None) -> dict[str, dict[str, list[float]]]:
    manifest = candidate.manifest
    reuse: dict[str, dict[str, list[float]]] = {layer: {} for layer in LAYERS}
    identity = ("source", *VECTOR_IDENTITY)
    if (previous is None or manifest_schema_version(previous) != manifest["schema_version"]
            or any(previous.get(field) != manifest[field] for field in identity)):
        return reuse
    for layer in LAYERS:
        inventory = {item["id"]: item for item in previous["rows"][layer]}
        incoming = {item["id"]: item for item in manifest["rows"][layer]}
        for row in pinned.rows(layer):
            item = incoming.get(row.row_id)
            if item is None or inventory.get(row.row_id) != item:
                continue
            content = row.payload.get("content")
            if not isinstance(content, str) or hashlib.sha256(content.encode()).hexdigest() != item["sha256"]:
                continue
            try:
                reuse[layer][row.row_id] = checked_release_vector(row.embedding, manifest["dimensions"])
            except CandidateError:
                continue
    return reuse


def publish_release(
    store: ReleaseStore, repo: Path, policy: dict[str, Any], *,
    trusted_head: Callable[[Mapping[str, str]], str],
    mode: str = "disabled",
    embed: Callable[..., list[list[float]]] | None = None,
    report: Callable[[dict[str, Any]], None] | None = None,
) -> ReleaseState:
    """Poll the trusted head, stage reviewed vectors, and activate the current candidate."""
    if mode not in ("disabled", "reuse-only", "scoped"):
        raise CandidateError("Unknown release embedding mode")
    source = {key: policy.get(key) for key in ("instance", "repository", "branch")}
    if any(not isinstance(value, str) or not value.strip() for value in source.values()):
        raise CandidateError("Release source identity is required")
    pinned = store.pin(source["instance"])
    commit = trusted_head(dict(source))
    if not isinstance(commit, str) or not COMMIT_ID.fullmatch(commit):
        raise ReleaseConflict("The trusted source did not return a full commit ID")
    previous_commit = pinned.state.last_checked_commit
    if previous_commit is not None and previous_commit != commit and not _ancestor(repo, previous_commit, commit):
        raise ReleaseConflict("Trusted source diverged from its previous release", retryable=False)
    previous = pinned.manifest()
    candidate = build_release_candidate(repo, commit, policy, previous)
    store.require_publishable(candidate, pinned.state)
    vectors = None if mode == "disabled" else _reusable_vectors(candidate, pinned, previous)
    missing = [] if vectors is None else [
        (layer, item, chunk)
        for layer in LAYERS
        for item, chunk in zip(candidate.manifest["rows"][layer],
                               sorted(candidate.chunks[layer], key=lambda row: row.id), strict=True)
        if item["id"] not in vectors[layer]
    ]
    blocked = sum(mode != "scoped" or item["path"] not in candidate.embedding_approved_paths
                  for _, item, _ in missing)
    if report is not None:
        report({"commit": commit, "content_fingerprint": candidate.summary["content_fingerprint"],
                "layers": candidate.summary["rows"], "embedding_mode": mode,
                "reused": sum(len(layer) for layer in vectors.values()) if vectors is not None else 0,
                "missing": len(missing), "blocked": blocked})
    if blocked or (missing and embed is None):
        raise CandidateError("The release has vectors without verified reuse or approved generation")
    if vectors is not None and embed is not None:
        for start in range(0, len(missing), BATCH_SIZE):
            batch = missing[start:start + BATCH_SIZE]
            if trusted_head(dict(source)) != commit:
                raise ReleaseConflict("Trusted head changed before embedding")
            store.require_publishable(candidate, pinned.state)
            generated = embed([chunk.content for _, _, chunk in batch], model=candidate.manifest["model"])
            if not isinstance(generated, list) or len(generated) != len(batch):
                raise CandidateError("Embedding provider returned an incomplete release batch")
            for (layer, item, _), vector in zip(batch, generated, strict=True):
                vectors[layer][item["id"]] = checked_release_vector(vector, candidate.manifest["dimensions"])
    return store.publish(candidate, expected=pinned.state, trusted_head=trusted_head,
                         is_ancestor=lambda before, after: _ancestor(repo, before, after), vectors=vectors)


def main(argv: list[str] | None = None) -> int:
    from agentloom_runtime.db import connect

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="local checkout containing the approved objects")
    parser.add_argument("--policy", type=Path, required=True, help="reviewed policy from outside the checkout")
    parser.add_argument("--remote-url", required=True, help="trusted remote repository")
    parser.add_argument("--embedding-mode", choices=("disabled", "reuse-only", "scoped"), default="disabled")
    args = parser.parse_args(argv)
    try:
        policy = json.loads(args.policy.read_text(encoding="utf-8"))
        if not isinstance(policy, dict):
            raise CandidateError("Release policy must be an object")
        if args.embedding_mode == "scoped":
            from agentloom_runtime.memory.embedding_provider import embed_texts
        else:
            embed_texts = None
        source = TrustedGitHead(policy.get("repository"), policy.get("branch"), args.remote_url)
        result = publish_release(ReleaseStore(connect), args.repo, policy, mode=args.embedding_mode,
                                 embed=embed_texts, trusted_head=source,
                                 report=lambda item: print(json.dumps(item), file=sys.stderr))
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"release": result.active_release, "generation": result.generation,
                      "commit": result.last_checked_commit}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

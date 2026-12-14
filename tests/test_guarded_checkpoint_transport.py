"""Exercise checkpoint negotiation, replay, and CLI/MCP over the real session service."""
from __future__ import annotations

import json
import os
import subprocess
import threading
from types import SimpleNamespace

import pytest

from agentloom_runtime.db import migrate
from agentloom_runtime.session import cli, mcp, store
from agentloom_runtime.session.codec import RemoteAuthError, RemoteError, RemoteUnavailable
from agentloom_runtime.session.remote import RemoteStore, Spool, checkpoint_event
from agentloom_runtime.session.service import Denied, SessionService, serve
from agentloom_runtime.session.tokens import MemoryAuditSink, MemoryTokenStore, SCOPE_ADMIN
from agentloom_runtime.session.vcs import collect_vcs_state

IDENTITY = {"agent_id": "writer", "operator_id": "operator", "workspace_key": "example.invalid/repo", "lane": "task"}


@pytest.fixture()
def deployed(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTLOOM_ENV_FILE", os.devnull)
    for name in ("DATABASE_URL", "AGENTLOOM_DATABASE_URL", "AGENTLOOM_SESSION_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTLOOM_DB_DRIVER", "sqlite")
    monkeypatch.setenv("AGENTLOOM_DB_PATH", str(tmp_path / "session.db"))
    monkeypatch.setenv("AGENTLOOM_SESSION_SPOOL", str(tmp_path / "spool"))
    migrate.apply_migrations("session")
    tokens = MemoryTokenStore()
    service = SessionService(tokens, MemoryAuditSink(), guarded_agents=frozenset({"writer"}))
    token, record = tokens.issue("writer", note="device:one")
    other, _ = tokens.issue("partner")
    admin, _ = tokens.issue("admin", scopes=frozenset({SCOPE_ADMIN}))
    session, _ = store.open_session(**IDENTITY)
    server = serve(service, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    remote = RemoteStore(f"http://127.0.0.1:{server.server_address[1]}", token)
    try:
        yield SimpleNamespace(remote=remote, service=service, session=session, tokens=tokens,
                              token_id=record.token_id, other=other, admin=admin, spool=Spool())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _entry(deployed, next_action, predecessor):
    return {"identity": IDENTITY, "destination": deployed.remote.destination,
            "target": {"session_id": deployed.session.session_id,
                       "workspace_key": IDENTITY["workspace_key"], "lane": IDENTITY["lane"]},
            "checkpoint": {"next_action": next_action, **checkpoint_event(predecessor)}}


def _cli_args(action, *extra):
    return [action, "--agent", "writer", "--operator", "operator",
            "--workspace", IDENTITY["workspace_key"], "--lane", IDENTITY["lane"], *extra]


def _configure(monkeypatch, remote):
    monkeypatch.setenv("AGENTLOOM_SESSION_URL", remote.url)
    monkeypatch.setenv("AGENTLOOM_SESSION_TOKEN", remote.token)


def test_opt_in_strict_policy_checks_target_even_for_admin_and_keeps_partner_compatible(deployed):
    remote, session_id = deployed.remote, deployed.session.session_id
    assert remote.require_checkpoint_events("writer")["required"] is True
    with pytest.raises(RemoteError, match="checkpoint_protocol_required"):
        remote.checkpoint(session_id, next_action="legacy write")
    admins = RemoteStore(remote.url, deployed.admin)
    with pytest.raises(RemoteError, match="checkpoint_protocol_required"):
        admins.checkpoint(session_id, next_action="legacy admin write")
    peer = RemoteStore(remote.url, deployed.other)
    assert peer.require_checkpoint_events("partner")["required"] is False
    peer_session, _ = peer.open_session("partner", "operator", "example.invalid/peer")
    assert peer.checkpoint(peer_session.session_id, next_action="old client still works")
    with pytest.raises(RemoteAuthError):
        peer.get_checkpoint(session_id, "no access")


def test_cli_and_mcp_show_conflict_after_cached_resume(deployed, monkeypatch, capsys):
    remote, session_id = deployed.remote, deployed.session.session_id
    old = remote.checkpoint(session_id, next_action="first", **checkpoint_event(None))
    _configure(monkeypatch, remote)
    assert cli.main(_cli_args("resume", "--peek")) == 0
    assert deployed.spool.observed(remote.destination, IDENTITY) == {}
    assert cli.main(_cli_args("resume")) == 0
    assert deployed.spool.observed(remote.destination, IDENTITY)["checkpoint_id"] == old
    winner = remote.checkpoint(session_id, next_action="newer device", **checkpoint_event(old))
    capsys.readouterr()
    assert cli.main(_cli_args("checkpoint", "--next", "stale device", "--no-archive", "--no-vcs", "--json")) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "history_conflict"
    assert cli.main(_cli_args("checkpoints", "--include-history")) == 0
    assert "historical conflict" in capsys.readouterr().out
    text = mcp.tool_session_get_checkpoint({"session_id": session_id, "include_history": True})
    assert "historical conflict" in text and "stale device" in text
    assert remote.resume(**IDENTITY, peek=True).checkpoint["checkpoint_id"] == winner


@pytest.mark.parametrize("flags", [(), ("--auto",), ("--no-archive",)])
def test_checkpoint_saves_citations_without_opening_or_uploading_transcripts(deployed, monkeypatch, capsys, flags):
    remote, session_id = deployed.remote, deployed.session.session_id
    _configure(monkeypatch, remote)
    previous = remote.checkpoint(
        session_id, next_action="initial", open_plan_path="docs/plan.md",
        decisions=["keep the old workflow"], **checkpoint_event(None),
    )

    def unexpected(*_args, **_kwargs):
        pytest.fail("checkpoint tried to archive a transcript")

    for reader in cli.READERS:
        monkeypatch.setattr(reader, "discover", unexpected)
        monkeypatch.setattr(reader, "read_selected", unexpected)
    monkeypatch.setattr(store, "store_transcript", unexpected)
    monkeypatch.setattr(store, "archive_transcript", unexpected)
    citation = "cursor:example-ref"
    assert cli.main(_cli_args("checkpoint", "--cite", citation, "--no-vcs", "--json", *flags)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "saved" and result["transcripts"] == []
    checkpoint = remote.get_checkpoint(session_id, result["checkpoint_id"])
    assert checkpoint["checkpoint_id"] != previous
    assert checkpoint["transcript_citations"] == [citation]
    if "--auto" in flags:
        assert checkpoint["next_action"] == "initial"
        assert checkpoint["open_plan_path"] == "docs/plan.md"
        assert not checkpoint["decisions"]


def test_lost_ack_is_replayed_once_into_the_original_session(deployed, monkeypatch):
    path = deployed.spool.add(_entry(deployed, "original body", None))
    session_id = deployed.session.session_id
    original = deployed.remote.call

    def lose_ack(op, **args):
        result = original(op, **args)
        if op == "checkpoint":
            raise RemoteUnavailable("simulated lost acknowledgement")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(deployed.remote, "call", lose_ack)
        with pytest.raises(RemoteUnavailable):
            deployed.spool.flush(deployed.remote)
    assert path.exists()
    assert deployed.remote.close_session(session_id)
    replacement, _ = deployed.remote.open_session(**IDENTITY)
    new_token, _ = deployed.tokens.issue("writer", note="device:rotated")
    deployed.tokens.revoke(deployed.token_id)
    with pytest.raises(RemoteAuthError):
        deployed.spool.flush(deployed.remote)
    assert path.exists()
    rotated = RemoteStore(deployed.remote.url, new_token)
    assert deployed.spool.flush(rotated)[0]["session_id"] == session_id
    assert len(rotated.list_checkpoints(session_id, include_history=True)) == 1
    assert rotated.list_checkpoints(replacement.session_id, include_history=True) == []


def test_spool_respects_causality_over_filename_order_and_different_destination(deployed):
    first = _entry(deployed, "first", None)
    second = _entry(deployed, "second", first["checkpoint"]["event_id"])
    earlier_path = deployed.spool.add(second)
    later_path = deployed.spool.add(first)
    remote = deployed.remote
    assert earlier_path.name < later_path.name
    wrong = RemoteStore("http://example.invalid:9", remote.token)
    assert all(row["status"] == "needs_review" for row in deployed.spool.flush(wrong))
    assert earlier_path.exists() and later_path.exists()
    assert [row["checkpoint_id"] for row in deployed.spool.flush(remote)] == [
        first["checkpoint"]["event_id"], second["checkpoint"]["event_id"]]


def test_old_service_requires_explicit_compatibility_mode(deployed, monkeypatch, capsys):
    remote, service = deployed.remote, deployed.service
    service.guarded_agents = frozenset()
    authorize = service._authorize

    def old_authorize(principal, op, args):
        if op == "checkpoint_capabilities":
            raise Denied(400, "unknown_operation")
        return authorize(principal, op, args)

    monkeypatch.setattr(service, "_authorize", old_authorize)
    _configure(monkeypatch, remote)
    args = _cli_args("checkpoint", "--next", "old service", "--no-archive", "--no-vcs")
    assert cli.main(args) == 1
    assert "does not advertise" in capsys.readouterr().err
    assert remote.list_checkpoints(deployed.session.session_id) == []
    assert cli.main([*args, "--legacy-checkpoint"]) == 0
    assert len(remote.list_checkpoints(deployed.session.session_id)) == 1


def test_cli_offline_event_replays_against_observed_head_without_overwriting(deployed, monkeypatch, capsys):
    remote, session_id = deployed.remote, deployed.session.session_id
    _configure(monkeypatch, remote)
    first = remote.checkpoint(session_id, next_action="initial", **checkpoint_event(None))
    assert cli.main(_cli_args("resume")) == 0
    with monkeypatch.context() as patch:
        def unreachable(*_args, **_kwargs):
            raise RemoteUnavailable("test offline")

        patch.setattr(RemoteStore, "require_checkpoint_events", unreachable)
        assert cli.main(_cli_args("checkpoint", "--next", "offline", "--no-vcs", "--cite", "cursor:example-ref")) == 0
    pending, = deployed.spool.entries()
    entry = json.loads(pending.read_text())
    assert entry["checkpoint"]["expected_checkpoint_id"] == first
    assert entry["checkpoint"]["transcript_citations"] == ["cursor:example-ref"]
    assert entry["target"]["session_id"] == session_id
    winner = remote.checkpoint(session_id, next_action="online", **checkpoint_event(first))
    assert deployed.spool.flush(remote)[0]["status"] == "history_conflict"
    assert remote.resume(**IDENTITY, peek=True).checkpoint["checkpoint_id"] == winner


def test_file_handoff_keeps_unknown_distinct_from_confirmed_publication(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q")
    (repo / "notes.txt").write_text("baseline\n")
    git("add", "notes.txt")
    git("-c", "user.name=Example", "-c", "user.email=fixture", "commit", "-qm", "baseline")
    clean = collect_vcs_state(repo)
    assert cli._checkpoint_payload(SimpleNamespace(auto=False), clean)["file_handoff"]["state"] == "unknown"
    published = SimpleNamespace(auto=False, published_head=git("rev-parse", "HEAD"))
    assert cli._checkpoint_payload(published, clean)["file_handoff"]["state"] == "published"
    (repo / "notes.txt").write_text("unsubmitted change\n")
    dirty = collect_vcs_state(repo)
    assert cli._checkpoint_payload(published, dirty)["file_handoff"]["state"] == "unpublished"

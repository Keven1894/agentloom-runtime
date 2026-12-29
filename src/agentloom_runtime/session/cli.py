"""``agentloom-session`` — the host-agnostic entry point for session memory.

Every AI coding host can run a shell command, so the CLI is the portability
floor: it works identically in Cursor, VS Code + Cline, Antigravity, a plain
terminal, or CI. Richer surfaces (Python API, MCP) are conveniences layered on
top of the same store, never a requirement.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from agentloom_runtime.config import load_env
from agentloom_runtime.console import PYTHON, use_utf8
from agentloom_runtime.db.migrate import GROUPS as MIGRATION_GROUPS
from agentloom_runtime.session.backend import RemoteUnsupported, store
from agentloom_runtime.session.codec import CheckpointCompatibilityError, RemoteAuthError, RemoteError, RemoteUnavailable
from agentloom_runtime.session.elsewhere import render_empty_lane
from agentloom_runtime.session.remote import (
    URL_ENV,
    RemoteStore,
    Spool,
    checkpoint_event,
    checkpoint_receipt,
    remote_configured,
)
from agentloom_runtime.session import mode as session_modes
from agentloom_runtime.session.identity import (
    DEFAULT_LANE,
    detect_host_context,
    detect_workspace_key,
    explicit_lane,
    operator_is_guessed,
    resolve_lane,
    resolve_operator_id,
)
from agentloom_runtime.session.readers import READERS, get_reader
from agentloom_runtime.session.readers.base import SelectedTranscriptReader
from agentloom_runtime.session.transcript import render_markdown, render_text
from agentloom_runtime.session.vcs import VcsState, collect_vcs_state

DEFAULT_AGENT_ENV = "AGENTLOOM_AGENT_ID"
REGISTER_AGAIN = ("This computer's access is wrong, stopped or over. On a team server, register it again: "
                  f"{PYTHON} scripts/enroll_device.py --device <a short name>")


def _named_workspace(args: argparse.Namespace) -> Optional[str]:
    return args.workspace or session_modes.pinned_workspace()


def _identity(args: argparse.Namespace, *, resolve_workspace: bool = True) -> tuple[str, str, str]:
    agent_id = args.agent or os.environ.get(DEFAULT_AGENT_ENV)
    if not agent_id:
        raise SystemExit(
            "error: no agent id. Pass --agent or set AGENTLOOM_AGENT_ID "
            "(e.g. AGENTLOOM_AGENT_ID=my-agent)."
        )
    operator_id = resolve_operator_id(args.operator)
    workspace_key = _named_workspace(args) or detect_workspace_key(Path(args.path) if args.path else None)
    # Applied once, here, so a checkout still pointing at a moved remote
    # resolves to the shared workspace for every command rather than opening
    # its own session under a key nobody else derives.
    return agent_id, operator_id, store.resolve_workspace_key(workspace_key) if resolve_workspace else workspace_key


def _checkpoint_identity(args: argparse.Namespace, *, lane: Optional[str] = None) -> dict[str, Any]:
    agent, operator, workspace = _identity(args, resolve_workspace=False)
    resolved_lane = lane if lane is not None else _lane(args)
    return {"agent_id": agent, "operator_id": operator, "workspace_key": workspace, "lane": resolved_lane}


def _lane(args: argparse.Namespace) -> str:
    return resolve_lane(getattr(args, "lane", None))


def _lane_for_call(args: argparse.Namespace) -> Optional[str]:
    """Keep omitted lane as None for remote services so per-agent default-lane policy applies."""
    if store.mode == "remote":
        return explicit_lane(getattr(args, "lane", None))
    return _lane(args)


def _emit(payload: Any, text: str, as_json: bool) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str) if as_json else text)


def _resolve_session_id(args: argparse.Namespace) -> str:
    """Find the session to act on: explicit id, else this identity+lane's open one."""
    if getattr(args, "session", None):
        return args.session
    agent_id, operator_id, workspace_key = _identity(args)
    lane = _lane_for_call(args)
    pack = store.resume(agent_id, operator_id, workspace_key, lane=lane)
    if pack is None:
        raise SystemExit(
            f"error: no open session for this identity in lane '{lane or DEFAULT_LANE}'. "
            "Run 'agentloom-session open' first."
        )
    return pack.session.session_id


def cmd_whoami(args: argparse.Namespace) -> int:
    agent_id, operator_id, workspace_key = _identity(args)
    host = detect_host_context(Path(args.path) if args.path else None)
    payload = {
        "agent_id": agent_id,
        "operator_id": operator_id,
        "workspace_key": workspace_key,
        "hints": {
            "host": host.host_hint,
            "ide": host.ide_hint,
            "path": host.workspace_path_hint,
        },
    }
    text = (
        f"agent:     {agent_id}\n"
        f"operator:  {operator_id}\n"
        f"workspace: {workspace_key}\n"
        f"hints (provenance only, never used for lookup):\n"
        f"  host: {host.host_hint}\n"
        f"  ide:  {host.ide_hint}\n"
        f"  path: {host.workspace_path_hint}"
    )
    _emit(payload, text, args.json)
    return 0


def cmd_open(args: argparse.Namespace) -> int:
    agent_id, operator_id, workspace_key = _identity(args)
    host = detect_host_context(Path(args.path) if args.path else None)
    lane = _lane_for_call(args)
    try:
        session, created = store.open_session(
            agent_id,
            operator_id,
            workspace_key,
            title=args.title,
            host=host,
            parent_session_id=getattr(args, "fork_from", None),
            fork_checkpoint_id=getattr(args, "checkpoint", None),
            fork_reason=getattr(args, "reason", None),
            lane=lane,
            force=getattr(args, "force", False),
        )
    except store.SessionInUseError as exc:
        raise SystemExit(
            f"error: {exc}\n"
            "  If this is different work, give it its own lane:\n"
            "    agentloom-session open --lane <name>\n"
            "  If you really are taking the thread over, re-run with --force."
        )
    except store.SessionOpenError as exc:
        raise SystemExit(f"error: {exc}")
    verb = "opened" if created else "reusing open"
    msg = f"{verb} session {session.session_id} in lane '{session.lane}' for {workspace_key}"
    if session.parent_session_id:
        msg += f" (forked from {session.parent_session_id[:8]}.. reason: {session.fork_reason})"
    _emit(
        {"created": created, "session": session.to_dict()},
        msg,
        args.json,
    )
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    agent_id, operator_id, workspace_key = _identity(args)
    host = detect_host_context(Path(args.path) if args.path else None)
    # A peek records nothing: not this machine's activity, not the local spool head.
    # Incognito sessions always peek.
    peek = bool(getattr(args, "peek", False)) or not session_modes.can_write()
    pack = store.resume(
        agent_id,
        operator_id,
        workspace_key,
        lane=_lane_for_call(args),
        host=host,
        peek=peek,
    )

    payload = pack.to_dict() if pack else None
    if payload is not None:
        payload["host_switch"] = store.detect_host_switch(pack, host.host_hint)
        if store.mode == "remote" and not peek:
            dest = store.remote().destination
            cp_id = (pack.checkpoint or {}).get("checkpoint_id")
            spool = Spool()
            spool.remember(dest, _checkpoint_identity(args, lane=pack.session.lane), pack.session, cp_id)
            if explicit_lane(getattr(args, "lane", None)) is None:
                omitted_ident = {**_checkpoint_identity(args, lane=pack.session.lane), "lane": None}
                spool.remember(dest, omitted_ident, pack.session, cp_id)

    text = store.render_resume_pack(pack, current_host=host.host_hint)
    if pack is None and not args.json:
        text = render_empty_lane(store, agent_id, operator_id, workspace_key,
                                 guessed=operator_is_guessed(getattr(args, "operator", None)),
                                 named=explicit_lane(getattr(args, "lane", None)) is not None,
                                 folder=None if _named_workspace(args) else Path(args.path or ".")) or text
    _emit(payload, text, args.json)
    return 0


def cmd_checkpoint_or_spool(args: argparse.Namespace) -> int:
    """``checkpoint`` as registered on the command line: spool when offline."""
    try:
        return cmd_checkpoint(args)
    except RemoteUnavailable as exc:
        return _spool_checkpoint(args, exc)


def _spool_checkpoint(args: argparse.Namespace, exc: RemoteUnavailable) -> int:
    """Keep the exact in-flight event or an offline draft with its original observation."""
    path = getattr(args, "_queued_checkpoint", None)
    if path is not None:
        _emit({"spooled": str(path)}, f"warning: checkpoint acknowledgement unavailable. "
              f"The original event remains spooled at {path}.", args.json)
        return 0
    if getattr(args, "legacy_checkpoint", False):
        print("error: an unguarded write cannot be replayed safely. Check the service before retrying.",
              file=sys.stderr)
        return 1
    if args.auto:
        print(f"warning: {exc}. --auto needs the previous checkpoint; nothing spooled.", file=sys.stderr)
        return 0
    remote = store.remote()
    spool = Spool()
    exp_lane = explicit_lane(getattr(args, "lane", None))
    if exp_lane is None:
        omitted_ident = {**_checkpoint_identity(args, lane=DEFAULT_LANE), "lane": None}
        target = spool.observed(remote.destination, omitted_ident)
        if target.get("lane"):
            identity = _checkpoint_identity(args, lane=target["lane"])
        else:
            identity = _checkpoint_identity(args)
            target = spool.observed(remote.destination, identity)
    else:
        identity = _checkpoint_identity(args, lane=exp_lane)
        target = spool.observed(remote.destination, identity)
    if args.session and target.get("session_id") != args.session:
        target = {}
    workspace_path = Path(args.path) if args.path else Path.cwd()
    vcs = collect_vcs_state(workspace_path) if not args.no_vcs else None
    event = checkpoint_event(target["checkpoint_id"]) if "checkpoint_id" in target else {}
    path = spool.add(
        {
            "identity": identity,
            "destination": remote.destination,
            "target": target,
            "checkpoint": {
                **event,
                "next_action": args.next,
                "open_plan_path": args.plan,
                "vcs_head": vcs.head if vcs else None,
                "vcs_branch": vcs.branch if vcs else None,
                "vcs_status_summary": vcs.status_summary if vcs else None,
                "decisions": args.decision or None,
                "transcript_citations": list(args.cite or []) or None,
                "payload": _checkpoint_payload(args, vcs),
                "host": detect_host_context(Path(args.path) if args.path else None),
            },
        }
    )
    action = ("Run 'agentloom-session spool flush' when the service is reachable." if event
              else "Review this draft before reauthoring. Its predecessor was never observed.")
    _emit({"spooled": str(path), "status": "queued" if event else "needs_review"},
          f"warning: {exc}\ncheckpoint spooled locally at {path}. {action}", args.json)
    return 0


def cmd_spool(args: argparse.Namespace) -> int:
    spool = Spool()
    if args.action == "flush":
        if store.mode != "remote":
            raise SystemExit("error: spool flush needs AGENTLOOM_SESSION_URL (remote mode).")
        results = spool.flush(store.remote())
        lines = [f"{item['status']}: {item.get('checkpoint_id', item.get('spooled', ''))}"
                 + (f" ({item['reason']})" if item.get("reason") else "") for item in results]
        _emit(results, "\n".join(lines) or "spool is empty", args.json)
        return 0
    entries = [str(p) for p in spool.entries()]
    _emit(entries, "\n".join(entries) if entries else "spool is empty", args.json)
    return 0


def cmd_checkpoint(args: argparse.Namespace) -> int:
    identity = _checkpoint_identity(args)
    remote = store.remote() if store.mode == "remote" else None
    legacy = getattr(args, "legacy_checkpoint", False)
    if legacy and not remote:
        raise CheckpointCompatibilityError("--legacy-checkpoint is only for intentionally unguarded remote writes.")
    caps: dict[str, Any] = {}
    if remote and not legacy:
        caps = remote.require_checkpoint_events(identity["agent_id"])
    agent_id, operator_id, workspace_key = _identity(args)
    exp_lane = explicit_lane(getattr(args, "lane", None))
    target_lane: Optional[str] = exp_lane
    if not args.session and exp_lane is None:
        if remote and not legacy:
            if caps.get("default_lane_policy") == "device" and not caps.get("default_lane"):
                raise CheckpointCompatibilityError(
                    "This agent uses device default lanes and requires a verified device identity when lane is omitted. "
                    "Pass --lane explicitly or use a device-bound token."
                )
            target_lane = caps.get("default_lane") or DEFAULT_LANE
        elif remote:
            target_lane = None
        else:
            target_lane = DEFAULT_LANE
    if target_lane is not None:
        identity = dict(identity, lane=target_lane)
    host = detect_host_context(Path(args.path) if args.path else None)
    workspace_path = Path(args.path) if args.path else Path.cwd()

    if args.auto and (args.next or args.decision):
        raise SystemExit(
            "error: --auto carries the last checkpoint's next action forward. "
            "It cannot also take --next or --decision; drop --auto to author them."
        )

    if args.session:
        session_id = args.session
        session = store.get_session(session_id)
        if session is None or session.agent_id != agent_id:
            raise CheckpointCompatibilityError("The requested session does not match the configured agent.")
        identity = dict(identity, operator_id=session.operator_id, lane=session.lane,
                        workspace_key=session.workspace_key)
    else:
        session, _ = store.open_session(
            agent_id,
            operator_id,
            workspace_key,
            title=args.title,
            host=None,
            lane=target_lane,
        )
        session_id = session.session_id
        identity = dict(identity, lane=session.lane)

    # Skip working-tree capture and checkpoint construction on a fresh lane.
    if args.if_stale is not None:
        age = store.hours_since_last_checkpoint(session_id)
        if age is not None and age < args.if_stale:
            _emit(
                {"skipped": True, "session_id": session_id, "age_hours": round(age, 2)},
                f"last checkpoint is {age:.1f}h old; nothing to do",
                args.json,
            )
            return 0

    next_action = args.next
    open_plan_path = args.plan
    previous = store.list_checkpoints(session_id, limit=1) if args.auto or not legacy else []
    predecessor = previous[0]["checkpoint_id"] if previous else None
    if remote and not legacy and not args.auto:
        observed = Spool().observed(remote.destination, identity)
        if observed.get("session_id") == session_id:
            if (observed["workspace_key"], observed["lane"]) != (session.workspace_key, session.lane):
                raise CheckpointCompatibilityError("The observed checkpoint belongs to a different workspace or lane.")
            predecessor = observed["checkpoint_id"]
    if args.auto:
        # Carry the current resume point forward. Decisions are deliberately
        # not inherited: next action and plan are current-state fields where
        # the newest row wins, but a decision is an append-only event, and
        # copying it into every automatic checkpoint would repeat it once per
        # run in `agentloom-session decisions`.
        if previous:
            next_action = previous[0].get("next_action")
            open_plan_path = previous[0].get("open_plan_path")

    vcs = collect_vcs_state(workspace_path) if not args.no_vcs else None
    body = dict(
        next_action=next_action,
        open_plan_path=open_plan_path,
        vcs_head=vcs.head if vcs else None,
        vcs_branch=vcs.branch if vcs else None,
        vcs_status_summary=vcs.status_summary if vcs else None,
        decisions=args.decision or None,
        transcript_citations=list(args.cite or []) or None,
        payload=_checkpoint_payload(args, vcs),
        host=host,
    )
    status = "saved"
    if legacy:
        checkpoint_id = store.checkpoint(session_id, **body)
    elif remote:
        spool = Spool()
        path = spool.add({"identity": identity, "destination": remote.destination,
                          "target": {"session_id": session_id, "workspace_key": session.workspace_key,
                                     "lane": session.lane, "checkpoint_id": predecessor},
                          "checkpoint": dict(body, **checkpoint_event(predecessor))})
        args._queued_checkpoint = path
        result = spool.deliver(path, remote)
        status = result["status"]
        if status == "needs_review":
            raise CheckpointCompatibilityError(result["reason"])
        checkpoint_id = result["checkpoint_id"]
    else:
        event = checkpoint_event(predecessor)
        checkpoint_id = store.checkpoint(session_id, **body, **event)
        receipt = checkpoint_receipt(store.get_checkpoint(session_id, checkpoint_id), checkpoint_id)
        if receipt["historical"]:
            status = "history_conflict"
    detail = {"saved": "saved", "history_conflict": "retained in history because progress changed"}[status]
    _emit(
        {"checkpoint_id": checkpoint_id, "session_id": session_id, "transcripts": [], "status": status},
        f"checkpoint {checkpoint_id} {detail} for session {session_id}",
        args.json,
    )
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    reader = get_reader(args.host)
    if not isinstance(reader, SelectedTranscriptReader):
        print("error: this IDE does not provide a verified transcript reader.", file=sys.stderr)
        return 1
    try:
        workspace = Path(args.source_path).expanduser().resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("The source workspace must be a directory.")
        context = None
        if args.cursor_context:
            with Path(args.cursor_context).expanduser().open("rb") as handle:
                metadata = handle.read(16_385)
            if len(metadata) > 16_384:
                raise ValueError("Provide only the Cursor hook's conversation ID, workspace roots and transcript path.")
            try:
                context = json.loads(metadata)
            except (ValueError, UnicodeError) as exc:
                raise ValueError("Cursor context must be a JSON object.") from exc
            if not isinstance(context, dict):
                raise ValueError("Cursor context must be a JSON object.")
        source, doc = reader.read_selected(workspace, args.ref, context)
        if not doc.turns:
            raise ValueError("The selected conversation contains no readable turns.")
        agent_id, operator_id, workspace_key = _identity(args)
        receipt = store.archive_transcript(
            doc=doc, workspace_key=workspace_key, agent_id=agent_id,
            operator_id=operator_id, occurred_at=source.modified_at,
        )
    except (OSError, ValueError, store.ArchiveUnavailableError, store.TranscriptConflictError) as exc:
        message = "The source workspace, context or transcript could not be opened." if isinstance(exc, OSError) else str(exc)
        print(f"error: {message}", file=sys.stderr)
        return 1
    except RemoteUnavailable:
        print("error: no archive receipt from the session service. Retry the same selection.", file=sys.stderr)
        return 1
    except RemoteError as exc:
        if exc.code == "unknown_operation":
            print("error: the session service needs an upgrade to accept explicit archives.", file=sys.stderr)
            return 1
        raise

    payload = dict(receipt, host=source.host, ref=source.ref, turns=doc.turn_count, redactions=doc.redaction_count)
    _emit(payload, f"archive {receipt['transcript_id']} {receipt['archive_state']}, "
                   f"search {receipt['search_state']}", args.json)
    return 0


def cmd_archive_status(args: argparse.Namespace) -> int:
    state = store.get_transcript_search_state(args.id)
    _emit({"transcript_id": args.id, "search_state": state}, f"archive {args.id} search {state}", args.json)
    return 0


def cmd_index_pending(args: argparse.Namespace) -> int:
    results = store.index_pending_transcripts(limit=args.limit)
    indexed = sum(item["state"] == "indexed" for item in results)
    _emit(results, f"indexed {indexed} of {len(results)} claimed archive jobs", args.json)
    return 1 if any(item["error_code"] for item in results) else 0


def cmd_transcripts(args: argparse.Namespace) -> int:
    _, _, workspace_key = _identity(args)
    records = store.list_transcripts(workspace_key=workspace_key, limit=args.limit)
    text = "\n".join(
        f"{r.captured_at}  {r.turn_count:>4} turns  {r.body_bytes:>8}B  "
        f"{r.source_host}:{r.source_ref}"
        for r in records
    ) or "no archived transcripts for this workspace"
    _emit([r.to_dict() for r in records], text, args.json)
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    _, _, workspace_key = _identity(args)
    doc = store.load_transcript(
        transcript_id=getattr(args, "id", None),
        source_ref=args.ref,
        workspace_key=None if (args.ref or getattr(args, "id", None)) else workspace_key,
    )
    if doc is None:
        print("no archived transcript found. Run 'agentloom-session archive' first.")
        return 0

    if args.around:
        doc = doc.around(args.around, radius=args.radius)
    elif args.last:
        doc = doc.tail(args.last)
    if args.format == "json":
        print(json.dumps(doc.to_dict(), indent=2, ensure_ascii=False))
    elif args.format == "markdown":
        print(render_markdown(doc))
    else:
        print(render_text(doc))
    return 0


def cmd_present(args: argparse.Namespace) -> int:
    from agentloom_runtime.session.present import DEFAULT_MODEL, present_transcript

    transcript_id = args.id
    if not transcript_id and args.ref:
        recs = store.list_transcripts(source_ref=args.ref, limit=1)
        if not recs:
            recs = [
                r
                for r in store.list_transcripts(limit=500)
                if r.source_ref.startswith(args.ref)
            ]
        if not recs:
            print(f"no archived transcript with ref {args.ref}")
            return 1
        transcript_id = recs[0].transcript_id
    if not transcript_id:
        print("error: pass --id or --ref")
        return 1
    try:
        stats = present_transcript(transcript_id, model=args.model or DEFAULT_MODEL)
    except Exception as exc:
        print(f"error: {exc}")
        return 1
    _emit(
        stats,
        f"presented {stats['source_ref'][:8]} with {stats['model']}: "
        f"{stats['turns_en']} en / {stats['turns_es']} es turns",
        args.json,
    )
    return 0


def _embed_fn(batch_size: int = 64):
    from agentloom_runtime.memory.embedding_provider import embed_texts

    def _run(texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            out.extend(embed_texts(texts[i : i + batch_size]))
        return out

    return _run


def cmd_index(args: argparse.Namespace) -> int:
    _, _, workspace_key = _identity(args)
    from agentloom_runtime.memory.embedding_provider import get_embedding_model

    model = args.model or get_embedding_model()
    embed_fn = None if args.no_embed else _embed_fn()
    try:
        stats = store.index_workspace(
            workspace_key,
            model=model,
            embed_fn=embed_fn,
            limit=0 if args.all else args.limit,
        )
    except RuntimeError as exc:
        print(
            f"error: {exc}\n"
            "Embeddings need OPENAI_API_KEY. Re-run with --no-embed for a lexical-only index."
        )
        return 1
    _emit(
        stats,
        f"indexed {stats['transcripts']} transcript(s) for {workspace_key}: "
        f"{stats['chunks']} chunks, {stats['embedded']} embedded, "
        f"{stats['unchanged']} unchanged",
        args.json,
    )
    return 0


def cmd_compact(args: argparse.Namespace) -> int:
    _, _, workspace_key = _identity(args)
    stats = store.compact_embeddings(
        workspace_key=None if args.all_workspaces else workspace_key
    )
    _emit(
        stats,
        f"converted {stats['converted']} embedding(s) to float32, "
        f"{stats['unreadable']} unreadable, {stats['scanned']} scanned",
        args.json,
    )
    return 0


def cmd_backfill_cjk(args: argparse.Namespace) -> int:
    _, _, workspace_key = _identity(args)
    stats = store.backfill_content_cjk(
        workspace_key=None if args.all_workspaces else workspace_key
    )
    _emit(
        stats,
        f"filled content_cjk for {stats['updated']} chunk(s), {stats['scanned']} scanned",
        args.json,
    )
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    _, _, workspace_key = _identity(args)
    from agentloom_runtime.memory.embedding_provider import embed_query, get_embedding_model

    model = get_embedding_model()
    if not session_modes.can_write():
        args.lexical = True  # incognito: the query is not sent to an embedding provider
    if store.mode == "remote":
        # The service embeds the query, so this machine needs no embedding key.
        hits = store.search_archive(
            args.query,
            workspace_key=workspace_key,
            since=args.since,
            limit=args.limit,
            model=model,
            server_embed=not args.lexical,
        )
    else:
        query_vec = None if args.lexical else embed_query(args.query, model=model)
        hits = store.search_archive(
            args.query,
            workspace_key=workspace_key,
            since=args.since,
            limit=args.limit,
            query_vec=query_vec,
            model=model,
        )
    lines = []
    for hit in hits:
        lines.append(
            f"{hit.score:.3f}  {hit.granularity:<7}  {hit.source_host}:{hit.source_ref}  "
            f"seq {hit.seq_start}–{hit.seq_end}  {hit.captured_at or ''}"
        )
        if hit.snippet:
            lines.append(f"      {hit.snippet}")
        lines.append(
            f"      replay: agentloom-session replay --ref {hit.source_ref} "
            f"--around {hit.seq}"
        )
    _emit(
        [h.to_dict() for h in hits],
        "\n".join(lines) or "no matching conversations",
        args.json,
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    sessions = store.search_sessions(
        agent_id=args.agent or os.environ.get(DEFAULT_AGENT_ENV),
        operator_id=args.operator,
        workspace_key=args.workspace,
        status=args.status,
        limit=args.limit,
        lane=getattr(args, "lane", None),
    )
    text = "\n".join(
        f"{s.updated_at}  {s.status:<7} {s.lane:<12} {s.session_id}  {s.agent_id}  "
        f"{s.workspace_key}"
        for s in sessions
    ) or "no sessions found"
    _emit([s.to_dict() for s in sessions], text, args.json)
    return 0


def cmd_migrate_store(args: argparse.Namespace) -> int:
    from agentloom_runtime.session.migrate_store import migrate_store, render

    try:
        report = migrate_store(args.to, dry_run=args.dry_run, apply_schema=not args.no_init)
    except ValueError as exc:
        print(f"migrate-store: {exc}", file=sys.stderr)
        return 2
    _emit(report.to_dict(), render(report), args.json)
    return 0


def cmd_park(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args)
    ok = store.park_session(session_id)
    _emit({"session_id": session_id, "parked": ok}, f"parked {session_id}", args.json)
    return 0


def cmd_checkpoints(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args)
    history = {"include_history": True} if getattr(args, "include_history", False) else {}
    rows = store.list_checkpoints(session_id, limit=args.limit, **history)
    lines = []
    for cp in rows:
        origin = " / ".join(
            x for x in (cp.get("host_hint"), cp.get("ide_hint")) if x
        )
        event = (cp.get("payload") or {}).get("checkpoint_event", {})
        label = " (historical conflict)" if event.get("historical") else ""
        lines.append(f"{cp['created_at']}  {origin or '?'}{label}")
        if label:
            lines.append(f"  observed current: {event.get('observed_checkpoint_id') or 'none'}")
        if cp.get("next_action"):
            lines.append(f"  next: {cp['next_action']}")
        if cp.get("open_plan_path"):
            lines.append(f"  plan: {cp['open_plan_path']}")
        for item in cp.get("decisions") or []:
            lines.append(f"  - {item}")
    _emit(rows, "\n".join(lines) or "No checkpoints recorded yet.", args.json)
    return 0


def _checkpoint_payload(args: argparse.Namespace, vcs: Optional[VcsState] = None) -> Optional[dict]:
    payload = dict(store.AUTO_CHECKPOINT_PAYLOAD) if args.auto else {}
    supersedes = [item.strip() for item in (getattr(args, "supersedes", None) or []) if item.strip()]
    if supersedes:
        payload["supersedes"] = supersedes
    published = getattr(args, "published_head", None)
    if published and (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", published)
                      or not vcs or published != vcs.head):
        raise CheckpointCompatibilityError("--published-head must be the full current HEAD confirmed by a push.")
    if vcs and vcs.head:
        state = ("unpublished" if vcs.uncommitted_changes else
                 "published" if published and vcs.uncommitted_changes is False else "unknown")
        payload["file_handoff"] = {"state": state, "published_head": published,
                                   "reported_at": datetime.now(timezone.utc).isoformat()}
    return payload or None


def cmd_decisions(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args)
    rows = store.list_decisions(
        session_id, limit=args.limit, include_lineage=args.lineage
    )
    lines = [
        f"{(item['created_at'] or '')[:10]}  {str(item['session_id'])[:8]}..  "
        f"{item['decision']}"
        + (f"  (superseded by {item['superseded_by'][:8]})" if item.get("superseded_by") else "")
        for item in rows
    ]
    _emit(rows, "\n".join(lines) or "No decisions recorded yet.", args.json)
    return 0


def cmd_alias(args: argparse.Namespace) -> int:
    if not args.add:
        rows = store.list_workspace_aliases()
        lines = [
            f"{r['alias_key']}\n  -> {r['canonical_key']}"
            + (f"\n     {r['note']}" if r.get("note") else "")
            for r in rows
        ]
        _emit(rows, "\n".join(lines) or "No workspace aliases registered.", args.json)
        return 0

    if not args.to:
        raise SystemExit("error: --add needs --to <canonical workspace key>")
    try:
        result = store.add_workspace_alias(
            args.add, args.to, note=args.note, migrate_existing=args.migrate
        )
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc

    lines = [f"{result['alias_key']}\n  -> {result['canonical_key']}"]
    lines += [
        f"  re-filed {count} row(s) in {table}"
        for table, count in (result.get("moved") or {}).items()
        if count
    ]
    _emit(result, "\n".join(lines), args.json)
    return 0


def cmd_title(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args)
    try:
        record = store.set_session_title(session_id, args.text)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc
    if record is None:
        raise SystemExit(f"error: no session {session_id}")
    _emit(
        record.to_dict(),
        f"{session_id}\n  title: {record.title}",
        args.json,
    )
    return 0


def cmd_close(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args)
    ok = store.close_session(session_id)
    _emit({"session_id": session_id, "closed": ok}, f"closed {session_id}", args.json)
    return 0


def _render_tree_node(node: dict[str, Any], prefix: str = "", is_last: bool = True) -> list[str]:
    lines = []
    connector = "└── " if is_last else "├── "
    s = node
    status_tag = f"[{s.get('status', 'open')}]"
    title_part = f" - {s['title']}" if s.get("title") else ""
    reason_part = f" (forked: {s['fork_reason']})" if s.get("fork_reason") else ""
    line = f"{prefix}{connector}{status_tag} {s['session_id'][:8]}.. ({s.get('operator_id')} @ {s.get('agent_id')}){title_part}{reason_part}"
    lines.append(line)

    children = node.get("children", [])
    child_prefix = prefix + ("    " if is_last else "│   ")
    for i, child in enumerate(children):
        lines.extend(_render_tree_node(child, child_prefix, is_last=(i == len(children) - 1)))
    return lines


def cmd_tree(args: argparse.Namespace) -> int:
    _, _, workspace_key = _identity(args)
    roots = store.get_workspace_session_tree(workspace_key)
    if args.json:
        _emit(roots, "", True)
        return 0

    if not roots:
        print(f"No sessions found for workspace: {workspace_key}")
        return 0

    lines = [f"Session DAG for workspace: {workspace_key}"]
    for i, root in enumerate(roots):
        lines.extend(_render_tree_node(root, "", is_last=(i == len(roots) - 1)))
    print("\n".join(lines))
    return 0


def cmd_lineage(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args)
    lineage = store.get_session_lineage(session_id)
    if args.json:
        _emit(lineage, "", True)
        return 0

    cur = lineage["session"]
    lines = [
        f"Session: {cur['session_id']} [{cur['status']}]",
        f"  Agent:     {cur['agent_id']}",
        f"  Operator:  {cur['operator_id']}",
        f"  Workspace: {cur['workspace_key']}",
    ]
    if cur.get("fork_reason"):
        lines.append(f"  Fork Reason:     {cur['fork_reason']}")
    if cur.get("fork_checkpoint_id"):
        lines.append(f"  Fork Checkpoint: {cur['fork_checkpoint_id']}")

    ancestors = lineage.get("ancestors", [])
    if ancestors:
        lines.append("\nAncestors (oldest to newest parent):")
        for anc in reversed(ancestors):
            lines.append(f"  ▲ {anc['session_id'][:8]}.. [{anc['status']}] ({anc['agent_id']}) {anc.get('title') or ''}")
    else:
        lines.append("\nAncestors: (root session, no parent)")

    children = lineage.get("children", [])
    if children:
        lines.append("\nDirect Child Forks:")
        for ch in children:
            lines.append(f"  ▼ {ch['session_id'][:8]}.. [{ch['status']}] ({ch['agent_id']}) [reason: {ch.get('fork_reason') or 'none'}] {ch.get('title') or ''}")
    else:
        lines.append("\nDirect Child Forks: (none)")

    print("\n".join(lines))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from agentloom_runtime.session.mcp import run_stdio_server

    return run_stdio_server()


UI_DEPRECATION = (
    "note: `agentloom-session ui` is deprecated and will be removed in the next minor release. "
    "AgentLoom's workbench, `agentloom ui` (AgentLoom 3.3.0 or later), shows the same sessions, "
    "transcripts and search, next to the instance's graphs, skills and plans, and works offline."
)


def cmd_ui(args: argparse.Namespace) -> int:
    from agentloom_runtime.session.ui import run_server

    print(UI_DEPRECATION, file=sys.stderr)
    return run_server(
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
    )


def cmd_init(args: argparse.Namespace) -> int:
    from agentloom_runtime.db import connect, dialect, migrate

    group = None if args.group == "all" else args.group

    try:
        if args.status:
            with connect() as conn:
                inspection = migrate.inspect_migrations(conn, group, through=args.through)
                directory = migrate.migrations_dir(dialect.of(conn))
            print(f"migrations: {directory}")
            print(migrate.describe(inspection.states))
            if inspection.foreign_filenames:
                print("Unrecognized migration records: " + ", ".join(inspection.foreign_filenames))
            return 0
        actions = migrate.apply_migrations(
            group, baseline=args.baseline, through=args.through
        )
    except ValueError as exc:
        raise SystemExit(f"error: {exc}")
    applied = [name for name, action in actions if action != "skipped"]
    skipped = [name for name, action in actions if action == "skipped"]

    verb = "recorded (not executed)" if args.baseline else "applied"
    if applied:
        print(f"{verb}: {len(applied)}")
        for name in applied:
            print(f"  + {name}")
    if skipped:
        print(f"already applied: {len(skipped)}")
    if not applied:
        print("schema is up to date.")
    if args.through:
        print(f"stopped after {args.through}; later migrations remain pending.")
    return 0


def _service_check(agent_id: Optional[str], lane: Optional[str]) -> tuple[str, str, str]:
    """Ask the session service, as this computer, whether it takes its checkpoints. Changes nothing there."""
    name, url = "session service", os.environ[URL_ENV].strip().rstrip("/")
    if not agent_id:
        return name, "warn", f"{url}: not asked, because there is no agent id"
    try:
        can = RemoteStore.from_env().require_checkpoint_events(agent_id)
    except Exception as exc:  # noqa: BLE001 - whatever is wrong is the result
        detail = str(exc) if url in str(exc) else f"{url}: {exc}"
        if isinstance(exc, RemoteAuthError) and exc.code == "invalid_token":
            detail += f". {REGISTER_AGAIN}"
        return name, "fail", detail
    if can.get("default_lane_policy") == "device" and not can.get("default_lane") and explicit_lane(lane) is None:
        return name, "fail", (f"{url}: every computer has its own lane there, and this one's access names no "
                              "computer; register the computer, or set AGENTLOOM_SESSION_LANE")
    return name, "ok", f"{url} takes this computer's checkpoints"


def _database_checks(group: str) -> list[tuple[str, str, str]]:
    """The database of this machine: its settings, whether it answers, and its schema."""
    checks: list[tuple[str, str, str]] = []
    try:
        from agentloom_runtime.db import get_database_settings

        settings = get_database_settings()
        if settings.driver == "sqlite":
            checks.append((
                "db config", "ok",
                f"sqlite {settings.path} (local, single user; the transcript archive and "
                "the session service need MySQL)",
            ))
        else:
            secret = "set" if getattr(settings, "password", None) else "MISSING"
            checks.append((
                "db config", "ok",
                f"{settings.user}@{settings.host}:{settings.port}/{settings.database} (password: {secret})",
            ))
    except Exception as exc:  # noqa: BLE001 - a config error is a reportable result
        return [("db config", "fail", str(exc))]

    try:
        from agentloom_runtime.db import connect

        conn = connect()
        conn.execute("SELECT 1").fetchone()
        checks.append(("db connect", "ok", "reachable"))
    except Exception as exc:  # noqa: BLE001
        return [*checks, ("db connect", "fail", str(exc))]

    try:
        from agentloom_runtime.db import migrate

        states = migrate.status(None if group == "all" else group, conn=conn)
        blocked = [s for s in states if s.state in ("pending", "changed", "missing")]
        summary = ", ".join(
            f"{state}={sum(1 for s in states if s.state == state)}"
            for state in ("applied", "pending", "changed", "missing")
            if any(s.state == state for s in states)
        )
        checks.append(("migrations", "fail" if blocked else "ok", summary))
        for item in blocked:
            checks.append((
                f"  {item.migration.filename}", "fail",
                {
                    "pending": "not applied - run 'agentloom-session init'",
                    "changed": "file differs from what was applied",
                    "missing": "recorded/expected but the SQL file is absent",
                }[item.state],
            ))
    except Exception as exc:  # noqa: BLE001
        checks.append(("migrations", "fail", str(exc)))
    finally:
        conn.close()
    return checks


def _search_checks(workspace_key: Optional[str]) -> list[tuple[str, str, str]]:
    """Whether this machine can search by meaning, and how far its copy of the vectors is behind."""
    checks: list[tuple[str, str, str]] = []
    # The documented silent failure: an archive that embeds fine at index time
    # while every query quietly falls back to lexical-only ranking.
    try:
        import contextlib
        import io

        from agentloom_runtime.memory.embedding_provider import embed_query, get_embedding_model

        model = get_embedding_model()
        # The provider narrates its own failure on the console. Swallow it:
        # this check reports the outcome itself, and a stray line both muddles
        # the report and risks making --json unparseable downstream.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            vector = embed_query("healthcheck", model=model)
        if vector:
            checks.append(("embeddings", "ok", f"{model} ({len(vector)} dims)"))
        else:
            checks.append(("embeddings", "warn", "no query vector; search is lexical-only"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("embeddings", "warn", f"unavailable; search is lexical-only ({exc})"))

    try:
        from agentloom_runtime.db import connect as _connect
        from agentloom_runtime.db import get_database_settings
        from agentloom_runtime.memory.embedding_provider import get_embedding_model
        from agentloom_runtime.session.sidecar import VectorSidecar

        if get_database_settings().driver == "sqlite":
            checks.append(("vector sidecar", "ok", "not used by the local SQLite store"))
        elif workspace_key:
            sidecar_status = VectorSidecar(
                workspace_key, get_embedding_model(), connect=_connect
            ).status()
            lag = sidecar_status.server_rows - sidecar_status.rows
            checks.append((
                "vector sidecar",
                "ok" if sidecar_status.in_sync else "warn",
                f"{sidecar_status.rows} local / {sidecar_status.server_rows} server rows"
                + ("" if sidecar_status.in_sync else f", {lag:+d} to sync on next search")
                + f" ({sidecar_status.path})",
            ))
    except Exception as exc:  # noqa: BLE001
        checks.append(("vector sidecar", "warn", f"not checked ({exc})"))
    return checks


def _doctor_checks(args: argparse.Namespace) -> list[tuple[str, str, str]]:
    """Run every self-check. Returns ``(name, status, detail)`` triples.

    Ordered so the first failure is the most upstream cause: an unreachable
    database explains a migration check that could not run, and there is no
    point reporting identity if nothing can be stored. Where work goes to a
    session service, this machine has no database and no search of its own to
    check: the service is asked instead.
    """
    checks: list[tuple[str, str, str]] = []

    import agentloom_runtime

    checks.append(("package", "ok", str(Path(agentloom_runtime.__file__).parent)))

    from agentloom_runtime.config import find_env_file

    env_file = find_env_file()
    checks.append(("config", "ok" if env_file else "warn",
                   str(env_file) if env_file else "no .env found; relying on the process environment"))

    agent_id = args.agent or os.environ.get(DEFAULT_AGENT_ENV)
    remote = remote_configured()
    if remote:
        checks.append(_service_check(agent_id, getattr(args, "lane", None)))
    if args.group or not remote:
        checks += _database_checks(args.group or "session")

    checks.append((
        "agent id", "ok" if agent_id else "fail",
        agent_id or f"unset - export {DEFAULT_AGENT_ENV}=<your-agent>",
    ))
    checks.append(("operator id", "ok", resolve_operator_id(args.operator)))

    workspace_key = None
    try:
        workspace_key = args.workspace or detect_workspace_key(
            Path(args.path) if args.path else None
        )
        local = workspace_key.startswith("local:")
        checks.append((
            "workspace key", "warn" if local else "ok",
            workspace_key + (" (no VCS remote; will not match another machine)" if local else ""),
        ))
    except Exception as exc:  # noqa: BLE001
        checks.append(("workspace key", "fail", str(exc)))

    if not remote:
        checks += _search_checks(workspace_key)

    from agentloom_runtime.session.readers import READERS

    root = Path(args.path) if args.path else Path.cwd()
    for reader in READERS:
        try:
            found = reader.discover(root)
        except Exception as exc:  # noqa: BLE001
            checks.append((f"reader:{reader.host}", "warn", f"discovery failed ({exc})"))
            continue
        checks.append((
            f"reader:{reader.host}", "ok" if found else "warn",
            f"{len(found)} transcript(s) for this checkout" if found else "no transcripts here",
        ))

    return checks


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = _doctor_checks(args)

    if args.json:
        payload = [{"check": name, "status": state, "detail": detail} for name, state, detail in checks]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for name, state, detail in checks:
            mark = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}.get(state, state)
            print(f"[{mark}] {name:<22} {detail}")

    failures = sum(1 for _, state, _ in checks if state == "fail")
    if failures and not args.json:
        print(f"\n{failures} check(s) failed.")
    return 1 if failures else 0


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--agent", help=f"agent id (default: ${DEFAULT_AGENT_ENV})")
    parser.add_argument("--operator", help="operator id (default: $AGENTLOOM_OPERATOR_ID or OS user)")
    parser.add_argument("--workspace", help="workspace key override (default: normalized VCS remote)")
    parser.add_argument(
        "--lane",
        help="concurrent work stream (default: $AGENTLOOM_SESSION_LANE or 'default'). "
        "Two machines working different streams need different lanes.",
    )
    parser.add_argument("--path", help="repository path (default: cwd)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentloom-session",
        description="Host-agnostic working-session memory for AgentLoom agents.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("whoami", help="show the resolved session identity")
    _add_common(p)
    p.set_defaults(func=cmd_whoami)

    p = sub.add_parser("open", help="open (or reuse) a session for this identity")
    _add_common(p)
    p.add_argument("--title", help="short session title")
    p.add_argument("--fork-from", dest="fork_from", help="parent session id to fork from")
    p.add_argument("--checkpoint", help="checkpoint id to fork from (default: latest of parent)")
    p.add_argument("--reason", help="fork reason (e.g. host_switch, subtask_branch, continuation)")
    p.add_argument(
        "--force",
        action="store_true",
        help="fork even though another machine is still active in the session "
        "(this parks their session)",
    )
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("tree", help="show session DAG hierarchy for this workspace")
    _add_common(p)
    p.set_defaults(func=cmd_tree)

    p = sub.add_parser("lineage", help="show ancestry and child forks for a session")
    _add_common(p)
    p.add_argument("--session", help="explicit session id (default: this identity's open session)")
    p.set_defaults(func=cmd_lineage)

    p = sub.add_parser("resume", help="print the resume pack for this identity")
    _add_common(p)
    p.add_argument(
        "--peek",
        action="store_true",
        help="read without recording this machine as active in the session",
    )
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("checkpoint", help="record a resume point")
    _add_common(p)
    p.add_argument("--session", help="explicit session id (default: this identity's open session)")
    p.add_argument("--title", help="session title if one must be opened")
    p.add_argument("--next", help="the next action for whoever resumes")
    p.add_argument("--plan", help="path to the plan or document being worked on")
    p.add_argument("--decision", action="append", help="a decision made (repeatable)")
    p.add_argument(
        "--supersedes",
        action="append",
        metavar="CHECKPOINT_ID",
        help="an earlier checkpoint whose decisions this one replaces (repeatable)",
    )
    p.add_argument("--cite", action="append", help="record a transcript reference without importing it (repeatable)")
    p.add_argument("--no-vcs", action="store_true", help="skip working-tree capture")
    p.add_argument("--published-head", help="full current commit ID confirmed by a successful push")
    p.add_argument("--legacy-checkpoint", action="store_true",
                   help="explicitly allow an unguarded online write on a compatibility service")
    p.add_argument(
        "--auto",
        action="store_true",
        help="refresh working-tree state, carrying the last "
        "checkpoint's next action forward instead of authoring one",
    )
    p.add_argument(
        "--if-stale",
        type=float,
        metavar="HOURS",
        help="do nothing unless the newest checkpoint is older than this",
    )
    p.add_argument(
        "--no-archive",
        action="store_true",
        help="accepted for compatibility; all checkpoints save summary state only",
    )
    p.set_defaults(func=cmd_checkpoint_or_spool)

    p = sub.add_parser("archive", help="archive one explicitly selected conversation")
    _add_common(p)
    p.add_argument("--host", required=True,
                   choices=[r.host for r in READERS if isinstance(r, SelectedTranscriptReader)])
    p.add_argument("--ref", required=True, help="the host's conversation ID")
    p.add_argument("--source-path", required=True, help="the IDE workspace where the conversation was recorded")
    p.add_argument("--cursor-context", help="local JSON file with Cursor hook metadata for the selected conversation")
    p.set_defaults(func=cmd_archive)

    p = sub.add_parser("archive-status", help="check whether an archived conversation has a lexical index")
    _add_common(p)
    p.add_argument("--id", required=True, help="transcript ID from the archive receipt")
    p.set_defaults(func=cmd_archive_status)

    p = sub.add_parser("index-pending", help="process queued archive indexing without embeddings (admin)")
    _add_common(p)
    p.add_argument("--limit", type=int, default=20, help="maximum archive jobs to claim")
    p.set_defaults(func=cmd_index_pending)

    p = sub.add_parser("transcripts", help="list archived transcripts for this workspace")
    _add_common(p)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_transcripts)

    p = sub.add_parser("replay", help="print an archived conversation")
    _add_common(p)
    p.add_argument("--ref", help="source reference (default: newest for this workspace)")
    p.add_argument("--id", help="transcript id")
    p.add_argument("--last", type=int, default=0, help="only the last N turns (0 = all)")
    p.add_argument("--around", type=int, help="centre seq from a search hit")
    p.add_argument("--radius", type=int, default=10, help="turns either side of --around")
    p.add_argument(
        "--format", choices=["text", "markdown", "json"], default="text"
    )
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser(
        "present",
        help="translate one archived transcript into English/Spanish overlays",
    )
    _add_common(p)
    p.add_argument("--id", help="transcript id")
    p.add_argument("--ref", help="source reference")
    p.add_argument("--model", default=None, help="chat model (default: qwen3:32b)")
    p.set_defaults(func=cmd_present)

    p = sub.add_parser("index", help="build the search index over archived conversations")
    _add_common(p)
    p.add_argument("--all", action="store_true", help="index every archived transcript")
    p.add_argument("--limit", type=int, default=50, help="newest N to index (ignored with --all)")
    p.add_argument("--no-embed", action="store_true", help="lexical index only; skip embeddings")
    p.add_argument("--model", help="embedding model name (default: EMBEDDING_MODEL)")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser(
        "compact", help="re-encode legacy JSON embeddings as compact float32"
    )
    _add_common(p)
    p.add_argument(
        "--all-workspaces",
        action="store_true",
        help="convert every workspace, not only the current one",
    )
    p.set_defaults(func=cmd_compact)

    p = sub.add_parser(
        "backfill-cjk", help="fill the CJK full-text column for rows indexed before migration 021"
    )
    _add_common(p)
    p.add_argument(
        "--all-workspaces",
        action="store_true",
        help="fill every workspace, not only the current one",
    )
    p.set_defaults(func=cmd_backfill_cjk)

    p = sub.add_parser("search", help="find archived conversations by what was said")
    _add_common(p)
    p.add_argument("query", help="natural-language or keyword query")
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--since", help="only conversations captured at or after this timestamp")
    p.add_argument("--lexical", action="store_true", help="skip vector search")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("list", help="list sessions")
    _add_common(p)
    p.add_argument("--status", choices=["open", "parked", "closed"])
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("checkpoints", help="list a session's checkpoints")
    _add_common(p)
    p.add_argument("--session", help="explicit session id")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--include-history", action="store_true", help="show checkpoints retained as conflicts")
    p.set_defaults(func=cmd_checkpoints)

    p = sub.add_parser("decisions", help="list decisions recorded in checkpoints")
    _add_common(p)
    p.add_argument("--session", help="explicit session id")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument(
        "--lineage",
        action="store_true",
        help="include the sessions this one was forked from",
    )
    p.set_defaults(func=cmd_decisions)

    p = sub.add_parser(
        "alias", help="list or register workspace keys that mean the same repository"
    )
    _add_common(p)
    p.add_argument("--add", metavar="OLD_KEY", help="the key a moved remote still derives")
    p.add_argument("--to", metavar="CANONICAL_KEY", help="the key it should resolve to")
    p.add_argument("--note", help="why this alias exists")
    p.add_argument(
        "--migrate",
        action="store_true",
        help="also re-file sessions, transcripts and job runs already stored "
        "under the old key",
    )
    p.set_defaults(func=cmd_alias)

    p = sub.add_parser("title", help="rename a session")
    _add_common(p)
    p.add_argument("text", help="the new title")
    p.add_argument("--session", help="explicit session id")
    p.set_defaults(func=cmd_title)

    p = sub.add_parser(
        "migrate-store",
        help="copy working-session memory to another store (e.g. local SQLite to MySQL)",
    )
    p.add_argument("--to", required=True, help="target database URL: mysql://... or sqlite:///...")
    p.add_argument("--dry-run", action="store_true", help="report what would be copied")
    p.add_argument("--no-init", action="store_true", help="do not apply the session schema to the target")
    p.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p.set_defaults(func=cmd_migrate_store)

    p = sub.add_parser("park", help="pause a session")
    _add_common(p)
    p.add_argument("--session", help="explicit session id")
    p.set_defaults(func=cmd_park)

    p = sub.add_parser(
        "spool",
        help="checkpoints kept locally while the session service was unreachable",
    )
    _add_common(p)
    p.add_argument("action", nargs="?", choices=["list", "flush"], default="list")
    p.set_defaults(func=cmd_spool)

    p = sub.add_parser("close", help="close a session")
    _add_common(p)
    p.add_argument("--session", help="explicit session id")
    p.set_defaults(func=cmd_close)

    p = sub.add_parser("init", help="create or update the database schema")
    p.add_argument(
        "--group",
        choices=(*MIGRATION_GROUPS, "all"),
        default="session",
        help="which schema to install (default: session — Layer 0 memory only)",
    )
    p.add_argument("--status", action="store_true", help="show migration state without changing anything")
    p.add_argument(
        "--baseline",
        action="store_true",
        help="record migrations as applied without executing them (adopt a hand-built database)",
    )
    p.add_argument(
        "--through",
        help="stop after this migration (filename prefix, e.g. '016'), for staging "
        "an expand/contract rollout across hosts",
    )
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("doctor", help="check configuration, schema, identity, and hosts")
    _add_common(p)
    p.add_argument(
        "--group",
        choices=(*MIGRATION_GROUPS, "all"),
        help="which schema to verify (default: session); with a session service, look at this machine's database too",
    )
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("mcp", help="run the Model Context Protocol (MCP) server over stdio")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("ui", help="(deprecated: use `agentloom ui`) launch the Layer 0 Session Viewer web UI")
    p.add_argument("--host", default="127.0.0.1", help="server host (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=8766, help="server port (default: 8766)")
    p.add_argument("--no-browser", action="store_true", help="do not open browser automatically")
    p.set_defaults(func=cmd_ui)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    use_utf8()
    args = build_parser().parse_args(argv)
    # Identity resolves from the environment before any command opens a
    # connection, so the .env cannot wait for the database adapter to load it:
    # AGENTLOOM_AGENT_ID set in a repository's .env would be invisible and
    # every command would need an explicit --agent.
    load_env(Path(args.path) if getattr(args, "path", None) else None)
    refused = _mode_refusal(args.func)
    if refused:
        print(f"agentloom-session: {refused}", file=sys.stderr)
        return 3
    banner = session_modes.notice()
    if banner and args.func.__name__ != "cmd_mcp":
        print(f"agentloom-session: {banner}", file=sys.stderr)
    try:
        return int(args.func(args))
    except RemoteUnavailable as exc:
        if args.func.__name__ not in READ_ONLY_COMMANDS or args.func is cmd_archive_status:
            print(f"error: {exc}", file=sys.stderr)  # what was asked for did not happen, or nobody knows
            return 1
        # Session memory is advisory to the agent's work: say so and carry on.
        print(f"warning: {exc}. Continuing without session memory.", file=sys.stderr)
        return 0
    except RemoteAuthError as exc:
        # An authority failure is not an outage; it must stop, not be ignored.
        print(f"error: session service refused the request: {exc}", file=sys.stderr)
        if exc.code == "invalid_token":
            print(REGISTER_AGAIN, file=sys.stderr)
        return 1
    except RemoteUnsupported as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (CheckpointCompatibilityError, RemoteError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except store.ArchiveUnavailableError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - only a missing schema is translated; anything else re-raises
        table = _missing_table(exc)
        if table is None or args.func is cmd_init:
            raise
        print(f"error: the session store has no schema yet (table {table} is missing).\n"
              f"       Create it once with:  agentloom-session init\n"
              f"       then run this command again.", file=sys.stderr)
        return 2


# Commands that only read session memory without mutating state or calling external
# models. Everything else runs only in active mode; the MCP server enforces mode per
# request so it stays running in every mode.
READ_ONLY_COMMANDS = frozenset({
    "cmd_whoami",
    "cmd_tree",
    "cmd_lineage",
    "cmd_resume",
    "cmd_archive_status",
    "cmd_transcripts",
    "cmd_replay",
    "cmd_search",
    "cmd_list",
    "cmd_checkpoints",
    "cmd_decisions",
    "cmd_doctor",
    "cmd_ui",
})


def _mode_refusal(func: Any) -> Optional[str]:
    name = getattr(func, "__name__", "")
    if name == "cmd_mcp" or session_modes.can_write():
        return None
    if name in READ_ONLY_COMMANDS and session_modes.can_read():
        return None
    return session_modes.refusal(name.removeprefix("cmd_").replace("_", "-") or "command")


def _missing_table(exc: BaseException) -> Optional[str]:
    """The table name when ``exc`` (or what caused it) says a table does not exist.

    A store that was configured but never initialized (a fresh clone whose
    ``.agentloom/local.db`` is git-ignored, or a new MySQL database) fails on its
    first query. SQLite says ``no such table: X``; MySQL raises error 1146,
    ``Table 'db.X' doesn't exist``.
    """
    import re

    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        text = str(exc)
        m = re.search(r"no such table: ([\w.]+)", text)
        if m:
            return m.group(1)
        args0 = exc.args[0] if exc.args else None
        if args0 == 1146:
            m = re.search(r"Table '(?:[\w$]+\.)?([\w$]+)' doesn't exist", text)
            return m.group(1) if m else "?"
        exc = exc.__cause__ or exc.__context__
    return None


if __name__ == "__main__":
    sys.exit(main())

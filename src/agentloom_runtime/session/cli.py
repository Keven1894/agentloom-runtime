"""``agentloom-session`` — the host-agnostic entry point for session memory.

Every AI coding host can run a shell command, so the CLI is the portability
floor: it works identically in Cursor, VS Code + Cline, Antigravity, a plain
terminal, or CI. Richer surfaces (Python API, MCP) are conveniences layered on
top of the same store, never a requirement.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from agentloom_runtime.config import load_env
from agentloom_runtime.db.migrate import GROUPS as MIGRATION_GROUPS
from agentloom_runtime.session.store import ArchiveUnavailableError
from agentloom_runtime.session.backend import RemoteUnsupported, store
from agentloom_runtime.session.codec import RemoteAuthError, RemoteUnavailable
from agentloom_runtime.session.remote import Spool
from agentloom_runtime.session import mode as session_modes
from agentloom_runtime.session.identity import (
    detect_host_context,
    detect_workspace_key,
    explicit_lane,
    resolve_lane,
    resolve_operator_id,
)
from agentloom_runtime.session.readers import discover_transcripts, get_reader
from agentloom_runtime.session.transcript import render_markdown, render_text
from agentloom_runtime.session.vcs import collect_vcs_state

DEFAULT_AGENT_ENV = "AGENTLOOM_AGENT_ID"


def _identity(args: argparse.Namespace) -> tuple[str, str, str]:
    import os

    agent_id = args.agent or os.environ.get(DEFAULT_AGENT_ENV)
    if not agent_id:
        raise SystemExit(
            "error: no agent id. Pass --agent or set AGENTLOOM_AGENT_ID "
            "(e.g. AGENTLOOM_AGENT_ID=my-agent)."
        )
    operator_id = resolve_operator_id(args.operator)
    workspace_key = (args.workspace or session_modes.pinned_workspace()
                     or detect_workspace_key(Path(args.path) if args.path else None))
    # Applied once, here, so a checkout still pointing at a moved remote
    # resolves to the shared workspace for every command rather than opening
    # its own session under a key nobody else derives.
    return agent_id, operator_id, store.resolve_workspace_key(workspace_key)


def _lane(args: argparse.Namespace) -> str:
    return resolve_lane(getattr(args, "lane", None))


def _lane_for_call(args: argparse.Namespace) -> Optional[str]:
    """The lane to send: against a session service an omitted lane stays None.

    The service then applies the agent's default, which may be this device's
    ``dev/<device-id>`` lane. The local store has no such policy: ``default``.
    """
    if store.mode == "remote":
        return explicit_lane(getattr(args, "lane", None))
    return _lane(args)


def _lane_omitted(args: argparse.Namespace) -> bool:
    return store.mode == "remote" and explicit_lane(getattr(args, "lane", None)) is None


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
            f"error: no open session for this identity in lane '{lane or 'the default for this device'}'. "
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
    if payload is not None and not peek:
        Spool().remember_resolved(dict(agent_id=agent_id, operator_id=operator_id, workspace_key=workspace_key),
                                  pack.session, (pack.checkpoint or {}).get("checkpoint_id"),
                                  omitted=_lane_omitted(args))

    _emit(
        payload,
        store.render_resume_pack(pack, current_host=host.host_hint),
        args.json,
    )
    return 0


def _archive_sources(
    sources: list,
    workspace_key: str,
    session_id: Optional[str],
    agent_id: Optional[str],
    operator_id: Optional[str],
) -> list[dict[str, Any]]:
    """Parse and store transcripts, skipping any a reader cannot handle."""
    archived = []
    for source in sources:
        reader = get_reader(source.host)
        if reader is None:
            continue
        try:
            doc = reader.read(source)
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the rest
            archived.append({"ref": source.ref, "host": source.host, "error": str(exc)})
            continue
        if not doc.turns:
            continue
        if (doc.source_host, doc.source_ref) != (source.host, source.ref):
            raise ValueError("reader returned a different conversation than the authorized source")
        transcript_id, changed = store.store_transcript(
            doc,
            workspace_key=workspace_key,
            session_id=session_id,
            agent_id=agent_id,
            operator_id=operator_id,
            occurred_at=source.modified_at,
        )
        archived.append(
            {
                "ref": source.ref,
                "host": source.host,
                "transcript_id": transcript_id,
                "turns": doc.turn_count,
                "redactions": doc.redaction_count,
                "action": "stored" if changed else "unchanged",
                "index_state": store.get_transcript_index_state(transcript_id),
            }
        )
    return archived


def cmd_checkpoint_or_spool(args: argparse.Namespace) -> int:
    """``checkpoint`` as registered on the command line: spool when offline."""
    args._event_id = str(uuid.uuid4())
    args._occurred_at = datetime.now(timezone.utc).isoformat()
    try:
        return cmd_checkpoint(args)
    except RemoteUnavailable as exc:
        return _spool_checkpoint(args, exc)


def _spool_checkpoint(args: argparse.Namespace, exc: RemoteUnavailable) -> int:
    """The session service is unreachable: keep the resume point locally.

    Session memory is advisory, so this never fails the caller. The entry
    carries the identity and lane rather than a session id, because only the
    service can resolve the session; ``agentloom-session spool flush`` replays it.
    """
    import os

    if args.auto:
        print(f"warning: {exc}. --auto needs the previous checkpoint; nothing spooled.", file=sys.stderr)
        return 0
    agent_id = args.agent or os.environ.get(DEFAULT_AGENT_ENV)
    if not agent_id:
        raise SystemExit("error: no agent id. Pass --agent or set AGENTLOOM_AGENT_ID.")
    workspace_path = Path(args.path) if args.path else Path.cwd()
    vcs = collect_vcs_state(workspace_path) if not args.no_vcs else None
    identity = {
        "agent_id": agent_id,
        "operator_id": resolve_operator_id(args.operator),
        "workspace_key": (args.workspace or session_modes.pinned_workspace()
                          or detect_workspace_key(Path(args.path) if args.path else None)),
        "lane": _lane_for_call(args),
    }
    if identity["lane"] is None:
        # Freeze the lane the service chose when this machine last resumed, so a
        # replay cannot land elsewhere. Unknown: the same device token resolves it.
        identity["lane"] = Spool().observed(identity).get("lane")
    entry = (
        {
            "identity": identity,
            "checkpoint": {
                "next_action": args.next,
                "open_plan_path": args.plan,
                "vcs_head": vcs.head if vcs else None,
                "vcs_branch": vcs.branch if vcs else None,
                "vcs_status_summary": vcs.status_summary if vcs else None,
                "decisions": args.decision or None,
                "transcript_citations": list(args.cite or []) or None,
                "payload": _handoff_payload(args, vcs),
                "host": detect_host_context(Path(args.path) if args.path else None),
            },
        }
    )
    if hasattr(args, "_checkpoint_for_spool"):
        entry["checkpoint"] = args._checkpoint_for_spool
        entry["session_id"] = args._target_session_id
    else:
        entry["checkpoint"].update(event_id=args._event_id, occurred_at=args._occurred_at)
    path = Spool().add(entry)
    _emit(
        {"spooled": str(path), "checkpoint_state": "queued", "archive_state": "not_confirmed",
         "search_state": "not_confirmed"},
        f"warning: {exc}\ncheckpoint spooled locally at {path}; "
        "run 'agentloom-session spool flush' when the service is reachable",
        args.json,
    )
    return 0


def cmd_spool(args: argparse.Namespace) -> int:
    spool = Spool()
    if args.action == "flush":
        if store.mode != "remote":
            raise SystemExit("error: spool flush needs AGENTLOOM_SESSION_URL (remote mode).")
        results = spool.flush(store.remote())
        conflicts = sum(r["status"] == "history_conflict" for r in results)
        text = f"replayed {len(results)} spooled checkpoint(s); {conflicts} retained as history due to a changed lane"
        if conflicts:
            text += "\nResume and reconcile the current lane before authoring a new next action."
        _emit(results, text, args.json)
        return 0
    entries = [str(p) for p in spool.entries()]
    _emit(entries, "\n".join(entries) if entries else "spool is empty", args.json)
    return 0


def cmd_checkpoint(args: argparse.Namespace) -> int:
    agent_id, operator_id, workspace_key = _identity(args)
    host = detect_host_context(Path(args.path) if args.path else None)
    workspace_path = Path(args.path) if args.path else Path.cwd()

    if args.auto and (args.next or args.decision):
        raise SystemExit(
            "error: --auto carries the last checkpoint's next action forward. "
            "It cannot also take --next or --decision; drop --auto to author them."
        )

    resolved_session = None
    if args.session:
        session_id = args.session
        # An explicit session id carries its own lane; read it rather than assume.
        resolved_session = store.get_session(session_id)
    else:
        session, _ = store.open_session(
            agent_id,
            operator_id,
            workspace_key,
            title=args.title,
            host=host,
            lane=_lane_for_call(args),
        )
        session_id = session.session_id
        resolved_session = session

    # Asked before anything expensive: the point of --if-stale is that most
    # invocations do nothing, so discovering that must cost one SELECT rather
    # than a transcript read.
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
    previous = store.list_checkpoints(session_id, limit=1, include_history=False)
    previous_id = previous[0]["checkpoint_id"] if previous else None
    if args.auto:
        # Carry the current resume point forward. Decisions are deliberately
        # not inherited: next action and plan are current-state fields where
        # the newest row wins, but a decision is an append-only event, and
        # copying it into every automatic checkpoint would repeat it once per
        # run in `agentloom-session decisions`.
        if previous:
            next_action = previous[0].get("next_action")
            open_plan_path = previous[0].get("open_plan_path")

    # Summary checkpoints never guess which host conversation is current.
    citations = list(args.cite or [])
    archived: list[dict[str, Any]] = []
    archive_host = getattr(args, "archive_host", None)
    archive_ref = getattr(args, "archive_ref", None)
    if archive_host or archive_ref:
        if args.no_archive:
            raise SystemExit("error: --no-archive conflicts with an explicit archive selection")
        sources = _selected_sources(Path(args.source_path) if args.source_path else workspace_path,
                                    archive_host, archive_ref)
        try:
            archived = _archive_sources(sources, workspace_key, session_id, agent_id, operator_id)
        except ArchiveUnavailableError:
            # The local SQLite store keeps the checkpoint; only the transcript
            # citation is skipped.
            print("note: transcript not archived (the local store has no archive; "
                  "it needs MySQL or a session service)", file=sys.stderr)
        citations += [
            f"{a['host']}:{a['ref']}" for a in archived if a.get("transcript_id")
        ]

    vcs = collect_vcs_state(workspace_path) if not args.no_vcs else None
    checkpoint_args = dict(
        next_action=next_action,
        open_plan_path=open_plan_path,
        vcs_head=vcs.head if vcs else None,
        vcs_branch=vcs.branch if vcs else None,
        vcs_status_summary=vcs.status_summary if vcs else None,
        decisions=args.decision or None,
        transcript_citations=citations or None,
        payload=_handoff_payload(args, vcs),
        host=host,
        event_id=getattr(args, "_event_id", None) or str(uuid.uuid4()),
        occurred_at=getattr(args, "_occurred_at", None) or datetime.now(timezone.utc).isoformat(),
        expected_checkpoint_id=previous_id,
        check_previous=True,
    )
    args._checkpoint_for_spool = checkpoint_args
    args._target_session_id = session_id
    checkpoint_id = store.checkpoint(session_id, **checkpoint_args)
    receipt = store.get_checkpoint(session_id, checkpoint_id)
    event = ((receipt or {}).get("payload") or {}).get("checkpoint_event", {})
    historical = event.get("historical", False)
    if not historical:
        identity = dict(agent_id=agent_id, operator_id=operator_id, workspace_key=workspace_key)
        if resolved_session is not None:
            Spool().remember_resolved(identity, resolved_session, checkpoint_id,
                                      omitted=_lane_omitted(args) and not args.session)
        else:
            Spool().remember(dict(identity, lane=_lane(args)), session_id, checkpoint_id)
    status = "history_conflict" if historical else "saved"
    lines = [f"checkpoint {checkpoint_id} {status} for session {session_id}"]
    if historical:
        lines.append("The lane changed; this event is history. Resume and reconcile before updating the next action.")
    lines += [
        f"  transcript {a['ref']} ({a.get('turns', '?')} turns, "
        f"{a.get('redactions', 0)} redacted): {a.get('action', a.get('error'))}; "
        f"index {(a.get('index_state') or {}).get('state', 'untracked')}"
        for a in archived
    ]
    index_states = [(a.get("index_state") or {}).get("search_state", "untracked") for a in archived if a.get("transcript_id")]
    search_state = index_states[0] if index_states and len(set(index_states)) == 1 else ("mixed" if index_states else "not_requested")
    _emit(
        {"checkpoint_id": checkpoint_id, "session_id": session_id, "transcripts": archived,
         "checkpoint_state": status,
         "archive_state": ("stored" if any(a.get("transcript_id") for a in archived) else "unavailable") if archive_host else "not_requested",
         "search_state": search_state},
        "\n".join(lines),
        args.json,
    )
    return 0


def _selected_sources(source_path: Path, host: Optional[str], ref: Optional[str], *, all_sources: bool = False) -> list:
    if not host or (not ref and not all_sources):
        raise SystemExit("error: select --host and --ref, or explicitly authorize --host and --all with --source-path")
    sources = discover_transcripts(source_path, host=host)
    if ref:
        sources = [s for s in sources if s.ref == ref]
        if len(sources) != 1:
            raise SystemExit("error: the selected conversation is not uniquely present in this source workspace")
    return sources


def cmd_archive(args: argparse.Namespace) -> int:
    agent_id, operator_id, workspace_key = _identity(args)
    workspace_path = Path(args.path) if args.path else Path.cwd()

    if args.all and (args.ref or not args.source_path):
        raise SystemExit("error: --all requires an explicit --source-path and cannot be combined with --ref")
    sources = _selected_sources(Path(args.source_path) if args.source_path else workspace_path,
                                args.host, args.ref, all_sources=args.all)
    if args.limit:
        sources = sources[:args.limit]
    if not sources:
        _emit([], "no host transcripts found for this workspace", args.json)
        return 0

    archived = _archive_sources(sources, workspace_key, None, agent_id, operator_id)
    text = "\n".join(
        f"  {a.get('action', 'error'):<9} {a['host']}:{a['ref']}  "
        f"{a.get('turns', '?')} turns, {a.get('redactions', 0)} redacted"
        for a in archived
    ) or "nothing archived"
    _emit(archived, f"{len(archived)} transcript(s) from {workspace_key}\n{text}", args.json)
    return 0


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


def cmd_index_pending(args: argparse.Namespace) -> int:
    results = store.index_pending(limit=args.limit)
    _emit(results, f"processed {len(results)} archive index event(s); lexical search only", args.json)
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
    import os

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
    rows = store.list_checkpoints(session_id, limit=args.limit, include_history=True)
    lines = []
    for cp in rows:
        origin = " / ".join(
            x for x in (cp.get("host_hint"), cp.get("ide_hint")) if x
        )
        event = (cp.get("payload") or {}).get("checkpoint_event", {})
        status = "  [history conflict]" if event.get("historical") else ""
        lines.append(f"{cp['created_at']}  {origin or '?'}{status}")
        if cp.get("next_action"):
            lines.append(f"  next: {cp['next_action']}")
        if cp.get("open_plan_path"):
            lines.append(f"  plan: {cp['open_plan_path']}")
        for item in cp.get("decisions") or []:
            lines.append(f"  - {item}")
    _emit(rows, "\n".join(lines) or "No checkpoints recorded yet.", args.json)
    return 0


def _handoff_payload(args: argparse.Namespace, vcs: Any) -> dict:
    payload = dict(_checkpoint_payload(args) or {})
    published = getattr(args, "published_head", None)
    if published:
        import re
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", published):
            raise SystemExit("error: --published-head must be a full commit SHA")
    dirty = getattr(vcs, "uncommitted_changes", None)
    head = vcs.head if vcs else None
    state = ("unpublished" if dirty or (published and head != published) else
             "reported_published" if published and head == published and dirty is False else "unknown")
    payload["handoff"] = {"head": head, "branch": vcs.branch if vcs else None,
                          "upstream_head_cached": getattr(vcs, "upstream_head_cached", None),
                          "reported_published_head": published,
                          "uncommitted_changes": dirty, "publication_state": state}
    return payload


def _checkpoint_payload(args: argparse.Namespace) -> Optional[dict]:
    payload = dict(store.AUTO_CHECKPOINT_PAYLOAD) if args.auto else {}
    supersedes = [item.strip() for item in (getattr(args, "supersedes", None) or []) if item.strip()]
    if supersedes:
        payload["supersedes"] = supersedes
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

    if args.status:
        with connect() as conn:
            states = migrate.status(group, conn=conn)
            migration_dir = migrate.migrations_dir(dialect.of(conn))
        print(f"migrations: {migration_dir}")
        print(migrate.describe(states))
        return 0

    try:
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


def _doctor_checks(args: argparse.Namespace) -> list[tuple[str, str, str]]:
    """Run every self-check. Returns ``(name, status, detail)`` triples.

    Ordered so the first failure is the most upstream cause: an unreachable
    database explains a migration check that could not run, and there is no
    point reporting identity if nothing can be stored.
    """
    import os

    checks: list[tuple[str, str, str]] = []

    import agentloom_runtime

    checks.append(("package", "ok", str(Path(agentloom_runtime.__file__).parent)))

    from agentloom_runtime.config import find_env_file

    env_file = find_env_file()
    checks.append(("config", "ok" if env_file else "warn",
                   str(env_file) if env_file else "no .env found; relying on the process environment"))

    settings = None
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
        checks.append(("db config", "fail", str(exc)))

    conn = None
    if settings is not None:
        try:
            from agentloom_runtime.db import connect

            conn = connect()
            conn.execute("SELECT 1").fetchone()
            checks.append(("db connect", "ok", "reachable"))
        except Exception as exc:  # noqa: BLE001
            checks.append(("db connect", "fail", str(exc)))
            conn = None

    if conn is not None:
        try:
            from agentloom_runtime.db import migrate

            group = None if args.group == "all" else args.group
            states = migrate.status(group, conn=conn)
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

    agent_id = args.agent or os.environ.get(DEFAULT_AGENT_ENV)
    checks.append((
        "agent id", "ok" if agent_id else "fail",
        agent_id or f"unset - export {DEFAULT_AGENT_ENV}=<your-agent>",
    ))
    checks.append(("operator id", "ok", resolve_operator_id(args.operator)))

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
        from agentloom_runtime.memory.embedding_provider import get_embedding_model
        from agentloom_runtime.session.sidecar import VectorSidecar

        if settings is not None and settings.driver == "sqlite":
            checks.append(("vector sidecar", "ok", "not used by the local SQLite store"))
        elif "workspace_key" in locals():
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
    p.add_argument("--cite", action="append", help="external transcript reference (repeatable)")
    p.add_argument("--no-vcs", action="store_true", help="skip working-tree capture")
    p.add_argument("--published-head", help="full SHA confirmed by a successful push; a checkpoint alone cannot transfer files")
    p.add_argument(
        "--auto",
        action="store_true",
        help="refresh working tree and citation only, carrying the last "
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
        help="summary only (the default); conflicts with explicit archive selection",
    )
    p.add_argument("--archive-host", help="authorize archiving one named host conversation")
    p.add_argument("--archive-ref", help="exact conversation reference; requires --archive-host")
    p.add_argument("--source-path", help="IDE source workspace, separate from --path/--workspace memory identity")
    p.set_defaults(func=cmd_checkpoint_or_spool)

    p = sub.add_parser("archive", help="capture this host's conversation transcripts")
    _add_common(p)
    p.add_argument("--host", help="only read one host's transcripts")
    p.add_argument("--ref", help="exact conversation reference in the source workspace")
    p.add_argument("--source-path", help="actual IDE workspace used to discover the selected conversation")
    p.add_argument("--all", action="store_true", help="archive every transcript found")
    p.add_argument("--limit", type=int, help="optional cap within an explicitly selected batch")
    p.set_defaults(func=cmd_archive)

    p = sub.add_parser("index-pending", help="replay committed archive index events without external embedding (admin)")
    _add_common(p)
    p.add_argument("--limit", type=int, default=20)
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
        choices=[*MIGRATION_GROUPS, "all"],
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
        choices=[*MIGRATION_GROUPS, "all"],
        default="session",
        help="which schema to verify (default: session)",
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
        # Session memory is advisory to the agent's work: say so and carry on.
        print(f"warning: {exc}. Continuing without session memory.", file=sys.stderr)
        return 0
    except RemoteAuthError as exc:
        # An authority failure is not an outage; it must stop, not be ignored.
        print(f"error: session service refused the request: {exc}", file=sys.stderr)
        return 1
    except RemoteUnsupported as exc:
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


# Commands that only read session memory. Everything else records something (a session,
# checkpoint, archive, index, alias, schema) and runs only in the active mode. The MCP
# server enforces the mode per tool itself, so it starts in every mode.
READ_ONLY_COMMANDS = frozenset({
    "cmd_whoami", "cmd_tree", "cmd_lineage", "cmd_resume", "cmd_transcripts", "cmd_replay",
    "cmd_present", "cmd_search", "cmd_list", "cmd_checkpoints", "cmd_decisions", "cmd_doctor",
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

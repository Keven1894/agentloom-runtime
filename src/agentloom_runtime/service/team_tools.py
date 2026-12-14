"""Stock service tools for a team of instances (``kg.team``), ready to hand to ``ToolService``.

========================  ========  ==========  =========================================================
tool                      effect    scope       what it does
========================  ========  ==========  =========================================================
``kg/sync``               write     kg:sync     replace the caller's slice of the team table
``kg/sync_status``        read      kg:sync     the commit the caller's last sync was built from
``kg/search``             read      kg:read     owner view (everything) or partner view (own + shared)
``kg/share``              write     admin       fast-lane grant (expires) or revoke (wins)
``kg/share_report``       read      admin       table rows that differ from the KG, shares withheld by the ceiling
``kg/team_remove``        write     admin       a partner leaves: its rows, its sync state, its tokens
========================  ========  ==========  =========================================================

The caller's instance always comes from its token (``instance_for(principal)``, by default the
token's agent), never from the arguments. ``kg/sync``, ``kg/sync_status`` and ``kg/search`` are
per-person tools, so caller classes without per-person access (anonymous, service) are refused by
the policy before a handler runs.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any, Callable, Optional

from agentloom_runtime.kg import team
from agentloom_runtime.memory.release_reader import owner_release_request, released_query_vector
from agentloom_runtime.memory.release_store import ReleaseStore
from agentloom_runtime.service.auth import Principal
from agentloom_runtime.service.policy import Tool

SCOPE_SYNC = "kg:sync"
SCOPE_READ = "kg:read"
SCOPE_ADMIN = "admin"


def _bounded(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def team_tools(
    settings: team.TeamSettings,
    *,
    connect: Callable[[], Any],
    index: Optional[team.TeamIndex] = None,
    shares: Optional[team.SharePolicy] = None,
    instance_for: Callable[[Principal], Optional[str]] = lambda p: p.agent,
    token_store: Any = None,
    audience: Optional[str] = None,
    embed_texts: Optional[Callable[..., list[list[float]]]] = None,
    embed_query: Optional[Callable[[str], Optional[list[float]]]] = None,
    owner_search: Optional[Callable[..., list[dict[str, Any]]]] = None,
    owner_release_store: ReleaseStore | None = None,
    release_query_embed: Callable[..., list[float] | None] | None = None,
) -> list[Tool]:
    """Expose team tools and, with an explicit release store, owner catalog search."""
    if owner_release_store is not None and owner_search is not None:
        raise ValueError("A released catalog requires the version-aware owner search")
    index = index or team.TeamIndex(connect)

    def caller_instance(principal: Principal) -> str:
        instance = instance_for(principal)
        if not instance:
            raise PermissionError("this token names no instance")
        return instance

    def is_owner(principal: Principal) -> bool:
        return principal.has(SCOPE_ADMIN) or instance_for(principal) == settings.owner_instance

    def with_conn(fn: Callable[[Any], Any]) -> Any:
        conn = connect()
        try:
            return fn(conn)
        finally:
            conn.close()

    def sync(args: dict, principal: Principal) -> dict:
        instance = caller_instance(principal)

        def run(conn: Any) -> dict:
            try:
                result = team.sync_instance(
                    conn, instance, args.get("chunks") or [], settings=settings,
                    commit_sha=args.get("commit_sha"), expected_last_commit=args.get("expected_last_commit"),
                    force=bool(args.get("force")), allow_empty=bool(args.get("allow_empty")),
                    dry_run=bool(args.get("dry_run")), synced_by=principal.agent, embed=embed_texts)
            except team.TeamSyncRefused as exc:
                return {"success": False, "code": exc.code, "error": exc.message}
            return {"success": True, **result.as_dict()}

        return with_conn(run)

    def sync_status(args: dict, principal: Principal) -> dict:
        instance = caller_instance(principal)
        return {"success": True, "instance_id": instance,
                "state": with_conn(lambda conn: team.sync_status(conn, instance))}

    def search(args: dict, principal: Principal) -> dict:
        query = str(args.get("query") or "").strip()
        if not query:
            return {"success": False, "error": "query is required"}
        owner = is_owner(principal)
        view = team.TeamView(settings.owner_instance if owner else caller_instance(principal), owner)
        context = (owner_release_request(owner_release_store, settings.owner_instance,
                                         embed_query=release_query_embed)
                   if owner_release_store is not None else nullcontext())
        with context as pinned:
            team_embed = embed_query
            if pinned is not None and team_embed is None:
                manifest = pinned.manifest()
                team_embed = (released_query_vector if manifest and manifest["model"] == settings.embedding_model
                              else lambda text: None)
            hits = team.search_team(query, view, settings=settings, index=index, shares=shares,
                                    top_k=_bounded(args.get("top_k"), 5, 1, 20),
                                    min_score=float(args.get("min_score") or 0.3),
                                    embed=team_embed, owner_search=owner_search)
            if pinned is not None and pinned.manifest() is None:
                hits = [hit for hit in hits if hit["store"] != "l1.kg"]
        limit = _bounded(args.get("max_content_chars"), 800, 0, 4000)
        results = [{"instance_id": h["instance_id"], "store": h["store"], "id": h.get("id"),
                    "node_id": h.get("node_id"), "node_type": h.get("node_type"), "topic": h.get("topic"),
                    "score": h.get("score"), "excerpt": (h.get("content") or "")[:limit]} for h in hits]
        return {"success": True, "view": "owner" if owner else "partner", "result_count": len(results),
                "results": results}

    def share(args: dict, principal: Principal) -> dict:
        action = args.get("action") or "grant"
        days = args.get("expires_days", team.DEFAULT_GRANT_DAYS if action == "grant" else None)
        row = with_conn(lambda conn: team.add_share(
            conn, settings.owner_instance, str(args.get("node_id") or ""),
            audience=args.get("audience") or team.EVERYONE, action=action, created_by=principal.agent,
            reason=args.get("reason"), expires_days=int(days) if days is not None else None))
        if shares is not None:
            shares.invalidate()
        return {"success": True, "node_id": row.node_id, "audience": row.audience, "action": row.action,
                "expires_at": row.expires_at.isoformat() if row.expires_at else None}

    def share_report(args: dict, principal: Principal) -> dict:
        if shares is None:
            return {"success": True, "drift": [], "above_ceiling": []}
        partner = args.get("partner") or team.EVERYONE
        shared = shares.shared_with(partner)
        return {"success": True, "drift": shares.drift(),
                "above_ceiling": team.shares_above_ceiling(shared, settings.partner_ceiling)}

    def team_remove(args: dict, principal: Principal) -> dict:
        instance = team.check_instance_id(args.get("instance"))
        if instance == settings.owner_instance:
            return {"success": False, "error": "the owner cannot be removed from its own team"}
        counts = with_conn(lambda conn: team.remove_instance(conn, instance))
        revoked = []
        if token_store is not None and args.get("revoke_tokens", True):
            for token in token_store.list(agent=instance, audience=audience):
                if token_store.revoke(token.token_id):
                    revoked.append(token.token_id)
        return {"success": True, "instance_id": instance, **counts, "tokens_revoked": len(revoked)}

    def catalog_search(args: dict, principal: Principal) -> dict:
        from agentloom_runtime.kg.retrieval import search_kg
        from agentloom_runtime.memory.plan_index import search_published_plans

        if not is_owner(principal):
            raise PermissionError("the published catalog is available to its owner")
        query = str(args.get("query") or "").strip()
        if not query:
            return {"success": False, "error": "query is required"}
        limit = _bounded(args.get("top_k"), 5, 1, 20)
        excerpt = _bounded(args.get("max_content_chars"), 800, 0, 4000)

        def item(row):
            return {key: row.get(key) for key in ("id", "node_id", "node_type", "topic", "path", "title", "score")} | {
                "excerpt": (row.get("content") or "")[:excerpt],
            }

        with owner_release_request(owner_release_store, settings.owner_instance, embed_query=release_query_embed) as pin:
            if pin.manifest() is None:
                return {"success": False, "error": "No authorized published catalog"}
            node_types = sorted({row.payload["node_type"] for row in pin.rows("knowledge")
                                 if row.payload["node_type"] != "skill"})
            knowledge = search_kg(query, top_k=limit, node_types=node_types) if node_types else []
            skills = search_kg(query, top_k=limit, node_types=["skill"])
            plans = search_published_plans(query, limit=limit)
            if pin.manifest() is None:
                return {"success": False, "error": "The catalog was withdrawn during the request"}
            return {"success": True, "release": pin.state.active_release,
                    "knowledge": [item(row) for row in knowledge], "skills": [item(row) for row in skills],
                    "plans": [item(row) for row in plans]}

    search_effect = ("external" if owner_release_store is not None
                     and (release_query_embed is not None or embed_query is not None) else "read")
    tools = [
        Tool("kg/sync", sync, "write", per_person=True, scopes={SCOPE_SYNC},
             description="Replace this instance's knowledge in the team store with the chunks sent."),
        Tool("kg/sync_status", sync_status, "read", per_person=True, scopes={SCOPE_SYNC},
             description="The commit this instance's last sync was built from."),
        Tool("kg/search", search, search_effect, per_person=True, scopes={SCOPE_READ},
             description="Search the team's curated knowledge; each hit names its instance."),
        Tool("kg/share", share, "write", scopes={SCOPE_ADMIN},
             description="Grant (expiring) or revoke (overriding) a share of an owner node."),
        Tool("kg/share_report", share_report, "read", scopes={SCOPE_ADMIN},
             description="Sharing rows that differ from the KG, and shares the ceiling withholds."),
        Tool("kg/team_remove", team_remove, "write", scopes={SCOPE_ADMIN},
             description="Remove a partner: its rows, its sync state and its tokens."),
    ]
    if owner_release_store is not None:
        catalog_effect = "external" if release_query_embed is not None else "read"
        tools.append(Tool("memory/search_published", catalog_search, catalog_effect, per_person=True, scopes={SCOPE_READ},
                          description="Search the owner's knowledge, skills and plans from one published release."))
    return tools


__all__ = ["SCOPE_ADMIN", "SCOPE_READ", "SCOPE_SYNC", "team_tools"]

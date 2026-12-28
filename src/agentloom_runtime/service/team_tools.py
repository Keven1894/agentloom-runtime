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

With ``spaces=`` (``kg.spaces``) every instance follows the same rules, the owner included: ``kg/search``
returns the caller's own items and what others shared with it, the admin scope opens nobody's private
items, ``kg/share`` and ``kg/share_report`` give way to these, and each works on the caller's own items:

========================  ========  ==========  =========================================================
``space/create``          write     kg:sync     make a group
``space/members``         write     kg:sync     add or remove members (an addition is previewed first)
``space/archive``         write     kg:sync     end a group
``space/assign``          write     kg:sync     share own items with a person, a group or the company, or
                                                make them private (a grant is previewed first)
``space/list``            read      kg:read     my groups, what I share, what is shared with me
``kg/read``               read      kg:read     the whole text of an item of mine, or of one shared with me
``space/audit``           read      kg:read     my changes and refusals
========================  ========  ==========  =========================================================

The caller's instance always comes from its token (``instance_for(principal)``, by default the
token's agent), never from the arguments. ``kg/sync``, ``kg/sync_status`` and ``kg/search`` are
per-person tools, so caller classes without per-person access (anonymous, service) are refused by
the policy before a handler runs.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any, Callable, Optional

from agentloom_runtime.kg import spaces as sharing
from agentloom_runtime.kg import team, words
from agentloom_runtime.memory.release_reader import owner_release_request, release_rows, released_query_vector
from agentloom_runtime.memory.release_store import ReleaseStore
from agentloom_runtime.service.auth import Principal
from agentloom_runtime.service.policy import Tool

TRUNCATED = "...(truncated)"  # what ``kg.sync.rebuild`` writes where it cuts a page of the owner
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
    spaces: sharing.Spaces | None = None,
) -> list[Tool]:
    """Expose team tools and, with an explicit release store, owner catalog search.

    ``spaces`` turns on per-item sharing with the same rules for every instance; ``shares`` is then unused.
    """
    if owner_release_store is not None and owner_search is not None:
        raise ValueError("A released catalog requires the version-aware owner search")
    index = index or team.TeamIndex(connect)

    def caller_instance(principal: Principal) -> str:
        instance = instance_for(principal)
        if not instance:
            raise PermissionError("this token names no instance")
        return instance

    def is_owner(principal: Principal) -> bool:
        if spaces is not None:  # the admin scope runs maintenance; it is not a way into others' items
            return instance_for(principal) == settings.owner_instance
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
                                    embed=team_embed, owner_search=owner_search, spaces=spaces,
                                    plan_rows=(lambda: release_rows(pinned, "plans")) if pinned is not None else None)
            if pinned is not None and pinned.manifest() is None:
                hits = [hit for hit in hits if hit["store"] not in ("l1.kg", "l1.plan")]
        limit = _bounded(args.get("max_content_chars"), 800, 0, 4000)
        results = []
        for h in hits:
            text = h.get("content") or ""
            if h["store"] == "l1.team":  # without the heading, which says what ``topic`` says
                heading, _, body = text.partition("\n\n")
                text = body or heading
            results.append({"instance_id": h["instance_id"], "store": h["store"], "id": h.get("id"),
                            "node_id": h.get("node_id"), "node_type": h.get("node_type"), "topic": h.get("topic"),
                            "score": h.get("score"), "excerpt": words.excerpt(query, text, limit),
                            # ``parts`` is not known for the owner's knowledge: then nobody may think that this is all
                            **({"kind": h["kind"], "whole": h.get("parts") == 1 and len(text) <= limit,
                                "audience": h["audience"]} if spaces is not None else {})})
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
        if spaces is not None:
            counts.update(spaces.forget(instance, actor=caller_instance(principal)))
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

    def own_items(instance: str, kind: str) -> dict[str, str]:
        """The caller's items in the store, by id, with a title for the preview."""
        if instance != settings.owner_instance:
            if kind != sharing.KG_NODE:
                return {}
            rows = with_conn(lambda conn: conn.execute(
                f"SELECT node_id, topic FROM {team.TEAM_TABLE} WHERE instance_id = ?", [instance]).fetchall())
            return {r["node_id"]: r["topic"] or "" for r in rows if r["node_id"]}
        if owner_release_store is not None:
            with owner_release_request(owner_release_store, settings.owner_instance) as pinned:
                if kind == sharing.PLAN_DOC:
                    return {r.payload["path"]: r.payload.get("title") or "" for r in pinned.rows("plans")}
                return {r.payload["node_id"]: r.payload.get("topic") or "" for r in pinned.rows("knowledge")
                        if r.payload.get("node_id")}
        if kind != sharing.KG_NODE:
            return {}
        rows = with_conn(lambda conn: conn.execute("SELECT node_id, topic FROM knowledge_embeddings").fetchall())
        return {r["node_id"]: r["topic"] or "" for r in rows if r["node_id"]}

    def item_of(owner: str, kind: str, item: str) -> Optional[dict[str, Any]]:
        """An item with its whole text, from the store its owner's items are in."""
        if owner != settings.owner_instance:
            return with_conn(lambda conn: team.read_item(conn, owner, item, longest=settings.max_content_chars)
                             ) if kind == sharing.KG_NODE else None
        title = "topic"
        if owner_release_store is not None:
            layer, key, title = (("plans", "path", "title") if kind == sharing.PLAN_DOC else ("knowledge", "node_id", "topic"))
            with owner_release_request(owner_release_store, owner) as pinned:
                rows = [r.payload for r in pinned.rows(layer) if r.payload.get(key) == item]  # in the order of their ids
                if pinned.manifest() is None:
                    return None
        elif kind == sharing.KG_NODE:
            rows = [r for r in with_conn(lambda conn: conn.execute(
                "SELECT node_id, node_type, topic, content FROM knowledge_embeddings WHERE node_id = ? ORDER BY id",
                [item]).fetchall()) if r["node_id"] == item]  # to MySQL "Plan" and "plan" are one name
        else:
            return None
        if not rows:
            return None
        first, parts = dict(rows[0]), [str(r["content"] or "").partition("\n\n") for r in rows]
        return {"node_type": first.get("node_type") or "plan", "topic": first.get(title),
                "text": "\n\n".join(body or heading for heading, _, body in parts),
                "truncated": parts[-1][2].endswith(TRUNCATED)}

    def read(args: dict, me: str) -> dict:
        """The caller's own item comes first; the same answer for an item that is not there and one that is not shared."""
        item, kind, wanted = (str(args.get(k) or "").strip() for k in ("item", "kind", "from"))
        kind = kind or sharing.KG_NODE
        visible = spaces.visible_to(me)
        found = {}
        for owner in [me, *sorted(o for o, k, i in visible if (k, i) == (kind, item))]:
            if wanted and owner != wanted:
                continue
            if owner == settings.owner_instance != me and kind == sharing.KG_NODE and team.shares_above_ceiling(
                    [item], settings.partner_ceiling):
                continue
            got = item_of(owner, kind, item)
            if got is not None:
                found[owner] = got
                if owner == me:
                    break
        if not found:
            raise sharing.SharingRefused("not_found", f"no item {item!r} of yours, and none that is shared with you"
                                         + (f" by {wanted}" if wanted else ""))
        if len(found) > 1:
            raise sharing.SharingRefused("several", f"{', '.join(found)} each share an item {item!r} with you; say whose you want")
        (owner, got), = found.items()
        mine = spaces.audiences_of(me) if owner == me else visible
        return {"instance_id": owner, "kind": kind, "item_id": item, **got,
                "audience": list(mine.get((owner, kind, item), ())) or ["private"]}

    def refusable(fn: Callable[[dict, str], dict]) -> Callable[[dict, Principal], dict]:
        def handler(args: dict, principal: Principal) -> dict:
            try:
                return {"success": True, **fn(args, caller_instance(principal))}
            except sharing.SharingRefused as exc:
                return {"success": False, "code": exc.code, "error": exc.message}
        return handler

    def names(value: Any) -> list[str]:
        return [str(v) for v in (value if isinstance(value, (list, tuple)) else [value] if value else [])]

    def under_ceiling(items: list[str]) -> None:
        above = team.shares_above_ceiling(items, settings.partner_ceiling)
        if above:
            raise sharing.SharingRefused("above_ceiling", "classified above what this team may read: " + ", ".join(
                f"{x['node_id']} ({x['tier']})" for x in above[:5]))

    def space_assign(args: dict, me: str) -> dict:
        kind, items = args.get("kind") or sharing.KG_NODE, names(args.get("items"))
        audience, remove = str(args.get("audience") or ""), bool(args.get("remove"))
        granting = not remove and audience.strip().lower() != sharing.PRIVATE
        days = args.get("expires_days")
        return spaces.assign(me, items, audience, kind=kind, remove=remove, note=args.get("note"),
                             expires_days=int(days) if days is not None else None, confirm=bool(args.get("confirm")),
                             known=own_items(me, kind) if granting and kind in sharing.KINDS else None,
                             check=under_ceiling if me == settings.owner_instance and kind == sharing.KG_NODE else None)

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
    if spaces is not None:
        def schema(required: tuple[str, ...] = (), **props: Any) -> dict:
            return {"type": "object", "additionalProperties": False, "required": list(required), "properties": props}

        text, flag = {"type": "string"}, {"type": "boolean", "default": False}
        many = {"type": "array", "items": {"type": "string"}}
        tools = [t for t in tools if t.name not in ("kg/share", "kg/share_report")] + [
            Tool("space/create", refusable(lambda a, me: spaces.create(me, a.get("name"), names(a.get("members")))),
                 "write", per_person=True, scopes={SCOPE_SYNC}, input_schema=schema(("name",), name=text, members=many),
                 description="Make a group. You are a member and the only one who can change who is in it."),
            Tool("space/members", refusable(lambda a, me: spaces.set_members(
                me, a.get("space"), add=names(a.get("add")), remove=names(a.get("remove")), confirm=bool(a.get("confirm")))),
                 "write", per_person=True, scopes={SCOPE_SYNC},
                 input_schema=schema(("space",), space=text, add=many, remove=many, confirm=flag),
                 description="Add or remove group members. An addition first returns what the new member will read; show "
                             "it to the person, then call again with confirm."),
            Tool("space/archive", refusable(lambda a, me: spaces.archive(me, a.get("space"))), "write", per_person=True,
                 scopes={SCOPE_SYNC}, input_schema=schema(("space",), space=text),
                 description="End a group you made. What was shared with it is no longer shared through it."),
            Tool("space/assign", refusable(space_assign), "write", per_person=True, scopes={SCOPE_SYNC},
                 input_schema=schema(("items", "audience"), items=many, audience=text,
                                     kind={"type": "string", "enum": list(sharing.KINDS), "default": sharing.KG_NODE},
                                     remove=flag, expires_days={"type": "integer", "minimum": 1}, note=text, confirm=flag),
                 description="Share your own items: audience is 'company', 'person:<instance>' or 'group:<name>'; "
                             "'private' takes everything back, remove takes one audience back. A grant first returns "
                             "the items and who will read them; show it to the person, then call again with confirm."),
            Tool("space/list", refusable(lambda a, me: spaces.overview(me)), "read", per_person=True, scopes={SCOPE_READ},
                 input_schema=schema(), description="Your groups, what you share with whom, and what is shared with you. "
                                                    "An item of yours that is not listed is private."),
            Tool("kg/read", refusable(read), "read", per_person=True, scopes={SCOPE_READ},
                 input_schema=schema(("item",), item=text, kind={"type": "string", "enum": list(sharing.KINDS),
                                                                 "default": sharing.KG_NODE}, **{"from": text}),
                 description="The whole text of one item: your own, or one that is shared with you. Of a search result that "
                             "is not whole: item is its node_id, kind its kind, from its instance_id. truncated: the "
                             "store itself holds only the beginning."),
            Tool("space/audit", refusable(lambda a, me: {"entries": spaces.audit(me, limit=_bounded(a.get("limit"), 50, 1, 500))}),
                 "read", per_person=True, scopes={SCOPE_READ}, input_schema=schema(limit={"type": "integer", "default": 50}),
                 description="Your sharing changes and refusals, newest first."),
        ]
    if owner_release_store is not None:
        catalog_effect = "external" if release_query_embed is not None else "read"
        tools.append(Tool("memory/search_published", catalog_search, catalog_effect, per_person=True, scopes={SCOPE_READ},
                          description="Search the owner's knowledge, skills and plans from one published release."))
    return tools


__all__ = ["SCOPE_ADMIN", "SCOPE_READ", "SCOPE_SYNC", "team_tools"]

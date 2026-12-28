"""Per-item sharing with the same rules for every instance (kg.spaces), on the local SQLite store.

The exit tests of the design: an unlabelled item is found by its owner only, the store's owner
included; a person, a group and the company each open it to exactly those readers; taking it back,
leaving a group and archiving one close it; a reader never learns about others' items or groups; and
when the labels cannot be read, everyone falls back to their own items.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from agentloom_runtime.db.migrate import apply_migrations
from agentloom_runtime.kg import retrieval, spaces, team
from agentloom_runtime.kg.spaces import SharingRefused, Spaces
from agentloom_runtime.memory import kg_index
from agentloom_runtime.memory.partition import set_partition_resolver
from agentloom_runtime.service import MemoryTokenStore, ServicePolicy, ToolService
from agentloom_runtime.service.team_tools import team_tools
from test_team_kg import C1, OWNER, SETTINGS, _owner_rows, call, chunks, conn, db, one_vec  # noqa: F401 - fixtures

TEAM = (OWNER, "alice", "bob")
AUD = "team-service"
NEVER = "salaries"


@pytest.fixture
def clock():
    class Clock:
        t = datetime(2027, 1, 15, 8, 0)

        def __call__(self):
            return self.t

    return Clock()


@pytest.fixture
def rules(db, conn, clock):  # noqa: F811
    for table in spaces.TABLES:
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    return Spaces(db, team=lambda: TEAM, now=clock, ttl_s=60,
                  refuse=lambda owner, kind, item: "never shared" if (owner, item) == (OWNER, NEVER) else None)


def seen(rules, reader):
    return {(owner, item) for owner, _kind, item in rules.visible_to(reader)}


def refused(code, fn, *args, **kwargs):
    with pytest.raises(SharingRefused) as exc:
        fn(*args, **kwargs)
    assert exc.value.code == code


# --- the rules ------------------------------------------------------------------------------------------


def test_nothing_is_shared_until_its_owner_says_so(rules):
    assert [seen(rules, who) for who in TEAM] == [set(), set(), set()]


def test_a_person_a_group_and_the_company_open_an_item_to_exactly_those_readers(rules):
    rules.create("alice", "Filing", ["bob"])
    rules.assign("alice", ["for-owner"], f"person:{OWNER}", confirm=True)
    rules.assign("alice", ["for-group"], "group:filing", confirm=True)
    rules.assign("alice", ["for-all"], "company", confirm=True)
    rules.assign(OWNER, ["from-owner"], "person:bob", confirm=True)
    assert seen(rules, OWNER) == {("alice", "for-owner"), ("alice", "for-all")}
    assert seen(rules, "bob") == {("alice", "for-group"), ("alice", "for-all"), (OWNER, "from-owner")}
    assert seen(rules, "alice") == set()
    assert rules.visible_to("bob")[("alice", "kg_node", "for-group")] == ("group:Filing",)
    assert rules.audiences_of("alice")[("alice", "kg_node", "for-owner")] == (f"person:{OWNER}",)


def test_a_grant_is_a_preview_until_confirmed(rules):
    out = rules.assign("alice", ["n1"], "company", known={"n1": "Tide gauges"})
    assert out["preview"] and out["readers"] == ["bob", OWNER]
    assert out["items"] == [{"item_id": "n1", "title": "Tide gauges"}]
    assert seen(rules, "bob") == set()


def test_taking_back_is_immediate_and_private_clears_every_audience(rules):
    for audience in ("company", "person:bob"):
        rules.assign("alice", ["n1"], audience, confirm=True)
    assert rules.assign("alice", ["n1"], "company", remove=True)["removed"] == 1
    assert seen(rules, OWNER) == set() and seen(rules, "bob") == {("alice", "n1")}
    assert rules.assign("alice", ["n1"], "private")["removed"] == 1
    assert seen(rules, "bob") == set()


def test_only_the_owner_of_an_item_can_label_it(rules):
    rules.assign("alice", ["n1"], "person:bob", confirm=True)
    # bob naming alice's item labels nothing of alice's: an item is always (its writer, its id)
    refused("not_your_item", rules.assign, "bob", ["n1"], "company", confirm=True, known={})
    rules.assign("bob", ["n1"], "private")
    assert seen(rules, "bob") == {("alice", "n1")} and seen(rules, OWNER) == set()


def test_an_expiring_grant_ends_by_itself(rules, clock):
    rules.assign("alice", ["n1"], "person:bob", expires_days=30, confirm=True)
    clock.t += timedelta(days=29)
    assert seen(rules, "bob") == {("alice", "n1")}
    clock.t += timedelta(days=1)
    assert seen(rules, "bob") == set()


def test_a_removed_member_loses_the_group_and_its_items_leave_with_it(rules):
    rules.create(OWNER, "Filing", ["alice", "bob"])
    for who in (OWNER, "alice"):
        rules.assign(who, [f"by-{who}"], "group:Filing", confirm=True)
    assert seen(rules, "bob") == {(OWNER, f"by-{OWNER}"), ("alice", "by-alice")}
    rules.set_members(OWNER, "Filing", remove=["alice"])
    assert seen(rules, "alice") == set() and seen(rules, "bob") == {(OWNER, f"by-{OWNER}")}


def test_adding_a_member_shows_what_they_will_read_first(rules):
    rules.create("alice", "Filing", [OWNER])
    rules.assign("alice", ["n1"], "group:Filing", confirm=True)
    out = rules.set_members("alice", "Filing", add=["bob"])
    assert out["preview"] and out["new_members_will_read"] == ["alice/n1"] and seen(rules, "bob") == set()
    rules.set_members("alice", "Filing", add=["bob"], confirm=True)
    assert seen(rules, "bob") == {("alice", "n1")}


def test_only_the_creator_manages_a_group_and_anyone_can_leave(rules):
    rules.create("alice", "Filing", ["bob"])
    refused("not_your_space", rules.set_members, "bob", "Filing", add=[OWNER], confirm=True)
    refused("not_your_space", rules.archive, "bob", "Filing")
    refused("creator_stays", rules.set_members, "alice", "Filing", remove=["alice"])
    assert rules.set_members("bob", "Filing", remove=["bob"])["members"] == ["alice"]


def test_an_archived_group_shares_nothing(rules):
    rules.create("alice", "Filing", ["bob"])
    rules.assign("alice", ["n1"], "group:Filing", confirm=True)
    rules.archive("alice", "Filing")
    assert seen(rules, "bob") == set() and rules.audiences_of("alice") == {}
    refused("unknown_space", rules.assign, "alice", ["n2"], "group:Filing", confirm=True)
    rules.create("alice", "Filing")  # the name is free again, with none of the old labels
    assert rules.audiences_of("alice") == {}


def test_a_group_one_is_not_in_looks_like_no_group(rules):
    sid = rules.create("alice", "Filing", ["bob"])["space_id"]
    for name in ("Filing", sid, "No such group"):
        refused("unknown_space", rules.assign, OWNER, ["n1"], f"group:{name}", confirm=True)
    assert rules.overview(OWNER) == {"spaces": [], "shared_by_me": [], "shared_with_me": []}
    assert rules.create(OWNER, "Filing")["name"] == "Filing"  # and does not betray itself through the name


def test_a_reader_is_not_told_who_else_reads_an_item(rules):
    rules.assign("alice", ["n1"], "person:bob", confirm=True)
    rules.assign("alice", ["n1"], f"person:{OWNER}", confirm=True)
    assert rules.visible_to("bob") == {("alice", "kg_node", "n1"): ("person:bob",)}


def test_items_a_deployment_never_shares_are_refused_and_withheld(rules, conn, clock):  # noqa: F811
    refused("never_shared", rules.assign, OWNER, [NEVER], "company", confirm=True)
    conn.execute(f"INSERT INTO {spaces.LABEL_TABLE} (owner_instance, item_kind, item_id, audience_kind, audience_id, "
                 "set_at) VALUES (?, 'kg_node', ?, 'company', '*', '2027-01-01 00:00:00.000')", [OWNER, NEVER])
    conn.commit()
    rules.invalidate()
    assert seen(rules, "alice") == set() and rules.audiences_of(OWNER) == {}


def test_unknown_people_and_malformed_requests_are_refused(rules):
    refused("unknown_instance", rules.assign, "alice", ["n1"], "person:mallory", confirm=True)
    refused("unknown_instance", rules.create, "alice", "Filing", ["mallory"])
    refused("own_item", rules.assign, "alice", ["n1"], "person:alice", confirm=True)
    refused("bad_audience", rules.assign, "alice", ["n1"], "everyone", confirm=True)
    refused("bad_items", rules.assign, "alice", [], "company", confirm=True)
    refused("bad_kind", rules.assign, "alice", ["n1"], "company", kind="conversation", confirm=True)
    refused("bad_expiry", rules.assign, "alice", ["n1"], "company", expires_days=0, confirm=True)
    refused("bad_name", rules.create, "alice", "  ")


def test_someone_outside_the_team_reads_nothing(rules):
    rules.assign("alice", ["n1"], "company", confirm=True)
    assert seen(rules, "mallory") == set()


def test_every_change_and_refusal_is_recorded_for_its_actor_only(rules):
    rules.assign("alice", ["n1"], "company", confirm=True)
    rules.assign("alice", ["n1"], "company")  # a preview changes nothing and is not a change
    refused("unknown_space", rules.assign, "alice", ["n1"], "group:x", confirm=True)
    log = rules.audit("alice")
    assert [(e["action"], e["outcome"]) for e in log] == [("share", "refused"), ("share", "done")]
    assert log[1]["detail"]["audience"] == "company:*" and rules.audit("bob") == []


def test_reading_fails_closed_and_does_not_reuse_old_labels(db, rules, clock):  # noqa: F811
    rules.assign("alice", ["n1"], "company", confirm=True)
    assert seen(rules, "bob") == {("alice", "n1")}
    rules._connect = lambda: (_ for _ in ()).throw(OSError("database is down"))
    clock.t += timedelta(seconds=61)
    assert seen(rules, "bob") == set()
    rules._connect = db
    assert seen(rules, "bob") == {("alice", "n1")}


def test_leaving_the_team_removes_every_trace_of_sharing(rules):
    rules.create("alice", "Filing", ["bob"])
    rules.create("bob", "Other", ["alice"])
    rules.assign("alice", ["n1"], "company", confirm=True)
    rules.assign("bob", ["n2"], "group:Filing", confirm=True)
    rules.assign("bob", ["n3"], "person:alice", confirm=True)
    rules.assign("bob", ["n4"], "company", confirm=True)
    assert rules.forget("alice", actor=OWNER) == {"labels_deleted": 3, "spaces_deleted": 1}
    assert seen(rules, OWNER) == {("bob", "n4")}
    assert [s["members"] for s in rules.overview("bob")["spaces"]] == [["bob"]]


# --- through the service ----------------------------------------------------------------------------------


def _resolver(node_id, source_file=None, topic=None, **_kw):
    return "team", "private_pii" if node_id == "secret-tier" else "internal_research"


@pytest.fixture
def service(db, conn, rules, monkeypatch):  # noqa: F811
    _owner_rows(conn, [(n, f"coastal sensors {n}", [1.0, 1.0, 1.0]) for n in ("methods", "glossary", "secret-tier", NEVER)])
    set_partition_resolver(_resolver)
    monkeypatch.setattr(retrieval, "embed_query", lambda q, model=None: [1.0, 1.0, 1.0])
    vec = lambda texts, model=None: [[1.0, 1.0, 1.0] for _ in texts]  # noqa: E731
    for who, node in (("alice", "kg:skill:a1"), ("bob", "kg:skill:b1")):
        team.sync_instance(conn, who, chunks(node), settings=SETTINGS, commit_sha=C1, embed=vec)
    store = MemoryTokenStore()
    svc = ToolService(team_tools(SETTINGS, connect=db, spaces=rules, token_store=store, audience=AUD, embed_texts=vec,
                                 embed_query=one_vec), ServicePolicy(mode="enforce", audience=AUD), store)
    tokens = {who: store.issue(who, "worker", AUD, scopes={"kg:sync", "kg:read"})[0] for who in ("alice", "bob")}
    tokens[OWNER] = store.issue(OWNER, "operator", AUD, scopes={"admin"})[0]
    tokens["other-admin"] = store.issue("alice", "operator", AUD, scopes={"admin"})[0]
    yield svc, tokens
    set_partition_resolver(None)
    kg_index.invalidate_kg_embedding_index()


def found(service, who):
    svc, tokens = service
    error, out = call(svc, "kg/search", {"query": "coastal sensors", "top_k": 20}, tokens[who])
    assert not error, out
    return {(r["instance_id"], r["node_id"]): r["audience"] for r in out["results"]}


def use(service, who, tool, **args):
    svc, tokens = service
    error, out = call(svc, tool, args, tokens[who])
    assert not error, out
    return out


def test_search_gives_the_store_owner_no_exception(service):
    assert {k[0] for k in found(service, OWNER)} == {OWNER}
    assert found(service, "alice") == {("alice", "a1"): ["private"]}
    assert found(service, "other-admin") == {("alice", "a1"): ["private"]}  # admin runs maintenance, nothing more


def test_sharing_through_the_tools_shows_up_in_search_with_its_audience(service):
    assert use(service, "alice", "space/assign", items=["a1"], audience=f"person:{OWNER}")["preview"] is True
    assert ("alice", "a1") not in found(service, OWNER)
    use(service, "alice", "space/assign", items=["a1"], audience=f"person:{OWNER}", confirm=True)
    assert found(service, OWNER)[("alice", "a1")] == [f"person:{OWNER}"]
    assert ("alice", "a1") not in found(service, "bob")
    assert found(service, "alice")[("alice", "a1")] == [f"person:{OWNER}"]
    use(service, OWNER, "space/create", name="Filing", members=["bob"])
    use(service, OWNER, "space/assign", items=["methods"], audience="group:Filing", confirm=True)
    assert found(service, "bob")[(OWNER, "methods")] == ["group:Filing"]
    assert (OWNER, "methods") not in found(service, "alice")


def test_the_tools_refuse_what_the_rules_or_the_ceiling_forbid(service):
    for who, items, audience, code in ((OWNER, [NEVER], "company", "never_shared"),
                                       (OWNER, ["secret-tier"], "company", "above_ceiling"),
                                       (OWNER, ["a1"], "company", "not_your_item"),
                                       ("alice", ["b1"], "company", "not_your_item")):
        out = use(service, who, "space/assign", items=items, audience=audience, confirm=True)
        assert (out["success"], out["code"]) == (False, code)
        assert use(service, who, "space/audit")["entries"][0] | {"at": None} == {
            "at": None, "action": "share", "target": items[0], "outcome": "refused", "detail": {"code": code}}
    assert use(service, OWNER, "space/assign", items=["secret-tier"], audience="private")["success"]


def test_a_preview_above_the_ceiling_is_refused_and_recorded(service):
    out = use(service, OWNER, "space/assign", items=["secret-tier"], audience="company")
    assert (out["success"], out["code"]) == (False, "above_ceiling")
    assert [e["outcome"] for e in use(service, OWNER, "space/audit")["entries"]] == ["refused"]


def test_an_item_is_read_whole_by_its_owner_and_its_readers_only(service, conn):  # noqa: F811
    def read(who, item, **more):
        out = use(service, who, "kg/read", item=item, **more)
        return (out["instance_id"], out["text"], out["audience"]) if out["success"] else out["code"]

    for who, item in (("alice", "a1"), ("bob", "b1"), (OWNER, "methods")):
        assert read(who, item)[0] == who and read(who, item)[2] == ["private"]
    unknown = use(service, "bob", "kg/read", item="zz")
    assert use(service, "bob", "kg/read", item="a1")["error"] == unknown["error"].replace("zz", "a1"), "no hint that it exists"
    assert read("bob", "a1", **{"from": "alice"}) == read("other-admin", "b1") == read(OWNER, "a1") == "not_found"

    use(service, "alice", "space/assign", items=["a1"], audience="person:bob", confirm=True)
    assert read("bob", "a1") == read("bob", "a1", **{"from": "alice"}) == (
        "alice", "knowledge about the coastal sensors (kg:skill:a1)", ["person:bob"])
    use(service, "alice", "space/assign", items=["a1"], audience="private")
    assert read("bob", "a1") == "not_found"

    # two people can use one id: the reader's own comes first, otherwise the reader says whose
    use(service, "alice", "space/assign", items=["a1"], audience="person:bob", confirm=True)
    use(service, OWNER, "space/assign", items=["methods"], audience="company", confirm=True)
    conn.execute("UPDATE team_kg_embeddings SET node_id = 'methods' WHERE instance_id = 'alice'")
    conn.execute("UPDATE sharing_label SET item_id = 'methods' WHERE owner_instance = 'alice'")
    conn.commit()
    use(service, "bob", "space/create", name="Any")  # a change through the tools, so that the labels are read again
    assert read("alice", "methods")[0] == "alice" and read("bob", "methods") == "several"
    assert read("bob", "methods", **{"from": OWNER})[0] == OWNER and read("bob", "methods", **{"from": "alice"})[0] == "alice"
    assert read("bob", "methods", **{"from": "zoe"}) == "not_found"


def test_a_search_says_what_kg_read_needs_for_the_rest(service):
    whole, cut = (use(service, "alice", "kg/search", query="coastal", **more)["results"][0] for more in ({}, {"max_content_chars": 9}))
    assert whole["whole"] and not cut["whole"] and cut["excerpt"].removeprefix("... ") in whole["excerpt"]
    got = use(service, "alice", "kg/read", item=cut["node_id"], kind=cut["kind"], **{"from": cut["instance_id"]})
    assert got["text"] == whole["excerpt"] and not got["truncated"]
    mine = use(service, OWNER, "kg/search", query="coastal")["results"][0]
    assert not mine["whole"], "how many rows an item of the owner has is not known here"


def test_an_item_of_the_owner_is_the_one_asked_for_and_says_when_it_was_cut(service, conn):  # noqa: F811
    conn.execute("UPDATE knowledge_embeddings SET content = ? WHERE node_id = 'methods'", ["Methods\n\n" + "x" * 50 + "\n\n...(truncated)"])
    conn.commit()
    assert use(service, OWNER, "kg/read", item="methods")["truncated"]
    assert not use(service, OWNER, "kg/read", item="glossary")["truncated"]
    assert use(service, OWNER, "kg/read", item="Methods")["code"] == "not_found"


def test_an_item_above_the_ceiling_is_not_read_either(service, conn):  # noqa: F811
    use(service, OWNER, "space/assign", items=["glossary"], audience="company", confirm=True)
    assert use(service, "alice", "kg/read", item="glossary")["success"]
    set_partition_resolver(lambda *a, **k: ("team", "private_pii"))  # classified higher after it was shared
    assert use(service, "alice", "kg/read", item="glossary")["code"] == "not_found"
    assert use(service, OWNER, "kg/read", item="glossary")["success"]


def test_the_older_sharing_tools_give_way(service):
    names = {t["name"] for t in service[0].tools_list()["tools"]}
    assert "space/assign" in names and not {"kg/share", "kg/share_report"} & names


def test_removing_a_partner_also_ends_its_sharing(service):
    use(service, "alice", "space/assign", items=["a1"], audience="company", confirm=True)
    assert use(service, OWNER, "kg/team_remove", instance="alice")["labels_deleted"] == 1


# --- plan documents and items that never leave the machine ----------------------------------------------------


def test_a_shared_plan_document_is_found_by_its_readers_only(db, rules):  # noqa: F811
    rows = [{"id": f"plan:{p}", "path": p, "title": p, "content": "coastal", "embedding": v} for p, v in (
        ("docs/plan/shared.md", [1.0, 1.0, 1.0]), ("docs/plan/shared.md", None), ("docs/plan/private.md", [1.0, 1.0, 1.0]),
        ("docs/plan/unembedded.md", None))]
    rules.assign(OWNER, [r["path"] for r in rows if "private" not in r["path"]], "person:alice", kind="plan_doc", confirm=True)

    def search(who):
        return [(h["store"], h["node_id"], h["kind"], h["parts"], h["audience"]) for h in team.search_team(
            "coastal", team.TeamView(who, False), settings=SETTINGS, index=team.TeamIndex(db), spaces=rules, embed=one_vec,
            owner_search=lambda *a, **k: [], plan_rows=lambda: rows)]

    assert search("alice") == [("l1.plan", "docs/plan/shared.md", "plan_doc", 2, ["person:alice"])] and search("bob") == []


def test_a_local_node_is_not_sent_and_not_shared(tmp_path, monkeypatch):
    from agentloom_runtime.kg.sync import rebuild

    kg_dir = tmp_path / "agents" / "knowledge-graphs"
    kg_dir.mkdir(parents=True)
    body = "A skill body long enough to be kept as a chunk by the extractor."
    (kg_dir / "domain-skills-graph.json").write_text(json.dumps({"skills": [
        {"id": "open", "name": "Open", "description": body},
        {"id": "kept", "name": "Kept", "description": body, "share": "local"}]}), encoding="utf-8")
    monkeypatch.setenv("AGENTLOOM_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(rebuild, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(rebuild, "KG_DIR", kg_dir)
    monkeypatch.setattr(rebuild, "EXTRACTORS", {"domain-skills": ("domain-skills-graph.json", rebuild.extract_domain_skills)})
    assert [c["node_id"] for c in team.collect_partner_chunks()] == ["open"]
    assert team.load_share_fields(kg_dir) == {} and team.load_local_only(kg_dir) == {"kept"}

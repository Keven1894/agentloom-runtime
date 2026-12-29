"""Who may read which item in a team of instances. The same rules hold for every instance.

An **item** is one knowledge node (``kg_node``) or one plan document (``plan_doc``). It has one owner,
the instance that wrote it, and zero or more **audiences**:

==================  ===============================================================
audience            who reads the item besides its owner
==================  ===============================================================
(none)              nobody: an item without a live label is private
``person:<id>``     that instance
``group:<name>``    the group's current members
``company``         every instance of the team
==================  ===============================================================

Rules
    Only the owner changes an item's audiences, and the owner always reads the item. The store's owner
    gets no exception: it does not find a partner's private items. A label names the item, not a version,
    so an edited item keeps its audiences. A label for a group is live only while the item's owner is a
    member. The group's creator decides who is in it; a member can leave.

Failure direction
    Reading fails closed: if the labels cannot be read, a reader gets its own items only. A grant shows
    what it would expose and writes nothing until it is called again with ``confirm``. Every change and
    every refusal is recorded in ``sharing_audit``.

What this does not do
    It decides what the service's tools return. Whoever administers the database can read its rows. An
    item that must not leave the machine carries ``"share": "local"`` on its KG node
    (``kg.team.collect_partner_chunks`` then leaves it out of the sync).
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping, Optional

from agentloom_runtime.db import dialect as sql_dialect
from agentloom_runtime.kg.team import check_instance_id

logger = logging.getLogger("agentloom.kg.spaces")

SPACE_TABLE = "sharing_space"
MEMBER_TABLE = "sharing_member"
LABEL_TABLE = "sharing_label"
AUDIT_TABLE = "sharing_audit"
TABLES = (SPACE_TABLE, MEMBER_TABLE, LABEL_TABLE, AUDIT_TABLE)

KG_NODE = "kg_node"
PLAN_DOC = "plan_doc"
KINDS = (KG_NODE, PLAN_DOC)

PERSON, GROUP, COMPANY = "person", "group", "company"
PRIVATE = "private"
ALL = "*"

MAX_ITEMS = 200
MAX_NAME_CHARS = 191
MAX_ITEM_ID_CHARS = 191

#: ``(owner_instance, item_kind, item_id)``
Item = tuple[str, str, str]


class SharingRefused(Exception):
    """A request the rules do not allow. ``code`` is stable; the message says what to do."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class _State:
    spaces: Mapping[str, dict[str, Any]]
    members: Mapping[str, frozenset[str]]
    labels: tuple[dict[str, Any], ...]
    team: Optional[frozenset[str]]


def _stamp(value: datetime) -> str:
    return value.isoformat(sep=" ", timespec="milliseconds")


def _when(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("T", " ")[:26])


def _name(value: Any) -> str:
    name = " ".join(str(value or "").split())
    if not name or len(name) > MAX_NAME_CHARS:
        raise SharingRefused("bad_name", f"a group needs a name of at most {MAX_NAME_CHARS} characters")
    return name


class Spaces:
    """The sharing rules over one store.

    ``connect``   opens a connection.
    ``team``      the current instances of the team. With it, only they can be named, and only they read
                  shared items; without it, any well-formed instance id is accepted.
    ``refuse``    ``(owner_instance, item_kind, item_id) -> reason or None``: items a deployment never
                  shares. It is asked again on every read, so a rule added later also covers old labels.
    ``ttl_s``     how long another process may keep serving a label that was just removed.
    """

    def __init__(self, connect: Callable[[], Any], *, team: Optional[Callable[[], Iterable[str]]] = None,
                 refuse: Optional[Callable[[str, str, str], Optional[str]]] = None, ttl_s: float = 60.0,
                 now: Callable[[], datetime] = datetime.now):
        self._connect = connect
        self._team = team
        self._refuse = refuse or (lambda owner, kind, item_id: None)
        self.ttl_s = ttl_s
        self._now = now
        self._lock = threading.Lock()
        self._loaded_at: Optional[datetime] = None
        self._state: Optional[_State] = None

    # --- reading -----------------------------------------------------------------------------------

    def invalidate(self) -> None:
        with self._lock:
            self._loaded_at = None

    def _load(self, conn: Any) -> _State:
        for table in TABLES:
            if not sql_dialect.table_exists(conn, table):
                raise SharingRefused("not_installed", f"table {table} is missing; apply the 'team' migrations")
        spaces = {r["space_id"]: dict(r) for r in conn.execute(
            f"SELECT space_id, owner_instance, name, created_at, archived_at FROM {SPACE_TABLE}").fetchall()}
        members: dict[str, set[str]] = {}
        for r in conn.execute(f"SELECT space_id, member_instance FROM {MEMBER_TABLE}").fetchall():
            members.setdefault(r["space_id"], set()).add(r["member_instance"])
        labels = tuple(dict(r) for r in conn.execute(
            f"SELECT owner_instance, item_kind, item_id, audience_kind, audience_id, note, set_by, set_at, expires_at "
            f"FROM {LABEL_TABLE}").fetchall())
        team = frozenset(self._team()) if self._team is not None else None
        return _State(spaces, {k: frozenset(v) for k, v in members.items()}, labels, team)

    def _current(self) -> _State:
        with self._lock:
            now = self._now()
            if self._state is None or self._loaded_at is None or (now - self._loaded_at).total_seconds() > self.ttl_s:
                self._state = None  # a failed reload must not leave old labels in force
                conn = self._connect()
                try:
                    self._state = self._load(conn)
                finally:
                    conn.close()
                self._loaded_at = now
            return self._state

    def _live(self, state: _State, label: Mapping[str, Any]) -> bool:
        """The label has not expired, and its group exists with the item's owner in it."""
        expires = _when(label["expires_at"])
        if expires is not None and expires <= self._now():
            return False
        if label["audience_kind"] == GROUP:
            space = state.spaces.get(label["audience_id"])
            return (space is not None and not space["archived_at"]
                    and label["owner_instance"] in state.members.get(label["audience_id"], ()))
        return label["audience_kind"] in (PERSON, COMPANY)

    @staticmethod
    def _reaches(state: _State, label: Mapping[str, Any], reader: str) -> bool:
        kind, target = label["audience_kind"], label["audience_id"]
        if kind == GROUP:
            return reader in state.members.get(target, ())
        return kind == COMPANY or (kind == PERSON and target == reader)

    @staticmethod
    def _audience(state: _State, label: Mapping[str, Any]) -> str:
        if label["audience_kind"] == COMPANY:
            return COMPANY
        if label["audience_kind"] == GROUP:
            space = state.spaces.get(label["audience_id"]) or {}
            return f"{GROUP}:{space.get('name') or label['audience_id']}"
        return f"{PERSON}:{label['audience_id']}"

    def visible_to(self, reader: str) -> dict[Item, tuple[str, ...]]:
        """Other instances' items ``reader`` may read, each with the audiences that let it in.

        Empty when the labels cannot be read. The audiences never name another person the item was
        shared with.
        """
        try:
            state = self._current()
            if state.team is not None and reader not in state.team:
                return {}
            out: dict[Item, list[str]] = {}
            for label in state.labels:
                owner = label["owner_instance"]
                item = (owner, label["item_kind"], label["item_id"])
                if (owner == reader or not self._live(state, label) or not self._reaches(state, label, reader)
                        or (state.team is not None and owner not in state.team) or self._refuse(*item)):
                    continue
                out.setdefault(item, []).append(self._audience(state, label))
            return {item: tuple(sorted(set(names))) for item, names in out.items()}
        except Exception:  # noqa: BLE001 - fail closed: the reader keeps its own items
            logger.exception("sharing labels cannot be read; %s gets its own items only", reader)
            return {}

    def audiences_of(self, owner: str) -> dict[Item, tuple[str, ...]]:
        """The owner's shared items and their live audiences. An item not listed is private."""
        state = self._current()
        out: dict[Item, list[str]] = {}
        for label in state.labels:
            item = (owner, label["item_kind"], label["item_id"])
            if label["owner_instance"] == owner and self._live(state, label) and not self._refuse(*item):
                out.setdefault(item, []).append(self._audience(state, label))
        return {item: tuple(sorted(set(names))) for item, names in out.items()}

    def overview(self, reader: str) -> dict[str, Any]:
        """The groups ``reader`` is in, what it shares and what is shared with it."""
        state = self._current()
        labels = [x for x in state.labels if x["owner_instance"] == reader and self._live(state, x)]
        return {
            "spaces": [{"space_id": sid, "name": s["name"], "created_by": s["owner_instance"],
                        "members": sorted(state.members.get(sid, ()))}
                       for sid, s in sorted(state.spaces.items(), key=lambda kv: str(kv[1]["name"]))
                       if not s["archived_at"] and reader in state.members.get(sid, ())],
            "shared_by_me": [{"kind": x["item_kind"], "item_id": x["item_id"], "audience": self._audience(state, x),
                              "audience_id": x["audience_id"], "expires_at": str(x["expires_at"]) if x["expires_at"] else None, "note": x["note"]}
                             for x in sorted(labels, key=lambda x: (x["item_id"], x["audience_kind"]))],
            "shared_with_me": [{"owner": o, "kind": k, "item_id": i, "audience": list(names)}
                               for (o, k, i), names in sorted(self.visible_to(reader).items())],
        }

    def audit(self, actor: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """The actor's own changes and refusals, newest first."""
        conn = self._connect()
        try:
            rows = conn.execute(f"SELECT at, action, target, outcome, detail FROM {AUDIT_TABLE} WHERE actor = ? "
                                "ORDER BY id DESC LIMIT ?", [actor, max(1, min(int(limit), 500))]).fetchall()
        finally:
            conn.close()
        return [{"at": str(r["at"]), "action": r["action"], "target": r["target"], "outcome": r["outcome"],
                 "detail": json.loads(r["detail"]) if r["detail"] else None} for r in rows]

    # --- changing ----------------------------------------------------------------------------------

    def _record(self, conn: Any, actor: str, action: str, target: str, outcome: str, detail: Any = None) -> None:
        conn.execute(f"INSERT INTO {AUDIT_TABLE} (at, actor, action, target, outcome, detail) VALUES (?, ?, ?, ?, ?, ?)",
                     [_stamp(self._now()), actor, action, target[:255], outcome,
                      json.dumps(detail, ensure_ascii=False, sort_keys=True) if detail is not None else None])

    def _change(self, actor: str, action: str, target: str, run: Callable[[Any, _State], Any]) -> Any:
        """Run one change against fresh labels and commit it with its audit row; record a refusal."""
        check_instance_id(actor)
        return sql_dialect.retry_deadlock(lambda: self._change_once(actor, action, target, run))

    def _change_once(self, actor: str, action: str, target: str, run: Callable[[Any, _State], Any]) -> Any:
        conn = self._connect()
        try:
            try:
                out = run(conn, self._load(conn))
                conn.commit()
                return out
            except SharingRefused as exc:
                conn.rollback()
                if exc.code != "not_installed":
                    self._record(conn, actor, action, target, "refused", {"code": exc.code})
                    conn.commit()
                raise
            except BaseException:
                conn.rollback()
                raise
        finally:
            conn.close()
            self.invalidate()

    def _instance(self, state: _State, value: Any) -> str:
        try:
            instance = check_instance_id(value)
        except ValueError as exc:
            raise SharingRefused("bad_instance", str(exc)) from None
        if state.team is not None and instance not in state.team:
            raise SharingRefused("unknown_instance", f"{instance} is not in the team")
        return instance

    @staticmethod
    def _space(state: _State, actor: str, value: Any) -> dict[str, Any]:
        """A group the actor is in, by id or by name. Another group and an unknown one look the same."""
        wanted = " ".join(str(value or "").split())
        mine = [s for sid, s in state.spaces.items()
                if not s["archived_at"] and actor in state.members.get(sid, ())]
        found = [s for s in mine if s["space_id"] == wanted] or [
            s for s in mine if str(s["name"]).casefold() == wanted.casefold()]
        if not found:
            raise SharingRefused("unknown_space", f"you are in no group called {wanted!r}")
        if len(found) > 1:
            raise SharingRefused("ambiguous_space", "several of your groups have that name; use the id: "
                                 + ", ".join(sorted(s["space_id"] for s in found)))
        return found[0]

    def create(self, actor: str, name: str, members: Iterable[str] = ()) -> dict[str, Any]:
        """Make a group. The creator is a member and the only one who can change who is in it."""
        def run(conn: Any, state: _State) -> dict[str, Any]:
            label = _name(name)
            people = {self._instance(state, actor)} | {self._instance(state, m) for m in members}
            if any(str(s["name"]).casefold() == label.casefold() and not s["archived_at"]
                   and actor in state.members.get(sid, ()) for sid, s in state.spaces.items()):
                raise SharingRefused("name_taken", f"you are already in a group called {label!r}")
            sid, at = f"grp_{secrets.token_hex(6)}", _stamp(self._now())
            conn.execute(f"INSERT INTO {SPACE_TABLE} (space_id, owner_instance, name, created_at) VALUES (?, ?, ?, ?)",
                         [sid, actor, label, at])
            for person in sorted(people):
                conn.execute(f"INSERT INTO {MEMBER_TABLE} (space_id, member_instance, added_by, added_at) "
                             "VALUES (?, ?, ?, ?)", [sid, person, actor, at])
            self._record(conn, actor, "create", sid, "done", {"name": label, "members": sorted(people)})
            return {"space_id": sid, "name": label, "members": sorted(people)}

        return self._change(actor, "create", str(name or "")[:200], run)

    def set_members(self, actor: str, space: str, *, add: Iterable[str] = (), remove: Iterable[str] = (),
                    confirm: bool = False) -> dict[str, Any]:
        """Add or remove members. A new member reads everything the group already shares, whoever wrote it,
        so an addition is previewed first. Without being the creator, a member can only remove itself."""
        add, remove = list(add), list(remove)

        def run(conn: Any, state: _State) -> dict[str, Any]:
            found = self._space(state, actor, space)
            sid, before = found["space_id"], state.members.get(found["space_id"], frozenset())
            joining = {self._instance(state, m) for m in add} - before
            leaving = {str(m) for m in remove} & before
            if actor != found["owner_instance"] and (joining or leaving != {actor}):
                raise SharingRefused("not_your_space", f"only {found['owner_instance']} changes who is in this group")
            if found["owner_instance"] in leaving:
                raise SharingRefused("creator_stays", "the creator cannot leave; archive the group instead")
            after = sorted((before | joining) - leaving)
            opens = sorted({f"{x['owner_instance']}/{x['item_id']}" for x in state.labels
                            if x["audience_kind"] == GROUP and x["audience_id"] == sid and self._live(state, x)})
            out = {"space_id": sid, "name": found["name"], "members": after, "joining": sorted(joining),
                   "leaving": sorted(leaving)}
            if joining and not confirm:
                return {**out, "preview": True, "new_members_will_read": opens}
            at = _stamp(self._now())
            for person in sorted(joining):
                conn.execute(f"INSERT INTO {MEMBER_TABLE} (space_id, member_instance, added_by, added_at) "
                             "VALUES (?, ?, ?, ?)", [sid, person, actor, at])
            for person in sorted(leaving):
                conn.execute(f"DELETE FROM {MEMBER_TABLE} WHERE space_id = ? AND member_instance = ?", [sid, person])
            self._record(conn, actor, "members", sid, "done", {"add": sorted(joining), "remove": sorted(leaving)})
            return {**out, "preview": False}

        return self._change(actor, "members", str(space or "")[:200], run)

    def archive(self, actor: str, space: str) -> dict[str, Any]:
        """End a group: its labels stop at once. The items stay with their owners."""
        def run(conn: Any, state: _State) -> dict[str, Any]:
            found = self._space(state, actor, space)
            if actor != found["owner_instance"]:
                raise SharingRefused("not_your_space", f"only {found['owner_instance']} can archive this group")
            conn.execute(f"UPDATE {SPACE_TABLE} SET archived_at = ? WHERE space_id = ?",
                         [_stamp(self._now()), found["space_id"]])
            conn.execute(f"DELETE FROM {LABEL_TABLE} WHERE audience_kind = ? AND audience_id = ?",
                         [GROUP, found["space_id"]])
            self._record(conn, actor, "archive", found["space_id"], "done", {"name": found["name"]})
            return {"space_id": found["space_id"], "name": found["name"], "archived": True}

        return self._change(actor, "archive", str(space or "")[:200], run)

    def _target(self, state: _State, actor: str, audience: Any) -> tuple[str, str, list[str]]:
        """``(kind, id, who reads it)`` of an audience as the actor names it."""
        kind, _, target = str(audience or "").strip().partition(":")
        kind = kind.strip().lower()
        if kind == COMPANY and not target:
            return COMPANY, ALL, sorted((state.team or frozenset()) - {actor}) or [ALL]
        if kind == GROUP:
            found = self._space(state, actor, target)
            return GROUP, found["space_id"], sorted(state.members[found["space_id"]] - {actor})
        if kind == PERSON:
            person = self._instance(state, target.strip())
            if person == actor:
                raise SharingRefused("own_item", "you always read your own items")
            return PERSON, person, [person]
        raise SharingRefused("bad_audience", "the audience is 'company', 'person:<instance>', 'group:<name>' or 'private'")

    def assign(self, actor: str, items: Iterable[str], audience: str, *, kind: str = KG_NODE, remove: bool = False,
               expires_days: Optional[int] = None, note: Optional[str] = None, confirm: bool = False,
               known: Optional[Mapping[str, str]] = None,
               check: Optional[Callable[[list[str]], None]] = None) -> dict[str, Any]:
        """Share the actor's own items with an audience, or take that audience away.

        ``private`` removes every audience. Taking away needs no confirmation. ``known`` maps the actor's
        existing item ids to titles; with it, an id that is not there is refused, and the preview names
        each item. ``check`` sees the items of a grant last and raises ``SharingRefused`` to stop it, so its
        refusal is recorded like the others.
        """
        wanted = list(dict.fromkeys(str(i or "").strip() for i in items))

        def run(conn: Any, state: _State) -> dict[str, Any]:
            if kind not in KINDS:
                raise SharingRefused("bad_kind", f"kind must be one of {KINDS}")
            if not wanted or len(wanted) > MAX_ITEMS or any(not i or len(i) > MAX_ITEM_ID_CHARS for i in wanted):
                raise SharingRefused("bad_items", f"name 1 to {MAX_ITEMS} items by id")
            if str(audience or "").strip().lower() == PRIVATE:
                gone = sum(1 for x in state.labels if x["owner_instance"] == actor and x["item_kind"] == kind
                           and x["item_id"] in set(wanted))
                for item in wanted:
                    conn.execute(f"DELETE FROM {LABEL_TABLE} WHERE owner_instance = ? AND item_kind = ? AND item_id = ?",
                                 [actor, kind, item])
                self._record(conn, actor, "private", ", ".join(wanted), "done", {"kind": kind, "items": wanted})
                return {"items": wanted, "audience": PRIVATE, "removed": gone, "preview": False}
            target_kind, target_id, readers = self._target(state, actor, audience)
            key = [actor, kind]
            if remove:
                gone = 0
                for item in wanted:
                    gone += sum(1 for x in state.labels if (x["owner_instance"], x["item_kind"], x["item_id"],
                                                            x["audience_kind"], x["audience_id"])
                                == (actor, kind, item, target_kind, target_id))
                    conn.execute(f"DELETE FROM {LABEL_TABLE} WHERE owner_instance = ? AND item_kind = ? AND item_id = ? "
                                 "AND audience_kind = ? AND audience_id = ?", key + [item, target_kind, target_id])
                self._record(conn, actor, "unshare", ", ".join(wanted), "done",
                             {"kind": kind, "items": wanted, "audience": f"{target_kind}:{target_id}"})
                return {"items": wanted, "audience": audience, "removed": gone, "preview": False}
            if known is not None:
                missing = [i for i in wanted if i not in known]
                if missing:
                    raise SharingRefused("not_your_item", "not among your items in the store: " + ", ".join(missing[:5]))
            for item in wanted:
                reason = self._refuse(actor, kind, item)
                if reason:
                    raise SharingRefused("never_shared", reason)
            if check is not None:
                check(wanted)
            if expires_days is not None and int(expires_days) < 1:
                raise SharingRefused("bad_expiry", "expires_days must be at least 1")
            expires = _stamp(self._now() + timedelta(days=int(expires_days))) if expires_days is not None else None
            out = {"items": [{"item_id": i, "title": (known or {}).get(i)} for i in wanted], "audience": audience,
                   "readers": readers, "expires_at": expires}
            if not confirm:
                return {**out, "preview": True}
            at = _stamp(self._now())
            for item in wanted:
                conn.execute(f"DELETE FROM {LABEL_TABLE} WHERE owner_instance = ? AND item_kind = ? AND item_id = ? "
                             "AND audience_kind = ? AND audience_id = ?", key + [item, target_kind, target_id])
                conn.execute(f"INSERT INTO {LABEL_TABLE} (owner_instance, item_kind, item_id, audience_kind, audience_id, "
                             "note, set_by, set_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             key + [item, target_kind, target_id, (str(note)[:512] if note else None), actor, at, expires])
            self._record(conn, actor, "share", ", ".join(wanted), "done",
                         {"kind": kind, "items": wanted, "audience": f"{target_kind}:{target_id}", "expires_at": expires})
            return {**out, "preview": False}

        return self._change(actor, "share", ", ".join(wanted)[:200], run)

    def forget(self, instance: str, *, actor: str) -> dict[str, int]:
        """An instance left the team: drop its labels, labels naming it, its memberships and its groups."""
        def run(conn: Any, state: _State) -> dict[str, int]:
            own = [sid for sid, s in state.spaces.items() if s["owner_instance"] == instance]
            labels = [x for x in state.labels if x["owner_instance"] == instance
                      or (x["audience_kind"] == PERSON and x["audience_id"] == instance)
                      or (x["audience_kind"] == GROUP and x["audience_id"] in own)]
            conn.execute(f"DELETE FROM {LABEL_TABLE} WHERE owner_instance = ? OR (audience_kind = ? AND audience_id = ?)",
                         [instance, PERSON, instance])
            for sid in own:
                conn.execute(f"DELETE FROM {LABEL_TABLE} WHERE audience_kind = ? AND audience_id = ?", [GROUP, sid])
                conn.execute(f"DELETE FROM {MEMBER_TABLE} WHERE space_id = ?", [sid])
                conn.execute(f"DELETE FROM {SPACE_TABLE} WHERE space_id = ?", [sid])
            conn.execute(f"DELETE FROM {MEMBER_TABLE} WHERE member_instance = ?", [instance])
            self._record(conn, actor, "forget", instance, "done", {"labels": len(labels), "spaces": len(own)})
            return {"labels_deleted": len(labels), "spaces_deleted": len(own)}

        return self._change(actor, "forget", instance, run)


__all__ = ["ALL", "AUDIT_TABLE", "COMPANY", "GROUP", "KG_NODE", "KINDS", "LABEL_TABLE", "MEMBER_TABLE", "PERSON",
           "PLAN_DOC", "PRIVATE", "SPACE_TABLE", "TABLES", "Item", "SharingRefused", "Spaces"]

"""The store catalog: which stores exist, who may search them, and which intents use them.

A JSON file in the instance (``agents/retrieval/retrieval-catalog.json`` by
default)::

    {
      "version": 1,
      "scope_default": "legal_set",
      "merge_order": ["l1.kg", "l1.docs", "l2.messages", "l3.plans"],      (optional)
      "callers": {"domain": {"default_partition": {"max_visibility": "internal_ops"}}},  (optional)
      "entries": [
        {"id": "l1.kg", "allowed_callers": ["builder", "domain"], "partitioned": true, ...},
        {"id": "l2.messages", "allowed_callers": ["builder", "domain"], "scoped": true, ...},
        {"id": "l2.state", "allowed_callers": ["builder", "domain"], "kind": "state", ...}
      ],
      "intent_routes": {"answer_question": {"standard": {"domain": ["l1.kg", "l2.messages"], ...}}}
    }

Store ids, caller classes, intents and budgets come from the file, not from code.
Validation fails closed: a store with no allowed callers, a route that names an
unknown store or a store its caller may not use, or an unknown ``scope_default``
stops loading. Other entry fields (summaries, tools, authority) are kept as
``Store.raw`` for the instance's own use.

Per-store flags:

- ``scoped`` (default false): the store holds per-person data (messages, tasks).
  It is searched only when the caller has a viewer; otherwise it is reported in
  ``missing_layers`` as ``unscoped``.
- ``partitioned`` (default false): the store is filtered by a partition
  (visibility and categories). Searchers receive the caller's partition, or the
  caller class's ``default_partition`` from this file.
- ``kind`` (default ``items``): ``state`` stores return structured state that is
  not merged with the ranked items (the host turns it into pinned rows).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from agentloom_runtime.retrieval.policy import Partition

DEFAULT_RELPATH = Path("agents") / "retrieval" / "retrieval-catalog.json"
STORE_KINDS = ("items", "state")


class CatalogError(ValueError):
    """The catalog file is missing, unreadable, or disagrees with itself."""


@dataclass(frozen=True)
class Store:
    id: str
    allowed_callers: tuple[str, ...]
    scoped: bool = False
    partitioned: bool = False
    kind: str = "items"
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class CallerClass:
    name: str
    default_partition: Optional[Partition] = None


@dataclass(frozen=True)
class StoreCatalog:
    stores: Mapping[str, Store]
    routes: Mapping[str, Mapping[str, Mapping[str, tuple[str, ...]]]]
    callers: Mapping[str, CallerClass]
    merge_order: tuple[str, ...]
    scope_default: str = "legal_set"

    # -- loading -------------------------------------------------------------------

    @classmethod
    def load(cls, path: Path | str) -> "StoreCatalog":
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise CatalogError(f"no retrieval catalog at {path}") from exc
        except (OSError, ValueError) as exc:
            raise CatalogError(f"{path}: not readable JSON ({exc})") from exc
        return cls.from_dict(data, where=str(path))

    @classmethod
    def for_instance(cls, root: Path | str, relpath: Optional[str] = None) -> "StoreCatalog":
        """The catalog of an instance: ``relpath`` (e.g. from the manifest) or the default location."""
        return cls.load(Path(root) / (relpath or DEFAULT_RELPATH))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "catalog") -> "StoreCatalog":
        if not isinstance(data, Mapping):
            raise CatalogError(f"{where}: must be a JSON object")
        scope_default = data.get("scope_default", "legal_set")
        if scope_default != "legal_set":
            raise CatalogError(f"{where}: scope_default must be 'legal_set', not {scope_default!r}")

        entries = data.get("entries")
        if not isinstance(entries, list) or not entries:
            raise CatalogError(f"{where}: 'entries' must be a non-empty list")
        stores: dict[str, Store] = {}
        for entry in entries:
            if not isinstance(entry, Mapping) or not isinstance(entry.get("id"), str) or not entry["id"]:
                raise CatalogError(f"{where}: every entry needs a string 'id'")
            sid = entry["id"]
            if sid in stores:
                raise CatalogError(f"{where}: duplicate store id {sid!r}")
            allowed = entry.get("allowed_callers")
            if not isinstance(allowed, list) or not allowed or not all(isinstance(c, str) and c for c in allowed):
                raise CatalogError(f"{where}: {sid} needs a non-empty 'allowed_callers' list")
            kind = entry.get("kind", "items")
            if kind not in STORE_KINDS:
                raise CatalogError(f"{where}: {sid} has unknown kind {kind!r}; want one of {STORE_KINDS}")
            for flag in ("scoped", "partitioned"):
                if flag in entry and not isinstance(entry[flag], bool):
                    raise CatalogError(f"{where}: {sid}.{flag} must be true or false")
            stores[sid] = Store(sid, tuple(allowed), bool(entry.get("scoped", False)),
                                bool(entry.get("partitioned", False)), kind, dict(entry))

        routes_raw = data.get("intent_routes")
        if not isinstance(routes_raw, Mapping) or not routes_raw:
            raise CatalogError(f"{where}: 'intent_routes' must be a non-empty object")
        routes: dict[str, dict[str, dict[str, tuple[str, ...]]]] = {}
        caller_names: set[str] = {c for s in stores.values() for c in s.allowed_callers}
        for intent, budgets in routes_raw.items():
            if not isinstance(budgets, Mapping) or not budgets:
                raise CatalogError(f"{where}: intent {intent!r} needs budgets")
            for budget, by_caller in budgets.items():
                if not isinstance(by_caller, Mapping) or not by_caller:
                    raise CatalogError(f"{where}: {intent}/{budget} needs callers")
                for caller, ids in by_caller.items():
                    if not isinstance(ids, list) or not ids:
                        raise CatalogError(f"{where}: empty route {intent}/{budget}/{caller}")
                    unknown = [i for i in ids if i not in stores]
                    if unknown:
                        raise CatalogError(f"{where}: unknown ids {unknown} in {intent}/{budget}/{caller}")
                    illegal = [i for i in ids if caller not in stores[i].allowed_callers]
                    if illegal:
                        raise CatalogError(f"{where}: {caller} may not use {illegal} ({intent}/{budget})")
                    routes.setdefault(intent, {}).setdefault(budget, {})[caller] = tuple(ids)
                    caller_names.add(caller)

        callers: dict[str, CallerClass] = {name: CallerClass(name) for name in caller_names}
        for name, spec in (data.get("callers") or {}).items():
            if name not in caller_names:
                raise CatalogError(f"{where}: 'callers' names {name!r}, which no store or route uses")
            part = (spec or {}).get("default_partition")
            callers[name] = CallerClass(name, Partition.from_dict(part) if part is not None else None)

        order = data.get("merge_order")
        if order is None:
            order = [sid for sid, s in stores.items() if s.kind == "items"]
        if not isinstance(order, list) or [i for i in order if i not in stores]:
            raise CatalogError(f"{where}: 'merge_order' must list known store ids")
        return cls(stores, routes, callers, tuple(order), scope_default)

    # -- queries ---------------------------------------------------------------------

    def legal_set(self, intent: str, budget: str, caller_class: str) -> list[str]:
        """Store ids this caller class may search for the intent at this budget, in route order."""
        try:
            return list(self.routes[intent][budget][caller_class])
        except KeyError as exc:
            raise CatalogError(
                f"no route for intent={intent!r} budget={budget!r} caller={caller_class!r}") from exc

    def default_partition(self, caller_class: str) -> Optional[Partition]:
        spec = self.callers.get(caller_class)
        return spec.default_partition if spec else None

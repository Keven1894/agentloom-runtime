"""Federated retrieval across an instance's memory stores (G3).

Build a ``StoreCatalog`` from the instance's catalog file, a ``Caller`` from
authentication, a ``RetrievalSettings`` once, and ``StoreAdapter``s for the stores
this process can search; then call ``federated_search``. See ``federate`` for the
pipeline and ``catalog`` for the file format. ``deep`` answers from fully expanded
sources on top of it, with a ``Reader`` from ``readers``.
"""

from agentloom_runtime.retrieval.catalog import CatalogError, CallerClass, Store, StoreCatalog
from agentloom_runtime.retrieval.deep import (
    DeepSettings,
    Expander,
    Expansion,
    QueryHelper,
    Reader,
    deep_retrieve,
    expand_sources,
)
from agentloom_runtime.retrieval.federate import (
    UNSCOPED,
    FederationHooks,
    SearchContext,
    StoreAdapter,
    StoreUnavailable,
    federated_search,
    map_stores,
    merge_items,
)
from agentloom_runtime.retrieval.fuse import RRF_K, current_first, fuse, round_robin, temporal_tiebreak
from agentloom_runtime.retrieval.policy import Caller, Partition
from agentloom_runtime.retrieval.rerank import (
    HttpCrossEncoder,
    RerankReport,
    Reranker,
    cascade_rerank_rows,
    rerank_rows,
)
from agentloom_runtime.retrieval.settings import RetrievalSettings

__all__ = [
    "CatalogError", "CallerClass", "Store", "StoreCatalog",
    "UNSCOPED", "FederationHooks", "SearchContext", "StoreAdapter", "StoreUnavailable",
    "federated_search", "map_stores", "merge_items",
    "RRF_K", "current_first", "fuse", "round_robin", "temporal_tiebreak",
    "Caller", "Partition",
    "HttpCrossEncoder", "RerankReport", "Reranker", "cascade_rerank_rows", "rerank_rows",
    "RetrievalSettings",
    "DeepSettings", "Expander", "Expansion", "QueryHelper", "Reader", "deep_retrieve", "expand_sources",
]

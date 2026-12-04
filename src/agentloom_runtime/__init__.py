"""AgentLoom Runtime — production-side memory and retrieval for deployed agents."""

from importlib import metadata as _metadata

from agentloom_runtime.db import DatabaseSettings, connect, get_database_settings
from agentloom_runtime.fair import FAIRCalculator, calculate_fair_compliance
from agentloom_runtime.kg import search_kg
from agentloom_runtime.memory import (
    reciprocal_rank_fusion,
    register_embedding_sync_marker,
    search_kg_docshare_joint,
)

try:
    __version__ = _metadata.version("agentloom-runtime")
except _metadata.PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0+unknown"

__all__ = [
    "__version__",
    "DatabaseSettings",
    "FAIRCalculator",
    "calculate_fair_compliance",
    "connect",
    "get_database_settings",
    "reciprocal_rank_fusion",
    "register_embedding_sync_marker",
    "search_kg",
    "search_kg_docshare_joint",
]

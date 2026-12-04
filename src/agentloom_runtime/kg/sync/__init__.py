"""KG graph sync: file tree → kg_nodes / knowledge_embeddings."""

from agentloom_runtime.kg.sync.graph_sync import run_graph_sync, sync_kg_graph

__all__ = [
    "rebuild_main",
    "run_graph_sync",
    "sync_kg_graph",
    "validate_main",
]

# ``rebuild`` and ``validate`` are also run as ``python -m agentloom_runtime.kg.sync.<name>``.
# Importing them here would put them in ``sys.modules`` before runpy executes them, and
# runpy warns about that; so they load on first use.
_LAZY = {"rebuild_main": "rebuild", "validate_main": "validate"}


def __getattr__(name: str):
    if name in _LAZY:
        import importlib

        return importlib.import_module(f"agentloom_runtime.kg.sync.{_LAZY[name]}").main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

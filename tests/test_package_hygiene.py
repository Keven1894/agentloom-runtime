"""Package hygiene: a version attribute, entry points that run without runpy warnings."""

from __future__ import annotations

import subprocess
import sys

import pytest


def test_the_package_exposes_its_version():
    import importlib.metadata

    import agentloom_runtime

    assert agentloom_runtime.__version__ == importlib.metadata.version("agentloom-runtime")


@pytest.mark.parametrize("module", [
    "agentloom_runtime.service.mcp_http",
    "agentloom_runtime.kg.sync.rebuild",
])
def test_running_an_entry_point_module_does_not_warn(module):
    """`python -m <module>` used to warn that the module was already in sys.modules."""
    done = subprocess.run([sys.executable, "-W", "error::RuntimeWarning", "-m", module, "--help"],
                          capture_output=True, text=True, timeout=120)
    assert "RuntimeWarning" not in done.stderr, done.stderr
    assert done.returncode == 0, done.stderr


def test_the_names_that_became_lazy_still_import():
    from agentloom_runtime.kg.sync import rebuild_main, validate_main
    from agentloom_runtime.service import ToolService, Unauthorized, serve

    assert callable(rebuild_main) and callable(validate_main) and callable(serve)
    assert ToolService.__name__ == "ToolService" and issubclass(Unauthorized, Exception)
    with pytest.raises(AttributeError):
        from agentloom_runtime import service

        service.no_such_name  # noqa: B018

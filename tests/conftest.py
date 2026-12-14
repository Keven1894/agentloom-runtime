"""Shared test isolation."""

import pytest


@pytest.fixture(autouse=True)
def _no_machine_session_switch(tmp_path, monkeypatch):
    # A developer's own `loom sleep` must not change test outcomes.
    monkeypatch.setenv("AGENTLOOM_SWITCH_FILE", str(tmp_path / "no-session-switch.json"))

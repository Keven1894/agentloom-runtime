"""Shared test isolation for machine-wide session switches."""

import pytest


@pytest.fixture(autouse=True)
def _no_machine_session_switch(tmp_path, monkeypatch):
    # A developer's own machine-wide switch file must not alter test outcomes.
    monkeypatch.setenv("AGENTLOOM_SWITCH_FILE", str(tmp_path / "no-session-switch.json"))

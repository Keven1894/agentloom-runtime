"""``dialect.retry_deadlock``: repeat only what MySQL asks to repeat."""

import pytest

from agentloom_runtime.db import dialect


def failing(times, code):
    calls = []

    def run():
        calls.append(1)
        if len(calls) <= times:
            raise RuntimeError(code, "no")
        return "done"
    return run, calls


def test_a_deadlock_is_repeated_and_nothing_else_is(monkeypatch):
    monkeypatch.setattr(dialect.time, "sleep", lambda s: None)
    run, calls = failing(2, 1213)
    assert dialect.retry_deadlock(run) == "done" and len(calls) == 3
    run, calls = failing(9, 1213)
    with pytest.raises(RuntimeError):
        dialect.retry_deadlock(run, tries=4)
    assert len(calls) == 4
    run, calls = failing(1, 1062)
    with pytest.raises(RuntimeError):
        dialect.retry_deadlock(run)
    assert len(calls) == 1

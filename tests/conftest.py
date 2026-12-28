"""Shared test isolation: machine-wide session switches, and the one MySQL database of the tests."""

import os

import pytest


@pytest.fixture(autouse=True, scope="module")
def _every_file_starts_with_an_empty_database():
    # Several files make a table of the same name with columns of their own. AGENTLOOM_TEST_MYSQL_URL names a disposable database.
    url = os.environ.get("AGENTLOOM_TEST_MYSQL_URL", "").strip()
    if not url:
        return
    from agentloom_runtime.db.adapter import connect, settings_from_url

    with connect(settings=settings_from_url(url)) as conn:
        tables = conn.execute("SELECT table_name AS name FROM information_schema.tables WHERE table_schema = DATABASE()").fetchall()
        conn.execute("SET FOREIGN_KEY_CHECKS = 0")
        for table in tables:
            conn.execute(f"DROP TABLE `{table['name']}`")
        conn.execute("SET FOREIGN_KEY_CHECKS = 1")
        conn.commit()


@pytest.fixture(autouse=True)
def _no_machine_session_switch(tmp_path, monkeypatch):
    # A developer's own machine-wide switch file must not alter test outcomes.
    monkeypatch.setenv("AGENTLOOM_SWITCH_FILE", str(tmp_path / "no-session-switch.json"))

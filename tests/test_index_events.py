"""Exercise the index queue using SQLite and an optional disposable MySQL database."""
from __future__ import annotations

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from agentloom_runtime.db import migrate
from agentloom_runtime.db.adapter import DatabaseSettings, connect, settings_from_url
from agentloom_runtime.memory import index_events as queue

MYSQL_URL = os.environ.get("AGENTLOOM_TEST_MYSQL_URL")
V1 = hashlib.sha256(b"one").hexdigest()
V2 = hashlib.sha256(b"two").hexdigest()
KIND = "sample"
ID = "synthetic-source"


@pytest.fixture(params=["sqlite", "mysql"] if MYSQL_URL else ["sqlite"])
def database(request, tmp_path):
    if request.param == "sqlite":
        settings = DatabaseSettings(driver="sqlite", path=str(tmp_path / "queue.db"))
    else:
        settings = settings_from_url(MYSQL_URL)

    def open_db():
        return connect(settings=settings)

    with open_db() as conn:
        migrate.apply_migrations("events", conn=conn)
        conn.execute("CREATE TABLE IF NOT EXISTS queue_fixture_source (label VARCHAR(50) PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS queue_fixture_index (label VARCHAR(50) PRIMARY KEY)")
        conn.execute("DELETE FROM memory_index_events WHERE source_kind = ?", [KIND])
        conn.execute("DELETE FROM queue_fixture_source")
        conn.execute("DELETE FROM queue_fixture_index")
        conn.commit()
    return open_db


def _enqueue(database, version=V1):
    with database() as conn:
        queue.enqueue(conn, KIND, ID, version)
        conn.commit()


def _write(label):
    return lambda conn: conn.execute("INSERT INTO queue_fixture_index (label) VALUES (?)", [label])


def _indexed(database):
    with database() as conn:
        return [row["label"] for row in conn.execute(
            "SELECT label FROM queue_fixture_index ORDER BY label"
        ).fetchall()]


def _state(database):
    with database() as conn:
        return queue.get_state(conn, KIND, ID)


def _claim(database):
    return queue.claim([KIND], connect_fn=database)


def _expire(database):
    with database() as conn:
        conn.execute("UPDATE memory_index_events SET lease_until = ? WHERE source_kind = ? AND source_id = ?",
                     ["2000-01-01 00:00:00", KIND, ID])
        conn.commit()


def test_source_write_and_enqueue_share_the_same_transaction(database):
    with pytest.raises(ValueError, match="SHA-256"):
        with database() as conn:
            conn.execute("INSERT INTO queue_fixture_source (label) VALUES ('source')")
            queue.enqueue(conn, KIND, ID, "invalid")
    with database() as conn:
        assert conn.execute("SELECT label FROM queue_fixture_source").fetchall() == []
        conn.execute("INSERT INTO queue_fixture_source (label) VALUES ('source')")
        queue.enqueue(conn, KIND, ID, V1)
        conn.rollback()
    assert _claim(database) is None
    with database() as conn:
        assert conn.execute("SELECT label FROM queue_fixture_source").fetchall() == []


def test_only_one_concurrent_worker_claims_the_revision(database):
    _enqueue(database)
    barrier = Barrier(2)

    def attempt():
        barrier.wait(timeout=5)
        return _claim(database)

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(attempt) for _ in range(2)]
        claims = [item.result(timeout=10) for item in results]
    first, = [item for item in claims if item is not None]
    assert queue.apply_index(first, _write("one"), connect_fn=database) == "indexed"
    _enqueue(database)
    assert _claim(database) is None
    assert _indexed(database) == ["one"]


def test_expired_worker_never_runs_the_derived_write(database):
    _enqueue(database)
    stale = _claim(database)
    _expire(database)
    assert queue.apply_index(stale, _write("expired"), connect_fn=database) == "lease_lost"
    replacement = _claim(database)
    assert replacement.attempts == 2
    assert replacement.lease_token != stale.lease_token
    assert queue.apply_index(stale, _write("late"), connect_fn=database) == "lease_lost"
    assert queue.apply_index(replacement, _write("replacement"), connect_fn=database) == "indexed"
    assert _indexed(database) == ["replacement"]


def test_new_source_version_fences_a_running_worker(database):
    _enqueue(database)
    first = _claim(database)
    _enqueue(database, V2)
    second = _claim(database)
    assert second.source_version == V2 and second.revision == first.revision + 1 and second.attempts == 1
    assert queue.apply_index(second, _write("new"), connect_fn=database) == "indexed"
    assert queue.apply_index(first, _write("old"), connect_fn=database) == "lease_lost"
    assert _indexed(database) == ["new"]
    assert _state(database)["indexed_version"] == V2


def test_rollback_of_index_write_leaves_a_retryable_job(database):
    _enqueue(database)

    def fail_after_write(conn):
        _write("partial")(conn)
        raise RuntimeError("simulated failure after index write")

    result, = queue.process({KIND: lambda _event: fail_after_write}, connect_fn=database)
    assert result["state"] == "pending" and result["error_code"] == "RuntimeError"
    assert _indexed(database) == [] and _claim(database) is None
    with database() as conn:
        summary = queue.status(conn)
        assert summary["counts"]["pending"] == 1 and summary["errors"]["RuntimeError"] == 1
        assert summary["next_retry_at"] and summary["oldest_wait_seconds"] >= 0
        assert ID not in str(summary)
        conn.execute("UPDATE memory_index_events SET available_at = ? WHERE source_kind = ?",
                     ["2000-01-01 00:00:00", KIND])
        conn.commit()
    result, = queue.process({KIND: lambda _event: _write("complete")}, connect_fn=database)
    assert result["state"] == "indexed" and _indexed(database) == ["complete"]
    assert queue.process({KIND: lambda _event: _write("duplicate")}, connect_fn=database) == []


def test_withdrawal_removes_index_and_fences_old_claim_even_after_reenqueue(database):
    _enqueue(database)
    first = _claim(database)
    assert queue.apply_index(first, _write("visible"), connect_fn=database) == "indexed"
    _enqueue(database, V2)
    active = _claim(database)

    def remove(conn):
        conn.execute("DELETE FROM queue_fixture_index")

    with database() as conn:
        queue.withdraw(conn, KIND, ID, remove)
        conn.rollback()
    assert _indexed(database) == ["visible"] and _state(database)["state"] == "running"
    with database() as conn:
        queue.withdraw(conn, KIND, ID, remove)
        conn.commit()
    assert _state(database)["state"] == "withdrawn"
    assert queue.apply_index(active, _write("restored"), connect_fn=database) == "lease_lost"
    assert _indexed(database) == [] and _claim(database) is None
    _enqueue(database, V2)
    new = _claim(database)
    assert new.revision > active.revision
    assert queue.apply_index(new, _write("reintroduced"), connect_fn=database) == "indexed"
    assert queue.apply_index(active, _write("old"), connect_fn=database) == "lease_lost"

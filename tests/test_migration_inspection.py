"""Non-mutating migration discovery and unambiguous upgrade boundaries."""
import sqlite3

import pytest

from agentloom_runtime.db import migrate
from agentloom_runtime.db.adapter import DatabaseSettings, SQLiteConnectionAdapter, connect


def migrations():
    return (migrate.Migration('026_first.sql', 'session', 'first'),
            migrate.Migration('026_second.sql', 'session', 'second'))


def test_ambiguous_prefix_never_silently_selects_first_entry():
    with pytest.raises(ValueError, match='ambiguous migration prefix'):
        migrate.select_through(migrations(), '026')
    assert migrate.select_through(migrations(), '026_second.sql') == migrations()
    assert migrate.select_through(migrations(), '026_f') == migrations()[:1]
    with pytest.raises(ValueError, match='no migration matching'):
        migrate.select_through(migrations(), 'missing')


def test_ambiguous_apply_does_not_create_a_ledger(tmp_path, monkeypatch):
    with connect(settings=DatabaseSettings(driver='sqlite', path=str(tmp_path/'db'))) as conn:
        monkeypatch.setattr(migrate, 'SQLITE_MIGRATIONS', migrations())
        with pytest.raises(ValueError, match='ambiguous'):
            migrate.apply_migrations(conn=conn, through='026')
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name = ?", [migrate.LEDGER_TABLE]).fetchone()


def readonly(path):
    return SQLiteConnectionAdapter(sqlite3.connect(f'file:{path}?mode=ro', uri=True))


def test_fresh_database_inspection_works_on_readonly_connection(tmp_path):
    path = tmp_path/'empty.db'
    sqlite3.connect(path).close()
    before = path.read_bytes()
    with readonly(path) as conn:
        result = migrate.inspect_migrations(conn, group='session')
        assert not result.ledger_exists and not result.foreign_filenames
        assert result.states and all(item.state == 'pending' for item in result.states)
    assert path.read_bytes() == before


def test_changed_and_foreign_scripts_are_reported_without_adoption(tmp_path):
    path = tmp_path/'existing.db'
    with connect(settings=DatabaseSettings(driver='sqlite', path=str(path))) as conn:
        migrate.apply_migrations('session', conn=conn)
        conn.execute(f"UPDATE {migrate.LEDGER_TABLE} SET checksum = ?", ['0'*64])
        conn.execute(f"INSERT INTO {migrate.LEDGER_TABLE} (filename, group_name, checksum) VALUES (?, ?, ?)",
                     ['0004_private.sql', 'private', 'f'*64])
        conn.commit()
    before = path.read_bytes()
    with readonly(path) as conn:
        result = migrate.inspect_migrations(conn, group='session')
        assert result.ledger_exists and result.foreign_filenames == ('0004_private.sql',)
        assert any(item.state == 'changed' for item in result.states)
    assert path.read_bytes() == before


def test_missing_script_is_not_assumed_applied(tmp_path, monkeypatch):
    path = tmp_path/'missing.db'
    sqlite3.connect(path).close()
    monkeypatch.setattr(migrate, '_read', lambda *_: None)
    with readonly(path) as conn:
        assert all(item.state == 'missing' for item in migrate.inspect_migrations(conn).states)

# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Byron Marohn
"""Schema versions and migrations (tracker/db.py)."""
import hashlib
import sqlite3

import pytest
from tracker import db
from tracker.api import Tracker
from tracker.config import TrackerConfig
from tracker.ingest import parse_event
from tests.fixtures import EXAMPLE_EVENT

# The statements of _SCHEMA_V1, without comments. Production databases were created
# with exactly these, so a change here means a migration was written as an edit.
_SCHEMA_V1_SHA256 = "87cba1f7399bc9a1a8a4adedaf86941ffa923ab6d83b3c9b6b19154812285600"


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}


def _version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _make_unversioned_v1(path: str) -> None:
    """A production database as it was before versioning: the full version 1 schema,
    some data, and user_version 0."""
    conn = sqlite3.connect(path)
    conn.executescript(db._SCHEMA_V1)  # pylint: disable=protected-access
    conn.execute(
        "INSERT INTO error_groups (fingerprint, exception_class, message_template, "
        "canonical_frames, canonical_trace, logger, first_seen, last_seen, total_count) "
        "VALUES (?, 'java.lang.RuntimeException', 'old', '[]', '[]', 'Monumenta', "
        "1700000000, 1700000000, 3)", ('f' * 64,))
    conn.execute(
        "INSERT INTO fix_attempts (job_id, fingerprint, rendered_message, queued_at) "
        "VALUES ('job', ?, 'prompt', 1700000000)", ('f' * 64,))
    conn.commit()
    conn.close()


def test_schema_v1_is_frozen():
    statements = db._split_sql(db._SCHEMA_V1)  # pylint: disable=protected-access
    digest = hashlib.sha256("\n;\n".join(statements).encode()).hexdigest()
    assert digest == _SCHEMA_V1_SHA256


def test_new_database_is_at_the_current_version(tmp_path):
    conn = db.init_db(TrackerConfig(db_path=str(tmp_path / 'new.db')))
    assert _version(conn) == db.SCHEMA_VERSION
    assert 'fix_attempts' not in _tables(conn)
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()


def test_reopening_is_a_no_op(tmp_path):
    path = str(tmp_path / 'twice.db')
    api = Tracker(TrackerConfig(db_path=path))
    fp, _ = api.ingest_event(parse_event(EXAMPLE_EVENT))
    api.close()
    api = Tracker(TrackerConfig(db_path=path))
    assert api.get_group_details(fp) is not None
    api.close()


def test_unversioned_production_database_is_adopted(tmp_path):
    path = str(tmp_path / 'prod.db')
    _make_unversioned_v1(path)
    api = Tracker(TrackerConfig(db_path=path))
    details = api.get_group_details('f' * 64)
    assert details is not None and details.total_count == 3
    api.close()
    conn = sqlite3.connect(path)
    assert _version(conn) == db.SCHEMA_VERSION
    assert 'fix_attempts' not in _tables(conn)
    conn.close()


def test_unversioned_database_older_than_v1_is_refused(tmp_path):
    """A database from before the last column was added would need the old column
    catch-up, which is gone. It must fail at startup, not run with missing columns."""
    path = str(tmp_path / 'ancient.db')
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE error_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT NOT NULL UNIQUE,
            exception_class TEXT NOT NULL, message_template TEXT NOT NULL,
            canonical_frames TEXT NOT NULL, canonical_trace TEXT NOT NULL,
            logger TEXT NOT NULL, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL,
            total_count INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
            discord_message_id TEXT, muted_by TEXT, muted_at INTEGER,
            resolved_by TEXT, resolved_at INTEGER
        );
    """)
    conn.close()
    with pytest.raises(RuntimeError, match="older than schema version 1"):
        db.init_db(TrackerConfig(db_path=path))
    conn = sqlite3.connect(path)
    assert _version(conn) == 0  # nothing was half applied
    conn.close()


def test_database_newer_than_the_code_is_refused(tmp_path):
    path = str(tmp_path / 'future.db')
    db.init_db(TrackerConfig(db_path=path)).close()
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(RuntimeError, match="newer than this code"):
        db.init_db(TrackerConfig(db_path=path))


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    path = str(tmp_path / 'fail.db')
    _make_unversioned_v1(path)

    def broken(conn: sqlite3.Connection) -> None:
        conn.execute("DROP TABLE fix_attempts")
        raise ValueError("boom")

    # pylint: disable=protected-access
    monkeypatch.setattr(db, '_MIGRATIONS', [db._MIGRATIONS[0], broken])
    with pytest.raises(ValueError):
        db.init_db(TrackerConfig(db_path=path))
    conn = sqlite3.connect(path)
    assert _version(conn) == 1  # version 1 committed on its own
    assert 'fix_attempts' in _tables(conn)  # the failed drop was rolled back
    conn.close()

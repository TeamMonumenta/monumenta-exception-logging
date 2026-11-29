# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Byron Marohn
"""SQLite schema and migrations.

The schema version lives in PRAGMA user_version. Each entry in _MIGRATIONS moves
the database from version i to i+1 inside one transaction, so a crash part way
leaves the previous version intact.

Version 1 (_SCHEMA_V1) is the schema the production databases had when versioning
started, so it never changes: tests/test_db.py fails if it does. A schema change is
a new function at the end of _MIGRATIONS, written statement by statement with
conn.execute, since executescript() would commit the transaction part way.
Migrations run with foreign keys off, so rebuilding a table SQLite can't ALTER
(create the new table, copy the rows, drop the old one, rename, recreate its
indexes) doesn't cascade-delete the rows pointing at it; foreign keys are checked
before each migration commits.
"""
import sqlite3
import time
from typing import Any, Callable, Optional

from .config import TrackerConfig


# Frozen: see the module docstring.
_SCHEMA_V1 = """
    CREATE TABLE IF NOT EXISTS fix_attempts (
        id                       INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id                   TEXT NOT NULL UNIQUE,
        fingerprint              TEXT NOT NULL,
        status                   TEXT NOT NULL DEFAULT 'pending'
                                 CHECK (status IN ('pending', 'running', 'declined',
                                                   'success', 'failure', 'cancelled')),
        rendered_message         TEXT NOT NULL,
        requested_by_discord_id  TEXT,
        message                  TEXT,
        summary                  TEXT,
        detail                   TEXT,
        pr_url                   TEXT,
        queued_at                INTEGER NOT NULL,
        started_at               INTEGER,
        completed_at             INTEGER
    );

    CREATE INDEX IF NOT EXISTS idx_fix_attempts_fingerprint
        ON fix_attempts(fingerprint);
    CREATE INDEX IF NOT EXISTS idx_fix_attempts_status
        ON fix_attempts(status, queued_at);

        CREATE TABLE IF NOT EXISTS error_groups (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            fingerprint        TEXT NOT NULL UNIQUE,
            exception_class    TEXT NOT NULL,
            message_template   TEXT NOT NULL,
            canonical_frames   TEXT NOT NULL,   -- hashed app frames, most recent occurrence
            canonical_trace    TEXT NOT NULL,   -- full trace, most recent occurrence
            -- Descriptive columns below refresh on every occurrence, so they
            -- describe the most recent one. None is a fingerprint input, so
            -- rewriting them cannot split or merge a group. See SCHEMA.md.
            logger             TEXT NOT NULL,
            level              TEXT NOT NULL DEFAULT '',
            thread             TEXT NOT NULL DEFAULT '',
            log_message_template TEXT NOT NULL DEFAULT '',
            cause_chain        TEXT NOT NULL DEFAULT '[]',
            -- The exact inputs that produced `fingerprint`, as JSON. Invariant
            -- across a group by construction, so written once on insert. Lets a
            -- regroup recompute from what was hashed rather than re-normalizing
            -- an already-normalized message_template.
            signature          TEXT NOT NULL DEFAULT '',
            first_seen         INTEGER NOT NULL,
            last_seen          INTEGER NOT NULL,
            total_count        INTEGER NOT NULL DEFAULT 0,
            status             TEXT NOT NULL DEFAULT 'active'
                               CHECK (status IN ('active', 'muted', 'resolved')),
            discord_message_id TEXT,
            has_activity       INTEGER NOT NULL DEFAULT 0,
            muted_by           TEXT,
            muted_at           INTEGER,
            resolved_by        TEXT,
            resolved_at        INTEGER
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_groups_fingerprint
            ON error_groups(fingerprint);
        CREATE INDEX IF NOT EXISTS idx_groups_status_last_seen
            ON error_groups(status, last_seen);
        CREATE INDEX IF NOT EXISTS idx_groups_first_seen
            ON error_groups(first_seen);

        CREATE TABLE IF NOT EXISTS occurrences (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id   INTEGER NOT NULL REFERENCES error_groups(id) ON DELETE CASCADE,
            server     TEXT NOT NULL,
            timestamp  INTEGER NOT NULL,
            message    TEXT NOT NULL,
            -- Per-occurrence, not just per-group: this is where per-event context
            -- lives, e.g. the task id in Paper's "Task #N ... generated an exception".
            log_message TEXT NOT NULL DEFAULT '',
            -- zlib-compressed original ingest payload. NULL past RAW_EVENT_CAP
            -- occurrences for the same group, server and hour, or when the payload
            -- exceeds RAW_EVENT_MAX_BYTES compressed. This is what makes a future
            -- regrouping a rebuild rather than a wipe: it is the only per-occurrence
            -- record of the fingerprint inputs, and therefore the only way to split
            -- a group. See SCHEMA.md.
            raw_event   BLOB
        );

        CREATE INDEX IF NOT EXISTS idx_occurrences_group_timestamp
            ON occurrences(group_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_occurrences_timestamp
            ON occurrences(timestamp);
        -- Backs GET /api/servers (SELECT DISTINCT server) and the `server` filter in
        -- Tracker.list_groups/count_groups. Both run synchronously on the shared event
        -- loop, and `occurrences` is the largest table: measured at 1M rows, the server
        -- filter's subquery costs ~2.1s unindexed vs ~70ms with this index (and
        -- /api/groups?server= runs it twice, once for the page and once for the total).
        CREATE INDEX IF NOT EXISTS idx_occurrences_server
            ON occurrences(server);

        CREATE TABLE IF NOT EXISTS server_hour_counts (
            group_id    INTEGER NOT NULL REFERENCES error_groups(id) ON DELETE CASCADE,
            server      TEXT NOT NULL,
            hour_bucket INTEGER NOT NULL,
            count       INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (group_id, server, hour_bucket)
        );

        CREATE INDEX IF NOT EXISTS idx_shc_hour_bucket
            ON server_hour_counts(hour_bucket);

        CREATE TABLE IF NOT EXISTS notify_subscriptions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            discord_user_id TEXT NOT NULL,
            pattern         TEXT NOT NULL,
            created_at      INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_notify_user
            ON notify_subscriptions(discord_user_id);

        CREATE TABLE IF NOT EXISTS pending_discord_deletes (
            message_id TEXT PRIMARY KEY
        );

        CREATE TABLE IF NOT EXISTS api_tokens (
            token_hash  TEXT PRIMARY KEY,
            discord_id  TEXT NOT NULL,
            created_at  INTEGER NOT NULL,
            expires_at  INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_api_tokens_discord_id
            ON api_tokens(discord_id);
        CREATE INDEX IF NOT EXISTS idx_api_tokens_expires_at
            ON api_tokens(expires_at);
"""


def _split_sql(script: str) -> list[str]:
    """Split a schema script into statements. The schema has no semicolons or `--` in strings."""
    lines = [line.split("--", 1)[0] for line in script.splitlines()]
    return [st.strip() for st in "\n".join(lines).split(";") if st.strip()]


def _table_columns(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    # Table names come from sqlite_master, never from input.
    return {t: {row[1] for row in conn.execute(f"PRAGMA table_info({t})")} for t in tables}


def _create_v1(conn: sqlite3.Connection) -> None:
    """Create the version 1 schema, or adopt a database from before versioning.

    A database from before versioning has tables but user_version 0. Its schema was
    brought up to date at every startup, so it should already match version 1; if a
    column is missing, it predates the last of those updates, and this refuses rather
    than guess.
    """
    existing = _table_columns(conn)
    if existing:
        reference = sqlite3.connect(":memory:")
        try:
            for stmt in _split_sql(_SCHEMA_V1):
                reference.execute(stmt)
            expected = _table_columns(reference)
        finally:
            reference.close()
        missing = sorted(f"{table}.{column}"
                         for table, columns in expected.items() if table in existing
                         for column in columns - existing[table])
        if missing:
            raise RuntimeError(
                f"Unversioned database is older than schema version 1 (missing {missing})")
    for stmt in _split_sql(_SCHEMA_V1):
        conn.execute(stmt)


def _drop_fix_attempts(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE fix_attempts")


def _add_token_scope(conn: sqlite3.Connection) -> None:
    # Tokens minted before scopes existed could already mutate, so they stay 'write'.
    conn.execute("ALTER TABLE api_tokens ADD COLUMN scope TEXT NOT NULL DEFAULT 'write' "
                 "CHECK (scope IN ('read', 'write'))")


def _add_group_notes(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE group_notes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id    INTEGER NOT NULL REFERENCES error_groups(id) ON DELETE CASCADE,
            created_at  INTEGER NOT NULL,
            author      TEXT NOT NULL,
            text        TEXT NOT NULL
        )""")
    conn.execute("CREATE INDEX idx_group_notes_group ON group_notes(group_id)")


# Each entry moves the database from version i to i+1; the first creates it. Never
# edit or remove one: databases at every version may exist.
_MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    _create_v1,
    _drop_fix_attempts,
    _add_token_scope,
    _add_group_notes,
]

SCHEMA_VERSION = len(_MIGRATIONS)


def init_db(config: TrackerConfig) -> sqlite3.Connection:
    conn = sqlite3.connect(config.db_path, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # The default, but a table rebuild in a migration would otherwise
        # cascade-delete every row pointing at the table.
        conn.execute("PRAGMA foreign_keys=OFF")
        _migrate(conn)
    except BaseException:
        conn.close()
        raise
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring the database up to SCHEMA_VERSION. Runs with foreign keys off (the pragma
    can't change inside a transaction); init_db turns them on afterwards."""
    def check(version: int) -> int:
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {version} is newer than this code ({SCHEMA_VERSION})")
        return version

    version = check(int(conn.execute("PRAGMA user_version").fetchone()[0]))
    while version < SCHEMA_VERSION:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Read again under the write lock: another process may have migrated meanwhile.
            version = check(int(conn.execute("PRAGMA user_version").fetchone()[0]))
            if version == SCHEMA_VERSION:
                conn.commit()
                break
            _MIGRATIONS[version](conn)
            if not conn.in_transaction:
                raise RuntimeError(f"Migration to version {version + 1} committed part way; "
                                   "the database may be half migrated")
            broken = conn.execute("PRAGMA foreign_key_check").fetchall()
            if broken:
                raise RuntimeError(f"Migration to version {version + 1} broke foreign keys: "
                                   f"{[tuple(r) for r in broken[:5]]}")
            version += 1
            conn.execute(f"PRAGMA user_version = {version}")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def set_discord_message_id(
    conn: sqlite3.Connection, fingerprint: str, message_id: Optional[str]
) -> None:
    with conn:
        conn.execute(
            "UPDATE error_groups SET discord_message_id = ? WHERE fingerprint = ?",
            (message_id, fingerprint)
        )


def get_all_discord_messages(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT fingerprint, discord_message_id FROM error_groups "
        "WHERE discord_message_id IS NOT NULL"
    ).fetchall()
    return [(row['fingerprint'], row['discord_message_id']) for row in rows]


def get_active_discord_messages(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Return (fingerprint, message_id) pairs where has_activity=1 (need re-edit)."""
    rows = conn.execute(
        "SELECT fingerprint, discord_message_id FROM error_groups "
        "WHERE discord_message_id IS NOT NULL AND has_activity = 1"
    ).fetchall()
    return [(row['fingerprint'], row['discord_message_id']) for row in rows]


def get_fingerprint_by_discord_message_id(
    conn: sqlite3.Connection, message_id: str
) -> Optional[str]:
    """Return the fingerprint for the group tracked with the given Discord message ID."""
    row = conn.execute(
        "SELECT fingerprint FROM error_groups WHERE discord_message_id = ?",
        (message_id,)
    ).fetchone()
    return row['fingerprint'] if row is not None else None


def clear_has_activity(conn: sqlite3.Connection, fingerprint: str) -> None:
    """Reset has_activity to 0 after a Discord message has been successfully edited."""
    with conn:
        conn.execute(
            "UPDATE error_groups SET has_activity = 0 WHERE fingerprint = ?",
            (fingerprint,)
        )


def add_notify_subscription(
    conn: sqlite3.Connection, discord_user_id: str, pattern: str, created_at: int
) -> int:
    """Insert a new notify subscription and return its AUTOINCREMENT id."""
    with conn:
        cur = conn.execute(
            "INSERT INTO notify_subscriptions (discord_user_id, pattern, created_at) "
            "VALUES (?, ?, ?)",
            (discord_user_id, pattern, created_at)
        )
    row_id = cur.lastrowid
    if row_id is None:
        raise RuntimeError("INSERT into notify_subscriptions returned no lastrowid")
    return row_id


def count_notify_subscriptions(conn: sqlite3.Connection, discord_user_id: str) -> int:
    """Return the number of subscriptions owned by the user."""
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM notify_subscriptions WHERE discord_user_id = ?",
        (discord_user_id,)
    ).fetchone()
    return int(row['cnt'])


def list_notify_subscriptions(
    conn: sqlite3.Connection, discord_user_id: str
) -> list[tuple[int, str, int]]:
    """Return [(id, pattern, created_at), ...] for the user, ordered by id ascending."""
    rows = conn.execute(
        "SELECT id, pattern, created_at FROM notify_subscriptions "
        "WHERE discord_user_id = ? ORDER BY id",
        (discord_user_id,)
    ).fetchall()
    return [(row['id'], row['pattern'], row['created_at']) for row in rows]


def remove_notify_subscription(
    conn: sqlite3.Connection, discord_user_id: str, sub_id: int
) -> bool:
    """Delete a subscription by id, scoped to the owning user. Returns True if a row was deleted."""
    with conn:
        cur = conn.execute(
            "DELETE FROM notify_subscriptions WHERE id = ? AND discord_user_id = ?",
            (sub_id, discord_user_id)
        )
    return cur.rowcount > 0


def get_all_notify_subscriptions(conn: sqlite3.Connection) -> list[tuple[int, str, str]]:
    """Return [(id, discord_user_id, pattern), ...] for all subscriptions, ordered by id."""
    rows = conn.execute(
        "SELECT id, discord_user_id, pattern FROM notify_subscriptions ORDER BY id"
    ).fetchall()
    return [(row['id'], row['discord_user_id'], row['pattern']) for row in rows]


def migrate_fingerprints(
    conn: sqlite3.Connection, app_packages: list[str]
) -> dict[str, Any]:
    """Re-fingerprint all groups with the current normalization rules.

    Returns a summary dict: {updated: N, merged: M, signatures_backfilled: S,
    orphaned_discord_ids: [...]}. signatures_backfilled counts groups whose fingerprint
    is unchanged but whose stored signature differed from the recomputed one (empty,
    for a group inserted before the column existed) and was rewritten.
    Inserts any orphaned Discord message IDs into pending_discord_deletes.
    All DB writes occur in a single transaction.
    """
    import json  # pylint: disable=import-outside-toplevel
    from .fingerprint import (  # pylint: disable=import-outside-toplevel
        compute_fingerprint, normalize_message, extract_app_frames,
    )
    from .ingest import build_signature  # pylint: disable=import-outside-toplevel

    rows = conn.execute(
        "SELECT id, fingerprint, exception_class, message_template, signature, "
        "canonical_trace, discord_message_id, total_count, first_seen, last_seen "
        "FROM error_groups"
    ).fetchall()

    updated = 0
    merged = 0
    signatures_backfilled = 0
    orphaned_discord_ids: list[str] = []

    with conn:
        for row in rows:
            # Re-derive from what ingest itself consumes: the full trace, and the
            # raw message from an occurrence. Recomputing from canonical_frames
            # would feed already-filtered frames back through extract_app_frames,
            # whose no-app-frame fallback then returns the wrong frames silently
            # rather than failing. Recomputing from message_template would
            # re-normalize an already-normalized value, which is not a no-op:
            # nested bracket data loses one nesting level per pass.
            frames = json.loads(row['canonical_trace'])
            # id breaks the tie: timestamps are client-supplied and second-granular,
            # so ties are normal, and without it which message defines the group is
            # arbitrary and can differ between two runs over the same data.
            raw_row = conn.execute(
                "SELECT message FROM occurrences WHERE group_id = ? "
                "ORDER BY timestamp DESC, id DESC LIMIT 1",
                (row['id'],)
            ).fetchone()
            # A group whose occurrences have all aged out has no raw message left;
            # its stored template is the best available input.
            raw_message = raw_row['message'] if raw_row is not None else row['message_template']

            new_normalized = normalize_message(raw_message)
            top_frames = extract_app_frames(frames, app_packages, 3)
            new_fp = compute_fingerprint(row['exception_class'], new_normalized, top_frames)
            new_signature = build_signature(
                row['exception_class'], new_normalized, top_frames)

            if new_fp == row['fingerprint']:
                # Unchanged identity, but the stored inputs may predate the column.
                # Writing them here is what populates signature for groups that were
                # inserted before it existed; nothing else can, since ingest only
                # writes it on insert.
                if row['signature'] != new_signature:
                    conn.execute(
                        "UPDATE error_groups SET signature = ? WHERE id = ?",
                        (new_signature, row['id'])
                    )
                    signatures_backfilled += 1
                continue

            winner = conn.execute(
                "SELECT id, total_count, first_seen, last_seen, discord_message_id "
                "FROM error_groups WHERE fingerprint = ?",
                (new_fp,)
            ).fetchone()

            if winner is None:
                conn.execute(
                    "UPDATE error_groups SET fingerprint = ?, message_template = ?, "
                    "signature = ?, has_activity = 1 WHERE id = ?",
                    (new_fp, new_normalized, new_signature, row['id'])
                )
                updated += 1
            else:
                conn.execute(
                    "UPDATE error_groups SET total_count = ?, first_seen = ?, last_seen = ?, "
                    "has_activity = 1 WHERE id = ?",
                    (
                        winner['total_count'] + row['total_count'],
                        min(winner['first_seen'], row['first_seen']),
                        max(winner['last_seen'], row['last_seen']),
                        winner['id'],
                    )
                )
                conn.execute(
                    "UPDATE occurrences SET group_id = ? WHERE group_id = ?",
                    (winner['id'], row['id'])
                )
                conn.execute(
                    "UPDATE group_notes SET group_id = ? WHERE group_id = ?",
                    (winner['id'], row['id'])
                )
                conn.execute(
                    """INSERT INTO server_hour_counts (group_id, server, hour_bucket, count)
                       SELECT ?, server, hour_bucket, count
                       FROM server_hour_counts WHERE group_id = ?
                       ON CONFLICT (group_id, server, hour_bucket)
                       DO UPDATE SET count = count + excluded.count""",
                    (winner['id'], row['id'])
                )
                conn.execute(
                    "DELETE FROM server_hour_counts WHERE group_id = ?",
                    (row['id'],)
                )
                if row['discord_message_id'] is not None:
                    if winner['discord_message_id'] is None:
                        # Winner has no Discord message, so adopt the loser's instead of deleting it.
                        conn.execute(
                            "UPDATE error_groups SET discord_message_id = ? WHERE id = ?",
                            (row['discord_message_id'], winner['id'])
                        )
                    else:
                        conn.execute(
                            "INSERT OR IGNORE INTO pending_discord_deletes VALUES (?)",
                            (row['discord_message_id'],)
                        )
                        orphaned_discord_ids.append(row['discord_message_id'])
                conn.execute("DELETE FROM error_groups WHERE id = ?", (row['id'],))
                merged += 1

    return {
        'updated': updated,
        'merged': merged,
        'signatures_backfilled': signatures_backfilled,
        'orphaned_discord_ids': orphaned_discord_ids,
    }


def add_pending_discord_delete(conn: sqlite3.Connection, message_id: str) -> None:
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO pending_discord_deletes VALUES (?)",
            (message_id,)
        )


def pop_pending_discord_deletes(conn: sqlite3.Connection) -> list[str]:
    with conn:
        rows = conn.execute("SELECT message_id FROM pending_discord_deletes").fetchall()
        conn.execute("DELETE FROM pending_discord_deletes")
    return [row['message_id'] for row in rows]


def run_expiry(conn: sqlite3.Connection, expiry_days: int = 14) -> dict[str, Any]:
    now = int(time.time())
    cutoff = now - expiry_days * 86400
    with conn:
        id_rows = conn.execute(
            "SELECT discord_message_id FROM error_groups "
            "WHERE last_seen < ? AND discord_message_id IS NOT NULL",
            (cutoff,)
        ).fetchall()
        discord_message_ids = [row['discord_message_id'] for row in id_rows]

        cur = conn.execute("DELETE FROM occurrences WHERE timestamp < ?", (cutoff,))
        occ_deleted = cur.rowcount

        cur = conn.execute("DELETE FROM server_hour_counts WHERE hour_bucket < ?", (cutoff,))
        shc_deleted = cur.rowcount

        cur = conn.execute("DELETE FROM error_groups WHERE last_seen < ?", (cutoff,))
        groups_deleted = cur.rowcount

        # api_tokens expire on their own absolute expires_at, independent of
        # expiry_days, so this uses wall-clock `now` rather than `cutoff`.
        cur = conn.execute("DELETE FROM api_tokens WHERE expires_at < ?", (now,))
        tokens_deleted = cur.rowcount

    return {
        "occurrences": occ_deleted,
        "server_hour_counts": shc_deleted,
        "error_groups": groups_deleted,
        "discord_message_ids": discord_message_ids,
        "api_tokens": tokens_deleted,
    }


def create_api_token(
    conn: sqlite3.Connection, token_hash: str, discord_id: str,
    created_at: int, expires_at: int, scope: str,
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO api_tokens (token_hash, discord_id, created_at, expires_at, scope) "
            "VALUES (?, ?, ?, ?, ?)",
            (token_hash, discord_id, created_at, expires_at, scope)
        )


def count_api_tokens(conn: sqlite3.Connection, discord_id: str) -> int:
    """Return the number of (not-yet-swept) tokens belonging to discord_id, expired or not."""
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM api_tokens WHERE discord_id = ?", (discord_id,)
    ).fetchone()
    return int(row['cnt'])


def get_api_token(conn: sqlite3.Connection, token_hash: str) -> Optional[sqlite3.Row]:
    """Return the (discord_id, expires_at, scope) row for a token hash, or None if unknown.

    Does not check expiry; an expired-but-not-yet-swept row is still returned so
    callers can distinguish "expired" from "never existed" if they need to.
    """
    return conn.execute(
        "SELECT discord_id, expires_at, scope FROM api_tokens WHERE token_hash = ?",
        (token_hash,)
    ).fetchone()


def revoke_api_tokens(conn: sqlite3.Connection, discord_id: str) -> int:
    """Delete every token belonging to discord_id. Returns the number revoked."""
    with conn:
        cur = conn.execute(
            "DELETE FROM api_tokens WHERE discord_id = ?", (discord_id,)
        )
    return cur.rowcount

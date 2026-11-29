# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Byron Marohn
"""The two listeners: /ingest behind the shared ingest token, /api/* behind user tokens."""
import asyncio

from bot import _format_api_token_created_message
from server import create_api_app, create_ingest_app
from tracker import db
from tracker.api import Tracker
from tracker.config import TrackerConfig, from_env
from tracker.ingest import parse_event
from tests.fixtures import EXAMPLE_EVENT

_INGEST_TOKEN = 'shared-ingest-secret'


def _run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


def _tracker() -> Tracker:
    return Tracker(TrackerConfig(db_path=':memory:'))


def _auth(token: str) -> dict[str, str]:
    return {'Authorization': f'Bearer {token}'}


# --- /ingest ---

def test_ingest_with_the_shared_token_is_accepted():
    async def _inner():
        tracker = _tracker()
        app = create_ingest_app(tracker, _INGEST_TOKEN)
        async with app.test_client() as client:
            resp = await client.post('/ingest', json=EXAMPLE_EVENT, headers=_auth(_INGEST_TOKEN))
            assert resp.status_code == 204
        assert tracker.count_groups() == 1
    _run(_inner())


def test_ingest_without_or_with_a_wrong_token_is_refused():
    async def _inner():
        tracker = _tracker()
        user_token, _ = tracker.create_api_token('1', ttl_hours=24)
        app = create_ingest_app(tracker, _INGEST_TOKEN)
        async with app.test_client() as client:
            for headers in ({}, _auth('wrong'), _auth(user_token), {'Authorization': _INGEST_TOKEN}):
                resp = await client.post('/ingest', json=EXAMPLE_EVENT, headers=headers)
                assert resp.status_code == 401, headers
        assert tracker.count_groups() == 0
    _run(_inner())


def test_each_listener_serves_only_its_own_routes():
    async def _inner():
        tracker = _tracker()
        token, _ = tracker.create_api_token('1', ttl_hours=24)
        async with create_ingest_app(tracker, _INGEST_TOKEN).test_client() as client:
            resp = await client.get('/api/groups', headers=_auth(token))
            assert resp.status_code == 404
        async with create_api_app(tracker).test_client() as client:
            resp = await client.post('/ingest', json=EXAMPLE_EVENT, headers=_auth(_INGEST_TOKEN))
            assert resp.status_code == 404
    _run(_inner())


# --- /api/* ---

def test_health_needs_no_token_and_everything_else_does():
    async def _inner():
        async with create_api_app(_tracker()).test_client() as client:
            assert (await client.get('/api/health')).status_code == 200
            for path in ('/api/groups', '/api/servers', '/api/groups/deadbeef'):
                resp = await client.get(path)
                assert resp.status_code == 401, path
                assert resp.headers.get('WWW-Authenticate') == 'Bearer'
    _run(_inner())


def test_a_read_only_token_reads_but_cannot_mutate():
    async def _inner():
        tracker = _tracker()
        fp, _ = tracker.ingest_event(parse_event(EXAMPLE_EVENT))
        token, _ = tracker.create_api_token('1', ttl_hours=24, read_only=True)
        async with create_api_app(tracker).test_client() as client:
            assert (await client.get('/api/groups', headers=_auth(token))).status_code == 200
            resp = await client.post(f'/api/groups/{fp}/mute', headers=_auth(token))
            assert resp.status_code == 403
            assert (await resp.get_json())['error'] == 'this token is read-only'
        details = tracker.get_group_details(fp)
        assert details is not None and details.status == 'active'
    _run(_inner())


def test_a_read_only_token_may_head_and_options():
    async def _inner():
        tracker = _tracker()
        token, _ = tracker.create_api_token('1', ttl_hours=24, read_only=True)
        async with create_api_app(tracker).test_client() as client:
            for method in ('HEAD', 'OPTIONS'):
                resp = await client.open('/api/groups', method=method, headers=_auth(token))
                assert resp.status_code == 200, method
    _run(_inner())


def test_a_read_write_token_mutates():
    async def _inner():
        tracker = _tracker()
        fp, _ = tracker.ingest_event(parse_event(EXAMPLE_EVENT))
        token, _ = tracker.create_api_token('1', ttl_hours=24)
        async with create_api_app(tracker).test_client() as client:
            resp = await client.post(f'/api/groups/{fp}/resolve', headers=_auth(token))
            assert resp.status_code == 200
            assert (await resp.get_json())['status'] == 'resolved'
    _run(_inner())


# --- Tokens ---

def test_token_lifetime_defaults_are_30_days_and_a_year(monkeypatch):
    monkeypatch.delenv('API_TOKEN_DEFAULT_TTL_HOURS', raising=False)
    monkeypatch.delenv('API_TOKEN_MAX_TTL_HOURS', raising=False)
    for config in (TrackerConfig(), from_env()):
        assert config.api_token_default_ttl_hours == 30 * 24
        assert config.api_token_max_ttl_hours == 365 * 24


def test_created_message_says_when_a_token_is_read_only():
    assert _format_api_token_created_message('t', 0, '', read_only=True).startswith(
        'Read-only token')
    assert _format_api_token_created_message('t', 0, '').startswith('Token')
    assert '--token' not in _format_api_token_created_message('t', 0, '')


def test_tokens_from_before_scopes_keep_write_access(tmp_path, monkeypatch):
    path = str(tmp_path / 'v2.db')
    # pylint: disable=protected-access
    with monkeypatch.context() as m:
        m.setattr(db, '_MIGRATIONS', db._MIGRATIONS[:2])
        m.setattr(db, 'SCHEMA_VERSION', 2)
        conn = db.init_db(TrackerConfig(db_path=path))
        conn.execute("INSERT INTO api_tokens (token_hash, discord_id, created_at, expires_at) "
                     "VALUES ('h', '1', 0, 9999999999)")
        conn.commit()
        conn.close()
    conn = db.init_db(TrackerConfig(db_path=path))
    assert conn.execute("SELECT scope FROM api_tokens WHERE token_hash = 'h'").fetchone()[0] \
        == 'write'
    conn.close()

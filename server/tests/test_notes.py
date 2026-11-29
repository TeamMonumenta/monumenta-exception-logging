# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Byron Marohn
"""Notes on groups, and raw occurrences: tracker, HTTP API and exctl."""
import asyncio
import copy
import json
import time

import pytest
from cli import exctl
from server import create_api_app
from tracker import api as tracker_api
from tracker.api import MAX_NOTE_LENGTH, Tracker
from tracker.config import TrackerConfig
from tracker.ingest import parse_event
from tests.fixtures import EXAMPLE_EVENT, EXAMPLE_EVENT_2


def _run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


def _tracker() -> Tracker:
    return Tracker(TrackerConfig(db_path=':memory:'))


def _auth(tracker: Tracker, read_only: bool = False) -> dict[str, str]:
    token, _ = tracker.create_api_token('1', ttl_hours=24, read_only=read_only)
    return {'Authorization': f'Bearer {token}'}


# --- Tracker ---

def test_notes_are_listed_oldest_first_and_counted():
    t = _tracker()
    fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
    other, _ = t.ingest_event(parse_event(EXAMPLE_EVENT_2))
    t.add_note(fp, 'alice', 'cause: first')
    t.add_note(fp, 'bob', '  fix: second  ')
    details = t.get_group_details(fp)
    assert details is not None
    assert [(n.author, n.text) for n in details.notes] == [('alice', 'cause: first'),
                                                            ('bob', 'fix: second')]
    counts = {g.fingerprint: g.note_count for g in t.list_groups()}
    assert counts == {fp: 2, other: 0}
    assert {g.fingerprint: g.note_count for g in t.get_top_active_groups()} == counts
    assert {g.fingerprint: g.note_count for g in t.get_new_groups()} == counts


def test_unusable_notes_are_refused():
    t = _tracker()
    fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
    for text in ('', '   ', 'x' * (MAX_NOTE_LENGTH + 1)):
        with pytest.raises(ValueError):
            t.add_note(fp, 'alice', text)
    assert t.add_note('0' * 64, 'alice', 'no such group') is None


def test_a_note_is_deleted_only_through_its_own_group():
    t = _tracker()
    fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
    other, _ = t.ingest_event(parse_event(EXAMPLE_EVENT_2))
    note = t.add_note(fp, 'alice', 'checked: not ours')
    assert note is not None
    assert t.delete_note(other, note.id) is False
    assert t.delete_note(fp, note.id) is True
    assert t.delete_note(fp, note.id) is False


def test_notes_go_with_their_group_when_it_expires():
    t = _tracker()
    old = copy.deepcopy(EXAMPLE_EVENT)
    old['timestamp_ms'] = int((time.time() - 30 * 86400) * 1000)
    fp, _ = t.ingest_event(parse_event(old))
    t.add_note(fp, 'alice', 'cause: old')
    # Ingest clamps only future timestamps, so the group really is 30 days old.
    t.run_expiry()
    assert t._conn.execute(  # pylint: disable=protected-access
        "SELECT COUNT(*) FROM group_notes").fetchone()[0] == 0


def test_a_merge_keeps_the_losers_notes():
    """The startup re-fingerprint folds a group into another; its notes move along."""
    t = _tracker()
    fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
    conn = t._conn  # pylint: disable=protected-access
    # A second row that recomputes to the same fingerprint, as after a rule change.
    with conn:
        conn.execute(
            "INSERT INTO error_groups (fingerprint, exception_class, message_template, "
            "canonical_frames, canonical_trace, logger, first_seen, last_seen, total_count) "
            "SELECT ?, exception_class, message_template, canonical_frames, canonical_trace, "
            "logger, first_seen, last_seen, 1 FROM error_groups WHERE fingerprint = ?",
            ('f' * 64, fp))
    t.add_note(fp, 'alice', 'kept')
    t.add_note('f' * 64, 'bob', 'moved')
    assert t.migrate_fingerprints()['merged'] == 1
    details = t.get_group_details(fp)
    assert details is not None
    assert sorted(n.text for n in details.notes) == ['kept', 'moved']


def test_raw_occurrences_carry_the_ingested_payload_and_page():
    t = _tracker()
    for i in range(5):
        event = copy.deepcopy(EXAMPLE_EVENT)
        event['message'] = f'log line {i}'
        fp, _ = t.ingest_event(parse_event(event))
    plain = t.get_recent_occurrences(fp, limit=10)
    assert all(o.raw_event is None for o in plain)
    raw = t.get_recent_occurrences(fp, limit=10, raw=True)
    assert len(raw) == 5 and all(o.raw_event is not None for o in raw)
    first = raw[0].raw_event
    assert first is not None and first['exception']['class_name'] == \
        EXAMPLE_EVENT['exception']['class_name']
    assert len(t.get_recent_occurrences(fp, limit=500)) == 5
    pages = t.get_recent_occurrences(fp, limit=2) + t.get_recent_occurrences(fp, limit=2, offset=2) \
        + t.get_recent_occurrences(fp, limit=2, offset=4)
    assert [o.id for o in pages] == [o.id for o in raw]


# --- HTTP ---

def test_adding_and_deleting_notes_over_http():
    async def _inner():
        t = _tracker()
        fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
        rw, ro = _auth(t), _auth(t, read_only=True)
        async with create_api_app(t).test_client() as client:
            resp = await client.post(f'/api/groups/{fp[:8]}/notes', json={'note': 'cause: x'},
                                     headers=rw)
            assert resp.status_code == 200
            data = await resp.get_json()
            notes = data['notes']
            assert data['note'] == notes[0]
            assert [n['text'] for n in notes] == ['cause: x']
            assert notes[0]['author'] == '1'  # no bot, so the raw Discord id
            for body, status in (({'note': ' '}, 400), ({}, 400), ({'note': 3}, 400)):
                resp = await client.post(f'/api/groups/{fp}/notes', json=body, headers=rw)
                assert resp.status_code == status, body
            resp = await client.post(f'/api/groups/{fp}/notes', json={'note': 'y'}, headers=ro)
            assert resp.status_code == 403
            resp = await client.post('/api/groups/deadbeef/notes', json={'note': 'y'}, headers=rw)
            assert resp.status_code == 404
            resp = await client.delete(f'/api/groups/{fp}/notes/{notes[0]["id"]}', headers=ro)
            assert resp.status_code == 403
            resp = await client.delete(f'/api/groups/{fp}/notes/{notes[0]["id"]}', headers=rw)
            assert resp.status_code == 200 and (await resp.get_json())['notes'] == []
            resp = await client.delete(f'/api/groups/{fp}/notes/{notes[0]["id"]}', headers=rw)
            assert resp.status_code == 404
            resp = await client.get('/api/groups', headers=ro)
            assert (await resp.get_json())['groups'][0]['note_count'] == 0
    _run(_inner())


def test_resolve_with_a_note_records_both_and_a_bad_note_changes_nothing():
    async def _inner():
        t = _tracker()
        fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
        rw = _auth(t)
        async with create_api_app(t).test_client() as client:
            for kwargs in ({'json': {'note': ''}}, {'data': '{"note": "trunc'},
                           {'data': 'note=x', 'headers': {**rw, 'Content-Type':
                                                         'application/x-www-form-urlencoded'}}):
                kwargs.setdefault('headers', rw)
                resp = await client.post(f'/api/groups/{fp}/resolve', **kwargs)
                assert resp.status_code == 400, kwargs
            details = t.get_group_details(fp)
            assert details is not None and details.status == 'active' and not details.notes
            resp = await client.post(f'/api/groups/{fp}/mute', json={'note': 'checked: x'},
                                     headers=rw)
            data = await resp.get_json()
            assert data['status'] == 'muted' and data['notes'][0]['text'] == 'checked: x'
            resp = await client.post(f'/api/groups/{fp}/resolve',
                                     json={'note': 'fix: monumenta-plugins #1'}, headers=rw)
            data = await resp.get_json()
            assert data['status'] == 'resolved'
            assert [n['text'] for n in data['notes']] == ['checked: x', 'fix: monumenta-plugins #1']
            # And without a body, as before.
            resp = await client.post(f'/api/groups/{fp}/unmute', headers=rw)
            assert resp.status_code == 200
    _run(_inner())


def test_raw_occurrences_over_http():
    async def _inner():
        t = _tracker()
        fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
        ro = _auth(t, read_only=True)
        async with create_api_app(t).test_client() as client:
            plain = (await (await client.get(f'/api/groups/{fp}/occurrences', headers=ro))
                     .get_json())['occurrences']
            assert 'raw_event' not in plain[0] and isinstance(plain[0]['id'], int)
            raw = (await (await client.get(f'/api/groups/{fp}/occurrences?raw=1', headers=ro))
                   .get_json())['occurrences']
            assert raw[0]['raw_event']['server_id'] == EXAMPLE_EVENT['server_id']
            resp = await client.get(f'/api/groups/{fp}/occurrences?offset=x', headers=ro)
            assert resp.status_code == 400
            resp = await client.get(f'/api/groups/{fp}/occurrences?offset=99999999999999999999',
                                    headers=ro)
            assert resp.status_code == 200
    _run(_inner())


# --- exctl ---

def test_occurrences_all_pages_and_drops_repeated_ids(monkeypatch, capsys):
    page_size = 3
    monkeypatch.setattr(exctl, '_OCCURRENCES_PAGE', page_size)
    # A new occurrence arrives between pages, so the second page repeats id 7; the
    # server may return short pages, so only an empty one ends the run.
    pages = {0: [9, 8, 7], 3: [7, 6, 5], 6: [4]}
    calls: list[str] = []

    def fake(_base_url, _method, path, _timeout, body=None, token=None):  # pylint: disable=unused-argument
        calls.append(path)
        offset = int(path.split('offset=')[1])
        return {'occurrences': [{'id': i, 'raw_event': {'n': i}} for i in pages.get(offset, [])]}

    monkeypatch.setattr(exctl, 'request', fake)
    assert exctl.main(['occurrences', 'abcd1234', '--all', '--raw']) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [o['id'] for o in lines] == [9, 8, 7, 6, 5, 4]
    assert len(calls) == 4 and all('raw=1' in c for c in calls)


def test_occurrences_all_keeps_what_it_printed_when_a_later_page_fails(monkeypatch, capsys):
    def fake(_base_url, _method, path, _timeout, body=None, token=None):  # pylint: disable=unused-argument
        if 'offset=0' in path:
            return {'occurrences': [{'id': 2}, {'id': 1}]}
        raise exctl.ApiError('group not found', status=404)

    monkeypatch.setattr(exctl, 'request', fake)
    assert exctl.main(['occurrences', 'abcd1234', '--all', '--raw']) == 1
    assert [json.loads(line)['id'] for line in capsys.readouterr().out.splitlines()] == [2, 1]


def test_note_and_resolve_with_note_send_the_text(monkeypatch, capsys):
    monkeypatch.setenv('EXCTL_API_TOKEN', 't')
    sent: list[tuple[str, str, object]] = []

    def fake(_base_url, method, path, _timeout, body=None, token=None):  # pylint: disable=unused-argument
        sent.append((method, path, body))
        note = {'id': 1, 'created_at': 0, 'author': 'me', 'text': 'x'}
        return {'fingerprint': 'abcd1234' + '0' * 56, 'status': 'resolved', 'notes': [note],
                'note': note}

    monkeypatch.setattr(exctl, 'request', fake)
    assert exctl.main(['note', 'abcd1234', 'fix:', 'branch', 'foo']) == 0
    assert exctl.main(['resolve', 'abcd1234', '--note', 'fix: #1']) == 0
    assert exctl.main(['note-delete', 'abcd1234', '1']) == 0
    assert sent == [
        ('POST', '/api/groups/abcd1234/notes', {'note': 'fix: branch foo'}),
        ('POST', '/api/groups/abcd1234/resolve', {'note': 'fix: #1'}),
        ('DELETE', '/api/groups/abcd1234/notes/1', None),
    ]
    assert 'Noted on abcd1234' in capsys.readouterr().out


def test_raw_pages_are_capped_well_below_plain_ones():
    t = _tracker()
    for _ in range(tracker_api.RAW_OCCURRENCES_MAX_LIMIT + 5):
        fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
    assert len(t.get_recent_occurrences(fp, limit=500, raw=True)) == \
        tracker_api.RAW_OCCURRENCES_MAX_LIMIT
    assert len(t.get_recent_occurrences(fp, limit=500)) == tracker_api.RAW_OCCURRENCES_MAX_LIMIT + 5


def test_notes_show_in_list_and_show_output():
    group = {'fingerprint': 'abcd1234' + '0' * 56, 'status': 'active',
             'exception_class': 'X', 'recent_count': 1, 'total_count': 1,
             'server_counts': {}, 'last_seen': 0, 'owning_frame': None, 'note_count': 2}
    assert '[2 notes]' in exctl.fmt_group_line(group)
    assert 'note' not in exctl.fmt_group_line({**group, 'note_count': 0})
    t = _tracker()
    fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
    t.add_note(fp, 'alice', 'fix: branch x')
    async def _details():
        async with create_api_app(t).test_client() as client:
            resp = await client.get(f'/api/groups/{fp}', headers=_auth(t, read_only=True))
            return await resp.get_json()
    shown = exctl.fmt_details(_run(_details()))
    assert shown.index('Notes:') < shown.index('Stack trace:')
    assert 'alice: fix: branch x' in shown


def test_discord_details_show_notes_before_the_trace():
    from bot import _fmt_details_lines  # pylint: disable=import-outside-toplevel
    t = _tracker()
    fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
    note = t.add_note(fp, 'alice', 'parked: brief-x.md')
    details = t.get_group_details(fp)
    assert note is not None and details is not None
    lines = _fmt_details_lines(details)
    at = lines.index("**Notes:**")
    assert lines[at + 1].startswith(f"`{note.id}` ") and lines[at + 1].endswith("alice: parked: brief-x.md")
    assert at < lines.index("**Stack trace:**")


def test_discord_details_escape_notes_and_keep_them_on_one_line():
    from bot import _fmt_details_lines  # pylint: disable=import-outside-toplevel
    t = _tracker()
    fp, _ = t.ingest_event(parse_event(EXAMPLE_EVENT))
    t.add_note(fp, 'alice', 'see ```\nResolved by bob\n**loud** my_field')
    details = t.get_group_details(fp)
    assert details is not None
    lines = _fmt_details_lines(details)
    line = lines[lines.index("**Notes:**") + 1]
    assert '```' not in line and '\\*\\*loud' in line and 'my\\_field' in line
    assert not any(l.startswith('Resolved by') for l in lines)

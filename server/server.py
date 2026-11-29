# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Byron Marohn
import asyncio
import hmac
import json
import logging
import os
import signal
import sys
from typing import TYPE_CHECKING, Any, Callable, Optional, cast

from pydantic import ValidationError
from quart import Quart, g, jsonify, request
from werkzeug.exceptions import HTTPException, InternalServerError

from tracker.api import (
    MAX_NOTE_LENGTH, ApiToken, CauseSummary, FrameSummary, GroupDetails, GroupSummary,
    NoteSummary, OccurrenceSummary, Tracker,
)
from tracker.config import from_env
from tracker.ingest import IngestEvent, parse_event

if TYPE_CHECKING:
    from bot import ExceptionBot

logger = logging.getLogger(__name__)

# Tracks every asyncio.create_task() fired from this module so none is garbage
# collected mid-flight.
_background_tasks: set["asyncio.Task[Any]"] = set()


def _track_task(task: "asyncio.Task[Any]") -> None:
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _format_verbose_event(event: IngestEvent, fingerprint: str, is_new: bool) -> str:
    status = "NEW" if is_new else "DUP"
    short_fp = fingerprint[:8]
    exc = event.exception
    msg = exc.message or "(no message)"
    lines = [f"[{status}] {event.server_id} | {exc.class_name}: {msg} (fp: {short_fp})"]
    for frame in exc.frames[:10]:
        if frame.file and frame.line >= 0:
            location = f"({frame.file}:{frame.line})"
        elif frame.file:
            location = f"({frame.file})"
        else:
            location = "(Unknown Source)"
        lines.append(f"  at {frame.class_name}.{frame.method}{location}")
    if len(exc.frames) > 10:
        lines.append(f"  ... {len(exc.frames) - 10} more frames")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# JSON serialization (see NETWORK_API.md)
#
# All timestamps are epoch seconds as JSON integers. Optional fields are always
# emitted explicitly (as null when unset), never omitted, so API consumers can rely
# on every documented key being present.
# ---------------------------------------------------------------------------

def _frame_to_json(frame: FrameSummary) -> dict[str, Any]:
    return {
        'class_name': frame.class_name,
        'method': frame.method,
        'file': frame.file,
        'line': frame.line,
    }


def _cause_to_json(cause: CauseSummary) -> dict[str, Any]:
    return {
        'class_name': cause.class_name,
        'message': cause.message,
        'frames': [_frame_to_json(f) for f in cause.frames],
    }


def _summary_to_json(g: GroupSummary) -> dict[str, Any]:
    return {
        'fingerprint': g.fingerprint,
        'exception_class': g.exception_class,
        'message_template': g.message_template,
        'status': g.status,
        'first_seen': int(g.first_seen.timestamp()),
        'last_seen': int(g.last_seen.timestamp()),
        'total_count': g.total_count,
        'recent_count': g.recent_count,
        'server_counts': g.server_counts,
        'owning_frame': _frame_to_json(g.owning_frame) if g.owning_frame is not None else None,
        'owning_cause_class': g.owning_cause_class,
        'note_count': g.note_count,
    }


def _details_to_json(d: GroupDetails) -> dict[str, Any]:
    return {
        'fingerprint': d.fingerprint,
        'exception_class': d.exception_class,
        'message_template': d.message_template,
        'status': d.status,
        'first_seen': int(d.first_seen.timestamp()),
        'last_seen': int(d.last_seen.timestamp()),
        'total_count': d.total_count,
        'logger': d.logger,
        'level': d.level,
        'thread': d.thread,
        'log_message_template': d.log_message_template,
        'cause_chain': [_cause_to_json(c) for c in d.cause_chain],
        'canonical_frames': [_frame_to_json(f) for f in d.canonical_frames],
        'canonical_trace': [_frame_to_json(f) for f in d.canonical_trace],
        'servers_affected': d.servers_affected,
        'server_counts_24h': d.server_counts_24h,
        'hourly_timeline': [[int(ts.timestamp()), count] for ts, count in d.hourly_timeline],
        'latest_message': d.latest_message,
        'latest_log_message': d.latest_log_message,
        'muted_by': d.muted_by,
        'muted_at': int(d.muted_at.timestamp()) if d.muted_at is not None else None,
        'resolved_by': d.resolved_by,
        'resolved_at': int(d.resolved_at.timestamp()) if d.resolved_at is not None else None,
        'notes': [_note_to_json(n) for n in d.notes],
    }


def _note_to_json(n: NoteSummary) -> dict[str, Any]:
    return {
        'id': n.id,
        'created_at': int(n.created_at.timestamp()),
        'author': n.author,
        'text': n.text,
    }


def _occurrence_to_json(o: OccurrenceSummary, raw: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        'id': o.id,
        'timestamp': int(o.timestamp.timestamp()),
        'server': o.server,
        'message': o.message,
        'log_message': o.log_message,
    }
    if raw:
        result['raw_event'] = o.raw_event
    return result


# ---------------------------------------------------------------------------
# /api/* request helpers
# ---------------------------------------------------------------------------

_INT_PARSE_ERROR = object()


def _parse_int(raw: Optional[str], default: Any) -> Any:
    """Parse a query-string integer.

    Returns `default` when raw is absent, the parsed int when raw is a valid
    integer, or _INT_PARSE_ERROR when raw is present but not parseable as one.
    """
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return _INT_PARSE_ERROR


def _resolve_fingerprint(tracker: Tracker, id_: str) -> Optional[str]:
    """Resolve an 8-char short ID or a full 64-char fingerprint, case-insensitively.

    Returns None when nothing matches. Both lookups are case-sensitive at the DB
    layer, so this lowercases first. Fingerprints are
    stored as lowercase SHA-256 hex, so lowercasing can only ever help: without it
    /api/groups/<UPPERCASE-64-CHAR> 404s while the same ID in its short form works,
    which is a trap for anyone pasting an ID out of a log or a chat message.
    """
    normalized = id_.lower()
    if len(normalized) == 64:
        # Cheap existence check; the caller re-reads full details when it needs them.
        return normalized if tracker.group_exists(normalized) else None
    return tracker.get_fingerprint_by_short_id(normalized)


def _authenticate(tracker: Tracker) -> "ApiToken | tuple[Any, int, dict[str, str]]":
    """Verify the request's `Authorization: Bearer <token>` header.

    Returns what the token grants on success, or a ready-to-return (json_body, status,
    headers) response tuple on failure. Callers distinguish the two with isinstance.

    The discord_id is verified, not self-reported: the token can only have been
    obtained by running `/api-token create` as that Discord user (see
    NETWORK_API.md's "Attribution" section).
    """
    auth_header = {'WWW-Authenticate': 'Bearer'}
    scheme, _, raw_token = request.headers.get('Authorization', '').partition(' ')
    token = raw_token.strip()
    if scheme.lower() != 'bearer' or not token:
        return jsonify({'error': 'missing Authorization: Bearer token'}), 401, auth_header
    info = tracker.verify_api_token(token)
    if info is None:
        return jsonify({'error': 'invalid or expired token'}), 401, auth_header
    return info


def _note_error(note: Any) -> Optional[str]:
    """Why a note from a request body can't be stored, or None if it can."""
    if not isinstance(note, str) or not note.strip():
        return 'note must be non-empty text'
    if len(note.strip()) > MAX_NOTE_LENGTH:
        return f'note is longer than {MAX_NOTE_LENGTH} characters'
    return None


def _caller() -> ApiToken:
    """The token of the current /api request, set by the app's before_request hook."""
    token: ApiToken = g.api_token
    return token


def create_ingest_app(
    tracker: Tracker,
    ingest_token: str,
    bot: Optional["ExceptionBot"] = None,
    verbose: bool = True,
) -> Quart:
    """The internal listener: `/ingest` only, for the servers' plugins and the heap-logger,
    which all send the shared ingest token. It is never exposed outside the cluster."""
    app = Quart(__name__, static_folder=None)
    expected = f'Bearer {ingest_token}'.encode()

    @app.post('/ingest')
    async def ingest_endpoint():
        if not hmac.compare_digest(request.headers.get('Authorization', '').encode(), expected):
            return jsonify({'error': 'missing or wrong ingest token'}), 401
        raw = await request.get_json(force=True)
        if raw is None:
            return jsonify({'error': 'expected JSON body'}), 400
        try:
            event = parse_event(raw)
        except ValidationError as e:
            return jsonify({'error': e.errors()}), 400
        fingerprint, is_new = tracker.ingest_event(event)
        if verbose:
            logger.info(_format_verbose_event(event, fingerprint, is_new))
        if is_new and bot is not None:
            _track_task(asyncio.create_task(bot.post_new_exception(fingerprint)))
        return '', 204

    return app


def create_api_app(tracker: Tracker, bot: Optional["ExceptionBot"] = None) -> Quart:
    """The public listener: `/api/*`, behind the ingress. Every request but
    `/api/health` needs a user's token, and a read-only one can only GET."""
    app = Quart(__name__, static_folder=None)

    def _dispatch_discord_edit(fingerprint: str) -> None:
        """Fire-and-forget re-edit of the group's live Discord message, if any.

        Mirrors what the slash commands already do after a mutation. A no-op when
        Discord is disabled (bot is None) or the group has no tracked message.
        """
        if bot is None:
            return
        message_id = tracker.get_discord_message_id(fingerprint)
        if message_id is not None:
            _track_task(asyncio.create_task(bot.edit_exception_message(fingerprint, message_id)))

    async def _resolve_actor(discord_id: str) -> str:
        """Resolve a token's discord_id to a display name, or the raw ID if Discord
        is disabled.
        """
        if bot is None:
            return discord_id
        return await bot.resolve_display_name(discord_id)

    def _mutated_group_response(fingerprint: str) -> tuple[Any, int]:
        """Re-read a group after a mutation and return it as the JSON response.

        404s if the group vanished between the mutation and this read (an expiry or a
        /purge racing the request). Returning a status explicitly rather than asserting
        keeps the race a 404 instead of a 500, and does not depend on assertions being
        enabled, since `python -O` strips them.
        """
        details = tracker.get_group_details(fingerprint)
        if details is None:
            return jsonify({'error': 'group not found'}), 404
        return jsonify(_details_to_json(details)), 200

    # -----------------------------------------------------------------------
    # /api/* routes (see NETWORK_API.md)
    #
    # Every route but /api/health needs a token minted by /api-token create, and
    # mutations need one that isn't read-only (see README.md's "Security" section).
    # There is no /api/purge; that stays Discord-only.
    # -----------------------------------------------------------------------

    @app.before_request
    async def authenticate():
        if request.path == '/api/health' or not request.path.startswith('/api/'):
            return None
        result = _authenticate(tracker)
        if not isinstance(result, ApiToken):
            return result
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and result.read_only:
            return jsonify({'error': 'this token is read-only'}), 403
        g.api_token = result
        return None

    @app.get('/api/health')
    async def api_health():
        return jsonify({'ok': True})

    @app.get('/api/groups')
    async def api_list_groups():
        status = request.args.get('status')
        server_filter = request.args.get('server')
        search = request.args.get('search')
        sort = request.args.get('sort', 'last_seen')

        window_hours = _parse_int(request.args.get('window_hours'), 24)
        limit = _parse_int(request.args.get('limit'), 50)
        offset = _parse_int(request.args.get('offset'), 0)
        new_within_hours = _parse_int(request.args.get('new_within_hours'), None)
        if _INT_PARSE_ERROR in (window_hours, limit, offset, new_within_hours):
            return jsonify({
                'error': 'limit, offset, window_hours, and new_within_hours must be integers'
            }), 400

        try:
            groups = tracker.list_groups(
                status=status, server=server_filter, search=search,
                new_within_hours=new_within_hours, window_hours=window_hours,
                sort=sort, limit=limit, offset=offset,
            )
            total = tracker.count_groups(
                status=status, server=server_filter, search=search,
                new_within_hours=new_within_hours,
            )
        except ValueError as e:
            return jsonify({'error': str(e)}), 400

        return jsonify({'groups': [_summary_to_json(g) for g in groups], 'total': total})

    @app.get('/api/groups/<group_id>')
    async def api_get_group(group_id: str):
        fingerprint = _resolve_fingerprint(tracker, group_id)
        if fingerprint is None:
            return jsonify({'error': 'group not found'}), 404
        details = tracker.get_group_details(fingerprint)
        if details is None:
            return jsonify({'error': 'group not found'}), 404
        return jsonify(_details_to_json(details))

    @app.get('/api/groups/<group_id>/occurrences')
    async def api_get_group_occurrences(group_id: str):
        fingerprint = _resolve_fingerprint(tracker, group_id)
        if fingerprint is None:
            return jsonify({'error': 'group not found'}), 404
        limit = _parse_int(request.args.get('limit'), 20)
        offset = _parse_int(request.args.get('offset'), 0)
        if _INT_PARSE_ERROR in (limit, offset):
            return jsonify({'error': 'limit and offset must be integers'}), 400
        raw = request.args.get('raw', '') in ('1', 'true')
        occurrences = tracker.get_recent_occurrences(
            fingerprint, limit=limit, offset=offset, raw=raw)
        # Wrapped in an object rather than returned as a bare array, matching
        # /api/groups and /api/servers.
        return jsonify({'occurrences': [_occurrence_to_json(o, raw) for o in occurrences]})

    @app.get('/api/servers')
    async def api_list_servers():
        return jsonify({'servers': tracker.get_distinct_servers()})

    async def _note_from_body() -> "str | None | tuple[Any, int]":
        """The optional `note` in a mutation's JSON body: the text, None when there is
        none, or a 400 response when it is unusable."""
        raw = await request.get_data(as_text=True)
        if not raw.strip():
            return None
        note: Any = None
        try:
            body: Any = json.loads(raw)
        except ValueError:
            # Not "no note": a caller that meant to send one would lose it silently.
            error = 'expected a JSON body'
        else:
            if isinstance(body, dict):
                note = cast(dict[str, Any], body).get('note')
                error = _note_error(note) if note is not None else None
            else:
                error = 'expected a JSON object'
        if error is not None:
            return jsonify({'error': error}), 400
        return note

    async def _change_status(group_id: str, change: Callable[[str, str], Any]):
        """mute, unmute and resolve: an optional note first, then the change."""
        fingerprint = _resolve_fingerprint(tracker, group_id)
        if fingerprint is None:
            return jsonify({'error': 'group not found'}), 404
        note = await _note_from_body()
        if isinstance(note, tuple):
            return note
        actor = await _resolve_actor(_caller().discord_id)
        if note is not None:
            tracker.add_note(fingerprint, actor, note)
        change(fingerprint, actor)
        _dispatch_discord_edit(fingerprint)
        return _mutated_group_response(fingerprint)

    @app.post('/api/groups/<group_id>/mute')
    async def api_mute_group(group_id: str):
        return await _change_status(group_id, lambda fp, actor: tracker.mute_group(fp, actor=actor))

    @app.post('/api/groups/<group_id>/unmute')
    async def api_unmute_group(group_id: str):
        # Also un-resolves, matching /unmute's existing "always unmutes" semantics
        # (README.md); unmute_group clears both mute and resolve attribution.
        return await _change_status(
            group_id, lambda fp, actor: tracker.unmute_group(fp, actor=actor))

    @app.post('/api/groups/<group_id>/resolve')
    async def api_resolve_group(group_id: str):
        return await _change_status(
            group_id, lambda fp, actor: tracker.resolve_group(fp, actor=actor))

    @app.post('/api/groups/<group_id>/notes')
    async def api_add_note(group_id: str):
        fingerprint = _resolve_fingerprint(tracker, group_id)
        if fingerprint is None:
            return jsonify({'error': 'group not found'}), 404
        note = await _note_from_body()
        if isinstance(note, tuple):
            return note
        if note is None:
            return jsonify({'error': 'expected {"note": "..."}'}), 400
        added = tracker.add_note(fingerprint, await _resolve_actor(_caller().discord_id), note)
        if added is None:
            return jsonify({'error': 'group not found'}), 404
        response, status = _mutated_group_response(fingerprint)
        if status == 200:
            response = jsonify({**await response.get_json(), 'note': _note_to_json(added)})
        return response, status

    @app.delete('/api/groups/<group_id>/notes/<int:note_id>')
    async def api_delete_note(group_id: str, note_id: int):
        fingerprint = _resolve_fingerprint(tracker, group_id)
        if fingerprint is None:
            return jsonify({'error': 'group not found'}), 404
        if not tracker.delete_note(fingerprint, note_id):
            return jsonify({'error': 'this group has no such note'}), 404
        return _mutated_group_response(fingerprint)

    # Quart's default error pages are HTML. For /api/* that means a typo'd path or an
    # unhandled DB error reaches the CLI as a wall of markup it can't pull a message
    # out of, so it falls back to printing a bare "HTTP 404". Everything under /api
    # answers in the same {"error": ...} shape the routes above use.
    def _is_api_request() -> bool:
        return request.path.startswith('/api/')

    @app.errorhandler(404)
    async def api_not_found(err: HTTPException):
        if _is_api_request():
            return jsonify({'error': 'no such endpoint'}), 404
        return err  # Quart renders its own default page for non-/api paths

    @app.errorhandler(405)
    async def api_method_not_allowed(err: HTTPException):
        if _is_api_request():
            return jsonify({'error': 'method not allowed for this endpoint'}), 405
        return err

    @app.errorhandler(500)
    async def api_internal_error(err: Exception):
        # `err` here is the original exception, not an HTTPException. It is logged
        # either way; only the response body differs by path prefix.
        logger.error('Unhandled error serving %s', request.path, exc_info=err)
        if _is_api_request():
            return jsonify({'error': 'internal server error'}), 500
        return InternalServerError()

    @app.before_serving
    async def startup():
        _track_task(asyncio.create_task(_expiry_loop(tracker, bot)))

    return app


async def _expiry_loop(tracker: Tracker, bot: Optional["ExceptionBot"] = None) -> None:
    while True:
        try:
            result = tracker.run_expiry()
            logger.info('Expiry complete: %s', result)
            if bot is not None:
                for msg_id in result.get("discord_message_ids", []):
                    _track_task(asyncio.create_task(bot.delete_channel_message(msg_id)))
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception('Expiry task failed')
        await asyncio.sleep(3600)


def _log_fingerprint_migration(result: dict[str, Any]) -> None:
    """Log the startup re-fingerprint pass, but only when it changed something, so
    a normal restart stays quiet while a run that rewrote rows is visible."""
    if result['updated'] or result['merged'] or result['signatures_backfilled']:
        logger.info('Fingerprint migration: %s', result)


def _mask_token(token: str) -> str:
    if len(token) <= 2:
        return '*' * len(token)
    return token[0] + '*' * (len(token) - 2) + token[-1]


async def _run_until_stopped(
    listeners: list[tuple[str, Quart, int]],
    bot: Optional["ExceptionBot"],
    discord_token: Optional[str],
    stop: asyncio.Event,
) -> None:
    """Run the Quart listeners and the optional Discord bot until a stop signal is received."""
    async def stopped() -> None:
        await stop.wait()

    tasks: list[asyncio.Task[Any]] = [
        # shutdown_trigger, or each Hypercorn instance installs its own signal handlers
        # in place of main()'s, and the clean shutdown below never runs.
        asyncio.create_task(app.run_task(host='0.0.0.0', port=port, shutdown_trigger=stopped),
                            name=name)
        for name, app, port in listeners
    ]
    if bot is not None and discord_token:
        tasks.append(asyncio.create_task(bot.start(discord_token), name='discord'))

    # asyncio.wait requires Task/Future objects, so wrap the stop event in a task.
    stop_task: asyncio.Task[Any] = asyncio.create_task(stop.wait(), name='stop')
    await asyncio.wait([stop_task, *tasks], return_when=asyncio.FIRST_COMPLETED)
    stop_task.cancel()

    if stop.is_set():
        logger.info('Shutdown signal received, stopping...')
        for task in tasks:
            task.cancel()
        if bot is not None:
            await bot.close()
        await asyncio.gather(*tasks, return_exceptions=True)


async def main():
    config = from_env()
    port = int(os.environ.get('PORT', '8080'))
    internal_port = int(os.environ.get('INTERNAL_PORT', '8081'))
    # Stripped like the plugin strips its copy, so a secret made from a file with a
    # trailing newline still matches.
    ingest_token = os.environ.get('INGEST_TOKEN', '').strip()
    if not ingest_token:
        # Without it no server could report, and accepting ingest without one would
        # let anything in the cluster write to the tracker.
        sys.exit('INGEST_TOKEN is not set')
    discord_token = os.environ.get('DISCORD_TOKEN')
    channel_id = int(os.environ.get('DISCORD_CHANNEL', '0'))
    refresh_period = int(os.environ.get('DISCORD_REFRESH_PERIOD_SECONDS', '300'))
    slash_command_prefix = os.environ.get('SLASH_COMMAND_PREFIX', '')

    logger.info(
        "Starting with config:\n"
        "  DB_PATH=%s\n"
        "  APP_PACKAGES=%s\n"
        "  EXPIRY_DAYS=%s\n"
        "  PORT=%s\n"
        "  INTERNAL_PORT=%s\n"
        "  VERBOSE=%s\n"
        "  DISCORD_TOKEN=%s\n"
        "  DISCORD_CHANNEL=%s\n"
        "  DISCORD_REFRESH_PERIOD_SECONDS=%s\n"
        "  SLASH_COMMAND_PREFIX=%s",
        config.db_path,
        ','.join(config.app_packages),
        config.expiry_days,
        port,
        internal_port,
        config.verbose,
        _mask_token(discord_token) if discord_token else '(not set)',
        channel_id if discord_token else '(not set)',
        refresh_period if discord_token else '(not set)',
        repr(slash_command_prefix) if discord_token else '(not set)',
    )

    tracker = Tracker(config)
    _log_fingerprint_migration(tracker.migrate_fingerprints())

    # Register signal handlers so both Ctrl+C and Kubernetes SIGTERM trigger a clean shutdown.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    bot: Optional["ExceptionBot"] = None
    if discord_token:
        from bot import ExceptionBot  # pylint: disable=import-outside-toplevel
        bot = ExceptionBot(tracker, channel_id, refresh_period, slash_command_prefix, config)
    listeners = [
        ('api', create_api_app(tracker, bot), port),
        ('ingest', create_ingest_app(tracker, ingest_token, bot, verbose=config.verbose),
         internal_port),
    ]

    try:
        await _run_until_stopped(listeners, bot, discord_token, stop)
    finally:
        tracker.close()
        logger.info('Shutdown complete.')


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())

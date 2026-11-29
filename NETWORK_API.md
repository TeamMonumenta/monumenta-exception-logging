# Network API

`server/server.py` exposes a set of `/api/*` HTTP routes on its public port (`PORT`,
behind the ingress at `exceptions-<env>-api.playmonumenta.com`), for querying and mutating exception groups without
going through Discord. A zero-dependency Python CLI, `server/cli/exctl.py` (see
[server/cli/README.md](server/cli/README.md) for usage), wraps this API.

```bash
curl http://localhost:8080/api/health
curl 'http://localhost:8080/api/groups?status=active&sort=recent&limit=5' \
  -H 'Authorization: Bearer <token from /api-token create>'
curl -X POST http://localhost:8080/api/groups/95daa028/mute \
  -H 'Authorization: Bearer <token from /api-token create>'
```

## Trust model

Every endpoint but `/api/health` requires a user's bearer token (see "Attribution"
below). A read-only token can make every `GET` request; any other method with one gets
`403 {"error": "this token is read-only"}`. `/ingest` is not on this port at all. See
[README.md](README.md#security) for how the two ports and their tokens fit together.

**There is no `/api/purge`.** Purge stays Discord-only, via `/purge`.

## Attribution

Every endpoint but `/api/health` requires an `Authorization: Bearer <token>` header.
Missing or malformed gets `401 {"error": "missing Authorization: Bearer token"}`;
unknown, expired, or revoked gets `401 {"error": "invalid or expired token"}`. Both
carry a `WWW-Authenticate: Bearer` header. The token's bound `discord_id` is resolved
to a display name for attribution: the guild member's display name (including
nickname), falling back to the account's global display name, and to the raw ID string
if Discord cannot resolve the user or is disabled.

The token is minted in Discord, not over the API:

| Command | Description |
|---|---|
| `/api-token create [lifetime_hours] [read_only]` | Mints a token bound to your Discord ID, read-only if `read_only` is true (default false). Replies ephemerally with the raw token (shown once - it is never recoverable again, only re-mintable) and its expiry. `lifetime_hours` defaults to `API_TOKEN_DEFAULT_TTL_HOURS` and is clamped to `[1, API_TOKEN_MAX_TTL_HOURS]` rather than rejected out of range. Capped at 20 tokens per user; past that, minting fails until you revoke some. |
| `/api-token revoke` | Deletes every token you have minted. Use it if a token leaks. |

Only the token's SHA-256 hash is ever persisted (the `api_tokens` table). Expired
tokens are swept during the hourly expiry pass, and count against the per-user cap
until they are.

## JSON conventions

- `<id>` in a path accepts either the 8-character short ID or the full 64-character
  fingerprint, in either case.
- All response timestamps are **epoch seconds as JSON integers**, never ISO-8601
  strings, matching how the database stores them.
- Every response body is a JSON **object**. List endpoints wrap their array in a named
  key (`{groups: [...]}`, not a bare array).
- Optional fields are always present, `null` when unset - never omitted.
- Errors are `{"error": "..."}` with a non-2xx status, including for an unknown
  `/api/*` path (`404`), a wrong method (`405`), and an unhandled server-side error
  (`500`). Only `/api/*` responds this way; `/ingest` keeps Quart's default pages.
- The token is checked before anything else: `401` for a missing or bad one, then `403`
  for a read-only one on anything but `GET`, `HEAD` or `OPTIONS`, and only then `404` for
  an unknown group.

## Endpoints

| Method | Path | Body / Query | Notes |
|---|---|---|---|
| `GET` | `/api/health` | - | `{"ok": true}` |
| `GET` | `/api/groups` | `status, server, search, new_within_hours, window_hours=24, sort, limit=50 (<=500), offset=0` | `{groups: [...], total: N}`, where `total` counts every group matching the filters, before `limit`/`offset`. |
| `GET` | `/api/groups/<id>` | - | Full group details; `404` if unknown. See "Group details" below. |
| `GET` | `/api/groups/<id>/occurrences` | `limit=20` (<=500, or <=20 with `raw=1`), `offset=0`, `raw` | `{occurrences: [...]}`, newest first. Each is `{id, timestamp, server, message, log_message}`, both messages raw and un-normalized. `log_message` is often where per-event context lives (Paper's scheduler puts the task id there). With `raw=1`, each also has `raw_event`: the original ingest payload ([PROTOCOL.md](PROTOCOL.md)) where it was stored, else null (see SCHEMA.md, `raw_event`). Occurrences that arrive while you page shift later pages, so drop ids you have already seen. |
| `GET` | `/api/servers` | - | `{"servers": [...]}` - every server that has ever contributed a retained occurrence, sorted. |
| `POST` | `/api/groups/<id>/mute` | optional `{"note": "..."}` | Updated group details JSON. A note is added before the change; an unusable one, or a body that isn't JSON, is `400` and changes nothing. |
| `POST` | `/api/groups/<id>/unmute` | optional `{"note": "..."}` | Also un-resolves, matching `/unmute`'s behavior, and clears both attributions. |
| `POST` | `/api/groups/<id>/resolve` | optional `{"note": "..."}` | Updated group details JSON. |
| `POST` | `/api/groups/<id>/notes` | `{"note": "..."}` | Adds a note; returns the updated group details, plus the new note as `note`. `400` for a body that isn't JSON, or a missing, empty or too long note (over 1500 characters). |
| `DELETE` | `/api/groups/<id>/notes/<note_id>` | - | Deletes one of the group's notes; returns the updated group details. `404` if the group has no such note. |

Every successful group mutation also re-edits the group's Discord channel message, if it has
one, so the two surfaces never disagree. Notes don't appear in the channel message, so
adding or deleting one doesn't edit it.

### Notes

Free text attached to a group, for whoever looks at it next: where its fix is, what was
found, why nothing needs doing. Each note is its own row, so adding one never rewrites
another, and notes go when their group expires. They can't be edited; delete one and add
it again. The author is the token's Discord user, resolved as for mutations. Notes show in
`GET /api/groups/<id>`, Discord's `/details` and the `:question:` DM.

### `GET /api/groups` query parameters

| Parameter | Accepted values | Behavior |
|---|---|---|
| `status` | `active`, `muted`, `resolved`, `all` | Anything else is `400`. Omitted or `all` means no status filter. |
| `sort` | `last_seen`, `first_seen`, `total_count`, `recent` | Always descending; anything else is `400`. `recent` orders by the count within `window_hours`, reproducing `/top`. Ties break by insertion order so paging with `offset` is stable. |
| `server` | any server name | Matches if that server has ever contributed a retained occurrence to the group, regardless of `window_hours`. |
| `search` | any text | Case-insensitive substring over exception class, normalized exception message, normalized log message (`log_message_template`), the full stack trace, and the cause chain (class, message and frames of every stored cause). The trace and cause chain are those of the newest occurrence, and cause messages are stored raw rather than normalized. Both are matched as stored JSON, so a frame as displayed (`Foo.bar(Foo.java:12)`) won't match as a whole, and words like `message` or `frames` match every group with a cause. `%` and `_` act as SQL `LIKE` wildcards. Same fields as Discord's `/search`. |
| `new_within_hours` | integer | Only groups first seen within the last N hours. Reproduces `/new`. |
| `window_hours` | integer, default 24 | Window for each group's `recent_count` and `server_counts`. |
| `limit` / `offset` | integers | Paging. A non-integer value for any integer parameter is `400`. Out-of-range values are clamped, not rejected: `limit` to <=500, `offset` to >=0, and `window_hours`/`new_within_hours` to >=0 and no more than the retention window. |

Each element of `groups` carries `fingerprint`, `exception_class`, `message_template`,
`status`, `first_seen`, `last_seen`, `total_count`, `recent_count` (occurrences within
`window_hours`), `server_counts` (the same window, broken down by server), `note_count`,
and:

| Field | Type | Notes |
|---|---|---|
| `owning_frame` | frame object \| null | Where the bug most likely is: the first application frame (per `APP_PACKAGES`) of the deepest stored cause that has one, else the first application frame of the outer trace, else null. Read from the most recent occurrence, like `cause_chain`, so it sees the same depth-capped chain. |
| `owning_cause_class` | string \| null | Class of the cause `owning_frame` came from. Null when it came from the outer trace (the group's own `exception_class` applies) or when `owning_frame` is null. |

`canonical_frames` is deliberately left out of the list: for a wrapped exception those
frames are scheduler or future plumbing, and `owning_frame` is the useful one.

### Group details

`GET /api/groups/<id>` and every mutating `POST` return the same object:

| Field | Type | Notes |
|---|---|---|
| `fingerprint`, `exception_class`, `message_template`, `status` | string | `message_template` is the normalized exception message. |
| `first_seen`, `last_seen` | integer | Epoch seconds. |
| `total_count` | integer | All-time, not limited to the retention window. |
| `logger`, `level`, `thread`, `log_message_template` | string | How the *most recent* occurrence was reported. `log_message_template` is the normalized accompanying log message, not the exception's own. |
| `cause_chain` | array | `{class_name, message, frames}` per link, outermost cause first, empty when the exception had none. Also describes the most recent occurrence. |
| `canonical_frames` | array | The application frames that were hashed into the fingerprint. |
| `canonical_trace` | array | Every frame of the most recent occurrence. |
| `servers_affected` | array of string | Servers with a retained occurrence of this group. |
| `server_counts_24h` | object | Per-server counts over a fixed 24-hour window. |
| `hourly_timeline` | array of `[hour_start, count]` | Fixed 7-day window, hourly buckets, ascending. |
| `latest_message`, `latest_log_message` | string \| null | Raw, un-normalized text from the newest retained occurrence; null once all occurrences have aged out. |
| `muted_by`, `muted_at`, `resolved_by`, `resolved_at` | string \| integer \| null | Attribution for the current state; all four are null once a group is unmuted. |
| `notes` | array of `{id, created_at, author, text}` | The group's notes, oldest first. |

Frame objects everywhere (`owning_frame`, `canonical_frames`, `canonical_trace`, and
each cause's `frames`) carry `class_name`, `method`, `file` and `line`. The 24-hour and
7-day windows here are fixed and ignore `window_hours`.

See also: [README.md](README.md) for the rest of the system, [server/cli/README.md](server/cli/README.md)
for the `exctl` CLI that wraps this API, [PROTOCOL.md](PROTOCOL.md) for the wire
format events arrive in, and [SCHEMA.md](SCHEMA.md) for the underlying tables.

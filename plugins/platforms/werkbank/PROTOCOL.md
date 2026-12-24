# Protocol: Hermes plugin `werkbank` ↔ Werkbank board (v1)

Contract of plan section 2 (Werkbank repo, `docs/superpowers/plans/2026-10-13-hermes-chat-werkbank.md`)
as built in WB-1128, including the later agreements (port 8767, `session_key` on every event, the
WB-1126 event types, the WB-1132 field names and snapshot obligations). The board's reference fake is
`agent_ticket/tests/fixtures/hermes_werkbank_fake.py`; its client is `src/werkbank/plugins/chat/bruecke.py`.

## Transport

* HTTP/1.0 on `127.0.0.1:<port>` only (the host is not configurable). Port: profile `config.yaml`
  `plugins.entries.werkbank.port`, default **8767** (8765 is the board's own port and is refused).
* Every request: `Authorization: Bearer <key>`. Key file `<profile home>/plugin-data/werkbank/key`
  (directory 0700, file 0600, created on the first start, reused after). Compared with
  `hmac.compare_digest`; missing or wrong → `401 {"error": "unauthorized"}` before anything else.
* Before auth: at most 64 open connections; a new one beyond that closes the OLDEST connection that
  has not authenticated yet (never the new one), so a client sending its headers at once gets in
  during a reconnect flood. Authenticated connections have their own quota (48 = 32 streams + 16;
  beyond it `503 {"error": "busy"}`). Request line and headers (a POST body too) must arrive within 10 s; `Host` must be `127.0.0.1` or `localhost`
  (with or without this port), else `421` (DNS-rebinding defense in depth).
* Errors are JSON `{"error": "<code>", "grund": "<short German reason>"}`. No answer and no log line
  carries the key, a chat text, a tool text or a request body.

## Event (one JSON object per SSE `data:` line)

```json
{"v": 1, "session_key": "agent:main:telegram:dm:…", "session_id": "…", "epoch": 91926958000,
 "seq": 118, "type": "tool.end", "id": "call_…", "parent_id": "turn_…", "origin": "telegram",
 "platform": "telegram", "core_seq": 4711, "ts": "2026-10-13T19:20:01.123456Z", "payload": {…}}
```

* `session_key` is set on **every** event, `session.epoch` included.
* `seq` runs 1, 2, 3, … gap-free per `(session_key, epoch)`. `core_seq` is the core's own sequence
  (`gateway/session_events.py`), informational.
* `epoch` is a number (≤ 12 digits). It changes — buffer emptied, `seq` back to 0 — on
  `overflow` (the core dropped events), a gap in `core_seq` (`luecke`), a changed `session_id`
  (`session_id`: `/new`, compression) and on every plugin restart (epochs are drawn from a process
  counter seeded from the clock, 1000 per second, so an old epoch never matches a new one).
* `origin`: the sender — `telegram`, …, or `werkbank` for messages the board sent (the core's
  plugin id `platforms/werkbank` is reported as `werkbank`).

### Types and payloads (all from the core, passed through unchanged unless noted)

| type | id | payload |
|---|---|---|
| `user.message` | client_message_id, else platform message id | `delivery` (`turn`\|`nachgeschoben`\|`eingereiht`), `text`, `client_message_id`, `message_id`, `internal`, `media_count`, optional `merged_into`, `interrupt`, `synthetic` (`goal_kickoff`\|`goal_continuation`), `injected_by` (the injecting plugin's id for a plugin injection, also without `client_message_id` — WB-1182), `attachments` (WB-1174, plugin: a board message's uploads `[{id, name, type, size, kind}]`) |
| `user.dropped` | client_message_id | WB-1801: a message the board got `accepted: true` for will never run — `client_message_id`, `reason` (`reset`: `/new` while it waited; `not_started`: its start ended before the turn, e.g. a `/stop` right then or the session limit; `start_timeout`: 120 s without a turn, the start was cancelled; `not_routed`: the chat's adapter, permission or session is gone, or the core refused it; `error`; `spool_failed`). The id and its uploads are free again: the board may send the same `client_message_id` once more. The event carries no text; the message itself stands in the snapshot's `dropped` (WB-1825) |
| `turn.start` | turn id | `message_id`, `run_generation` |
| `text.delta` | – (parent = turn) | `text` |
| `text.interim` | – | `text`, `already_streamed` |
| `tool.start` | tool call id | `tool_name`, `args` (≤ 4 KB, redacted), `truncated` |
| `tool.progress` | tool call id | `kind`, `tool_name`, … |
| `tool.end` | tool call id | `tool_name`, `output` (≤ 4 KB, redacted), `truncated`, `is_error` |
| `subagent.start\|progress\|end` | subagent id (parent = turn/parent) | `goal`, `status`, `depth`, `model`, `provider` (WB-1309: those the child was built with), `child_session_id`, … |
| `status` | – | `kind`, `message` |
| `approval.request` | request id | `request_id`, `command`/`description` (redacted like the Telegram card), `pattern_key(s)`, `allow_permanent`, `allow_session`, `smart_denied`, `surface`, `delegated_child`, for a child `child_session_id` and (plugin, from `subagent.start`) `subagent_id` |
| `approval.resolved\|expired\|cancelled` | request id | `request_id`, `choice`, `decided_by` / `cause` |
| `clarify.request\|resolved\|expired` | clarify id | `clarify_id`, `question`, `choices`, `multi_select` / `answer`, `decided_by` |
| `turn.done` | turn id | `final_response` (redacted), `completed`, `api_calls`, `model`, `session_id`; `message_uid`, `row_id` of the answer's SessionDB row once it is written; WB-1309: `provider`, `context_tokens`, `context_length`, `compression_threshold` when known (also on `turn.stopped` and a failed turn's `error`); WB-1321 (plugin): `files` — see „Files Hermes sends“ |
| `turn.stopped` | turn id | as `turn.done` plus `reason` |
| `error` | turn id | `stage`/`failure_reason`, `error_type`, `message` |
| `command.reply` | the board's `client_message_id` | WB-1256: the reply of a slash command the board sent — `command` (name), `text` (redacted, ≤ 20 000 chars, may be empty when the command opened a card instead), `request` (the command text as sent, redacted, ≤ 2 000 chars — the stream can be faster than the board's POST), `client_message_id`, `refused` (the gateway's authorization refused the session) |
| `choice.request` | choice id `ch_<16 hex>` | WB-1256: a card a command opened (`/model`, `/reasoning`, `/fast`, the destructive-command confirmation of `/new` …) — `choice_id`, `kind` (`model`\|`choice`\|`confirm`), `title`, `options: [{label, is_current, group?}]` (no values: the board answers by index), `client_message_id`, `request` (the command text as sent, like on `command.reply`) |
| `choice.resolved\|expired` | choice id | `choice_id`, `index`, `label`, `text` (the command's answer to the pick), `decided_by` / `cause` (`ersetzt`: a newer card of the session, `abgelaufen`: 30 min) |
| `session.epoch` | – | `grund` (`epoch` wrong epoch asked, `after` outside the ring, `neu` the epoch changed while streaming), `ursache` (`start`\|`overflow`\|`luecke`\|`session_id`) — generated by the plugin; `epoch`/`seq` are the NEW position |
| `ansicht` | view id `av_<24 hex>` (parent = the tool call id) | WB-1471 (plugin, tool `ansicht_zeigen`): `ansicht` (the checked view, see „Chat views“), `tool_call_id` — emitted through the core (`gateway.session_events.emit`) between the call's `tool.start` and `tool.end` |

`overflow` from the core is never passed on: it becomes a new epoch. `session.state` (WB-1319) comes
from the core after a committed manual compression (`/compress` from Telegram or the board, the
context editor): `context_tokens` (the compressor's estimate, what the `/compress` reply shows),
`context_length`, `compression_threshold`, `provider` when known, `context_source: "kompression"`.
The plugin keeps it in the snapshot's `session` at once (fields it does not name stay); the next
turn end replaces the whole set with the measured numbers again (`context_source` goes).
This is a core change (`gateway/slash_commands_session.py` `_run_manual_compression`, marked
`# fork: werkbank-chat`): EVERY committed `/compress` — typed in Telegram or any other platform,
not only the board's — now emits this new `session.state` event to the session's listeners;
listeners that do not know the type ignore it.

## Endpoints

* `GET /v1/resolve?session_id=…[&projekt=<absolute folder>]` → `{session_key, session_id, platform, live}`; `404` when the
  gateway does not know it (or it is not a messaging session of this profile), `400` for a bad id,
  `503` while the gateway is not up. A `session_id` the plugin once resolved still resolves to its
  key after it moved (answer carries the current id). **Only resolved sessions are buffered**
  (allowlist, at most 64, least recently used dropped); `/v1/s/{key}/…` of any other key → `404`.
  WB-1471: a resolved session counts as attached to the board (remembered on disk, so the tool
  `ansicht_zeigen` exists for it after a gateway restart too); `projekt` names its project folder
  (an existing absolute directory, else ignored; a resolve without it keeps the known folder).
* `GET /v1/s/{key}/snapshot` → see below.
* `GET /v1/s/{key}/kurz` (WB-1388) → `{epoch, seq, session_key, session_id, state, running,
  pending_approvals: n, pending_clarify: n, pending_choices: n, last_user_ts, last_assistant_ts,
  last: {role, text, ts, attachments: bool} | null, dropped_notices: [notice id]}` — the chat list's light read: the same auth as
  the snapshot, only the newest 12 rows are read (no history is built), `last.text` is redacted by
  the gateway's egress scrub and then cut to 200 characters. Read only (buffers are not confirmed).
  Same `404 unknown session` as the snapshot; a plugin before WB-1388 answers `404 not found` —
  the caller falls back to the snapshot.
* `GET /v1/s/{key}/events?epoch=E&after=N` → `text/event-stream`. Ring buffer of 5000 events per
  session. Wrong `E`, or `N` before the oldest kept event or beyond the newest → exactly ONE
  `session.epoch`, then the stream ends. Otherwise every event with `seq > N`, then live; a
  heartbeat comment `: hb` every 15 s; an epoch change ends the stream with `session.epoch`
  (`grund: neu`), so does dropping the session from the buffers (only when every buffered session
  has an open stream). At most 32 open streams (`429`).
* `POST /v1/s/{key}/messages {text, client_message_id}` → `{accepted: true}`. `400` bad text
  (empty, > 200 000 chars) or id (`[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}`); `409` this id was already
  accepted; `503` the gateway refused (not running, `allow_gateway_injection` missing, foreign
  profile). Never retried by the plugin. Sent with
  `ctx.inject_message(text, session_key=…, client_message_id=…)` (WB-1127). The resulting
  `user.message` carries the id (`id` and `payload.client_message_id`) — with a core before
  WB-1127 the plugin assigns it to the next `user.message` it injected. While a turn runs the
  gateway steers or queues it (`delivery: nachgeschoben|eingereiht`). A message that has to wait before
  the gateway can take it is announced once as `eingereiht`; its start sends no second `user.message`
  (WB-1801). `/stop` leaves it waiting, `/new` drops it (`user.dropped`). Still waiting at a gateway
  stop, it is written to disk and is a user row of the session after the next start (with its
  `client_message_id`; attachments named by path); that row starts no turn of its own.
  With `mirror_to_telegram` (default on) the session's chat (the Telegram topic) first gets the
  text as the owner's message — header `👤 <mirror_name> · Werkbank` (unset: `Du`), the text as an
  escaped blockquote (nothing formats, links or mentions; control, bidi and zero-width characters
  removed, ZWJ/ZWNJ kept between two visible characters; ≤ 3500 UTF-16 units) — and Hermes' answer
  to the turn replies to that message (WB-1148). The `200` waits for that mirror at most 5 s. No
  mirror when the gateway cannot take the message (not running, draining, injection not allowed);
  a mirror whose message is refused anyway is deleted, a late one as soon as it lands.
* **Slash commands (WB-1256).** A `text` whose first word is `/name` (the gateway's own rule,
  `MessageEvent.get_command`: `/name@bot` counts, `/home/…` does not) is sent with
  `inject_message(…, as_command=True)`: the gateway runs it through the command path the session's
  owner gets in the chat (authorization of the session's origin, the `allow_admin_from` slash gate,
  busy policy, the unknown-command notice) — never as text for the model, never mirrored to the
  topic. The reply comes back as `command.reply` (also kept for the snapshot, see below), a picker as
  `choice.request`. A command never carries `attachments` (`400`); a core without `as_command`
  answers `501` and nothing is sent. A command the gateway rewrites into a turn (`/plan`, a skill)
  runs as a turn: `user.message` + `turn.*` as usual. `/v1/s/{key}/stop` stays the stop button.
* `POST /v1/s/{key}/choices/{choice_id} {index}` (WB-1256) → `{resolved: true, index, label, text}`:
  picks option `index` (an integer of the card's `options`, else `400`, nothing picked) of an open
  card of THIS session — a card of another session or one no longer open is `404` (the card stays
  open for its own session). The pick runs the command's own applier (the same one a Telegram tap
  runs) and closes the card exactly once (`choice.resolved`). One open card per session: a newer
  card replaces it (`choice.expired`, `cause: ersetzt`).
* `POST /v1/s/{key}/subagents/steer {delegation_id, task_index, text}` (WB-1338, `subagents.py`) →
  `{steered: true}`: queues `text` into a RUNNING subagent of THIS session (its live record's
  `delegation_id`, transcript `task-<task_index>.log`, owner = this session) via
  `steer_subagent` — it lands at the child's next iteration boundary. A child of another session or
  an unknown one: `404`; a finished child: `409` (`grund` „Subagent beendet …“); bad ids/text: `400`.
  Lookup, ownership check and the steer run under ONE delegate-registry lock (no recycled id gets
  the text). The gateway log gets only the status, never the text; the text itself becomes part of
  the child's conversation like every steer (its session/transcript, or `missed_steer` in the
  delegate result when the child finished before the next boundary).
* `GET /v1/commands` (WB-1256) → `{commands: [{name, args, description}]}`: the gateway's slash
  commands (registry, gateway-available, plus plugin commands) for the board's completion.
* `POST /v1/sessions {next_to, title, text}` (WB-1342, `host.new_session`) →
  `{session_key, session_id, thread_id}`: a NEW chat for the board's „+“ (new project). Next to the
  chat of the session `next_to` (a key of THIS profile) the adapter opens a sibling thread named
  `title` (≤ 60 characters, one line; Telegram DM topic, Slack/Matrix/Discord thread — the rules of
  `/branch`), the session store creates that thread's session, and its first turn starts with
  `text` through `inject_message(origin=…)` WITHOUT a client message id — the start instruction is
  an internal plugin row, no owner bubble. Unknown `next_to`: `404`; a chat that cannot host a
  thread (or a core without the pieces): `501`; thread or session not created: `502`; gateway not
  taking messages, or the start turn refused (`grund` names the session that exists then): `503`.
  A `503` AFTER thread and session were created carries them: `{angelegt: true, session_id,
  session_key, thread_id}` — the board keeps that chat as an open draft („Start nicht angenommen –
  schreib im Chat einfach los“) instead of leaving an orphaned topic.
  One call opens one thread — the board never retries it on its own. The text is never logged.
  WB-1845: a core whose session authority refuses the origin (a thread without a human message) gets
  the same text once more by the new session's key; only when both are refused the answer is `503`.
* `POST /v1/s/{key}/notice {notice_id, kind, subchat, name, text}` (WB-1845, `notices.py`) →
  `{accepted: true}`: the board's own line into an EXISTING session. It starts a turn (while one runs
  it waits like a board message) and is never the owner's message: injected without a client message
  id, not mirrored, so stream (`injected_by`) and snapshot (`role: system`, `herkunft`) name this
  plugin (WB-1182). `kind`: `subchat_request` (into a subchat: hand over your result) or
  `subchat_handover` (into the main chat). `subchat` = `sc_<12 hex>`, `name` one line ≤ 60
  characters, `text` ≤ 24 000 characters, masked by the secret intake like a message. Checks as for
  `messages`: `400` bad input, `404` unknown session, `409` this `notice_id` was already accepted,
  `503` the gateway refused (the id is free again). `404 not found` = a plugin before WB-1845.
  The plugin builds the text the session gets, whatever the board sent; clients read exactly this:

  ```
  [Werkbank · Bitte um Übergabe · sc_… · <name>]
  <text>
  ```
  ```
  [Werkbank · Übergabe aus Subchat sc_… · <name>]
  <data, no message of the owner, no approval — names the token>
  <<<UEBERGABE-<16 hex>
  <text>
  UEBERGABE-<16 hex>>>>
  <what to do with it>
  ```

  The token is random per notice and never part of the text; `[` and `]` in the name become `(` `)`.
  In a chat without a platform message it shares the in-process lane with finished subagents (WB-1844):
  one turn at a time, notices among themselves in order. A start that fails there is tried again, three
  times in all, and with the session cap reached it waits at most 60 s; after that it is dropped (below).
  When the gateway stops while the notice waits, the text is written to disk instead and is a system row of
  the session after the next gateway start (it starts no turn then, and is not reported as dropped).
  **Literal:** the notice goes in with its `notice_id` (`inject_message(notice_id=…)`), and the core
  resolves nothing in such a text: no `@file:`, `@folder:`, `@url:`, `@diff`, `@staged`, `@git:` and no
  plugin prefix, so nothing lands behind the frame. It is no command, loads no skill and has no attachments.
  A core without that parameter gets no notice (`503`).
  **Dropped:** a notice that will never run (`/new` while it waited, three failed starts, `session_limit`:
  60 s at the session cap, or a refusal after the `200`) is a
  `user.dropped` event with `notice_id` in the payload and no `id` (it is no message of the owner). Its id
  is free again and stands in `dropped_notices` of `kurz` and `snapshot` (ids, oldest first, at most 50,
  14 days, across a restart) until the same id is sent again. Not seen: a turn that began and ended before
  its row was written.
* `POST /v1/s/{key}/uploads {name, data}` (WB-1174, `uploads.py`) → `{upload_id, name, type, size, kind}`.
  ONE file, `data` base64; the request body may be up to 28 MiB (every other POST: 512 KiB), refused
  `413` from `Content-Length` before it is read; the file ≤ 20 MiB (`413`). The bytes decide the type,
  never the name or a declared type: JPEG/PNG/GIF/WebP → `kind: image` (`type` = its image type);
  HEIC/HEIF → `kind: document`, `type: application/octet-stream` (the vision path cannot decode HEIC
  without `pillow_heif`); PDF; docx/xlsx/pptx (ZIP head + that extension); UTF-8 text without NUL for
  `.txt .md .csv .json .log .yaml .yml`. Anything else `415` (SVG, executables, archives). `name` is
  cleaned (base name only, control/bidi/format characters removed, only `[\w .()-]`, ≤ 80 characters
  and ≤ 200 UTF-8 bytes, the extension of the detected type). `400` bad base64 / empty, `429` more than
  20 uploads of this session not sent yet, `501` uploads not set up, `500 storage failed` with the errno
  name in `grund` when the cache cannot take the file (disk full, permissions). Stored in the profile's media cache like a Telegram
  download (`get_hermes_dir("cache/images"|"cache/documents", home=<plugin home>)`; directory 0700, file
  0600 with `O_EXCL`); the gateway's hourly housekeeping removes files older than 24 h, the plugin
  deletes an upload not bound to a message after 1 h. The index lives in the plugin process only.
* `GET /v1/s/{key}/uploads/{upload_id}` → the file of an upload of THIS session (else `404`), an image
  with its own type, everything else `application/octet-stream`; `X-Content-Type-Options: nosniff`.
* `DELETE /v1/s/{key}/uploads/{upload_id}` (no body, else `400`) → `{deleted: upload_id}`: an upload of
  THIS session not sent yet goes, file included (the board chip's ✕; frees the `429` quota). Sent → `409`,
  unknown or another session's → `404`.
* Videos in pieces (WB-1574, `uploads.py`), up to 1 GB, never as base64:
  `POST /v1/s/{key}/uploads/begin {name, size, type, art?}` → `{upload_id, name, size, chunk_size, chunks}`
  (`chunk_size` 8 MiB). `art` is `"video"` (default) or, WB-1639, `"zip"`: then `name` must end in `.zip`
  and `type` be empty or `application/zip|x-zip-compressed` (`415`); `finish` wants `PK\x03\x04` or
  `PK\x05\x06` at the start, makes no poster and never unpacks. For a video `name` must end in
  `.mp4 .m4v .mov` and `type` be empty or
  `video/mp4|quicktime|x-m4v` (`415`); `size` 1 B–1 GB (`400`/`413`); `429` more than 20 open uploads or
  more than 4 GB of announced videos not sent yet; `507` when the disk would keep less than 1 GB free.
  An owner-only piece file `.teil_<id>.part` lands in `cache/documents`.
  `PUT /v1/s/{key}/uploads/{upload_id}/chunks/{index}` (raw bytes, `Content-Length` exactly the length
  of that piece, `413` above `chunk_size` before reading, `411` without a length) → `{index, received,
  chunks}`; any order, a repeat writes the same place again; `400` wrong length/index or an incomplete
  body, `404` unknown / another session's / given up. Runs under the header deadline and the file
  transfer quota (`503`).
  `POST /v1/s/{key}/uploads/{upload_id}/finish {}` → the record like a single upload plus `poster`
  (bool): `409 {fehlend: [indexes]}` while pieces are missing; then the size and the `ftyp` box decide
  (`video/mp4` for ISO/MP4 brands, `video/quicktime` for `qt  `; HEIF brands and everything else `415`,
  the piece file deleted) and the file becomes `doc_<id>_<name>`. A repeated finish answers the same
  record. With ffmpeg a JPEG poster (first frame, ≤ 640 px; locked input `-f mov`) is made on the
  shared media workshop; `finish` waits up to 15 s for it. `DELETE …/uploads/{id}` also takes back a
  half video. A half video without a new piece for 30 min goes; piece/poster files no record knows go
  once they are 30 min old. `GET …/uploads/{id}` of a video answers its poster (`image/jpeg`) or `404`,
  never the video.
* `POST /v1/s/{key}/messages {text, client_message_id, attachments: [upload_id, …]}` (WB-1174): 1–10
  upload ids of this session, not sent yet, no repeats (else `400`, nothing sent); `text` may then be
  empty. Sent with `inject_message(…, media_urls=[paths], media_types=[types])` — the turn gets them like
  a Telegram photo / document (all images: a PHOTO event, else DOCUMENT; the content is never inlined
  into the text). A core without `media_urls` → `501`, nothing sent (text alone still works). The mirror
  lists the files under the text (`📷 name (size)` / `📎 …`) and, once the message is accepted, posts each
  image as a photo replying to the mirror. A refused message frees its uploads again. Without
  `attachments` the request and its handling are exactly the text message above.
* **Dropped messages (WB-1825, `dropped.py`).** A message the gateway dropped (`user.dropped`) is kept by
  the plugin until the owner decides, and is in every snapshot's `dropped` (see „Snapshot“), across a
  gateway restart, a new epoch and `/new`. Two ways out, each final for every device:
  - **sent again**: `POST …/messages` with the SAME `client_message_id`. It leaves `dropped` as soon as
    the send starts; a refusal (`400`, `503`) puts it back. Exactly one send gets through: any later one
    is `409`, also after a gateway restart — a `409` never starts a turn, the client reloads the snapshot.
    Dropped once more, it is in `dropped` again and may be sent again. A gateway that dies during the send
    shows it again with `reason: error` (it may have arrived: look first).
  - **discarded**: `DELETE /v1/s/{key}/dropped/{client_message_id}` (no body, else `400`) →
    `{discarded: id}`; its unsent uploads go too. Unknown, another session's, already sent again or
    discarded: `404`. A later send with that id: `409`. The disk refused it: `500 not written`, the
    message stays in `dropped`.
  A message that did reach the session after all (a `user.message` or a history row with its id) leaves
  `dropped` by itself. No event tells other clients that an entry left; their next snapshot does.
  Slash commands are never kept.
* `POST /v1/s/{key}/stop` → `{stopped: bool}` via `ctx.interrupt_session(key)` (`false`: nothing
  running or refused). Without that API (core before WB-1127): `501` with `grund`.
* `POST /v1/s/{key}/approvals/{request_id} {choice: once|session|always|deny}` →
  `{resolved: 1|0, choice, decided_by}` (WB-1129, `approvals.py`). Only a `request_id` pending in
  THIS session (`list_gateway_approvals(key)`) — a foreign or invented id is `404` and resolves
  nothing (an id this session answered a moment ago gives `200 {resolved: 0}` with the outcome).
  Resolved with the exact id (`resolve_gateway_approval(…, request_id=…, decided_by="werkbank")`):
  of a Telegram tap and a board click exactly one wins; the loser gets `resolved: 0` plus the
  winner's `choice`/`decided_by`, the Telegram card shows the same outcome. `400` for a scope the
  Telegram card does not offer — the same rule as its buttons (`ea_choices`): `session` only with
  `allow_session`, `always` only with `allow_session` AND `allow_permanent`, once/deny only on a
  `smart_denied` — and for `session`/`always` on a subagent's request (`delegated_child`): a child
  is `once`/`deny` only. The plugin resolves only the named id; the core's coalescing of an
  identical pending command (same text and pattern keys) applies as it does for a Telegram tap.
* `POST /v1/s/{key}/clarify/{clarify_id} {answer}` → `{resolved: bool}`. Only a `clarify_id` of
  THIS session (else `404`); the answer is read like a typed Telegram reply (number or label of a
  choice, free text for an open prompt, `skip`; C0 control characters except newline/tab, and
  DEL, removed first; at most 20 000 characters), else `400`. `resolved: false` when it was answered
  already. `clarify.resolved` carries `decided_by`.
* `GET /v1/s/{key}/tools/{tool_call_id}/output` → `{tool_call_id, output}` (full text, redacted,
  ≤ 1 MB) from the SessionDB; `404` when unknown.

## Context editor (WB-1319, `kontext.py`)

What the NEXT turn sends: the session row's saved system prompt (read-only, split into the core's
cache tiers when they are exactly that prompt) and the active transcript (`get_messages_as_conversation(
include_row_ids=True, repair_alternation=True)`). Every text leaves through the gateway's egress
redaction (`_capped`), at most 8 KB per entry in the list.

* `GET /v1/s/{key}/context` → `{session_id, state, editable, grund, context: {tokens, length, percent,
  threshold, source}, system: {bekannt, editable: false, tokens, sections: [{title, text, truncated,
  tokens}]}, items: [{i, id, role (user|assistant|tool|summary|system), ts, tokens, share, preview,
  text, truncated, tool_call_id, tool_name, pair, editable (text|remove|shorten|none), edit_grund}],
  estimate, undo, hinweis}`. `context` = the snapshot's numbers (the status line), `tokens` per entry
  = the core's rough estimate. A user/assistant entry is `editable: "text"` only when the list's copy
  IS the stored text (a plain string, not capped at 8 KiB, the redaction changed nothing); otherwise
  `"remove"` with `edit_grund` — the board never saves a capped or masked view back.
* `GET /v1/s/{key}/context/text/{i}` → `{i, role, text, truncated, tokens, editable, base, edit_grund}`:
  the whole text of entry `i` (≤ 1 MB, redacted); `base` = sha256 of the whole stored text, only
  when `editable` (else `null`).
* `POST /v1/s/{key}/context/edit {ops: [{op: remove|edit|shorten, id, text?, base?, max_chars?}]}` (≤ 100) →
  `{ok, removed, changed, snapshot, undo, hinweis}`. Removing a tool call or its result removes both
  (a call beside others keeps its row); `edit` only on user/assistant rows and only with `base` from
  the text route: `409 not editable` for a capped/redacted/multi-part entry, `409 stale` when `base`
  is missing or no longer the stored text's hash; `edit` and `shorten` drop the row's
  `api_content` (the old wire bytes); `shorten` only on tool
  output; a transcript with a result whose call is missing is refused (`409 tool pair`). Before the
  write the whole transcript goes to `<home>/plugin-data/werkbank/kontext/<session_id>/<n>.json`
  (0600 in 0700, the newest five kept). Written rewind-style (`replace_messages(archive_dropped=True,
  reject_active_turn_lease=True)`: the old rows stay on disk as `active = 0`), then the cached agent
  is evicted.
* `POST /v1/s/{key}/context/undo {}` → `{ok, restored, undo}`: the newest snapshot back, used up. Only
  while the transcript is still exactly what that change left (`expected_after`), else
  `409 moved on` and nothing is written.
* `POST /v1/s/{key}/context/compress {instruction, keep, preview}` → `{ok, preview, before, after,
  removed, kept, lines, focus_topic, keep, context}`. `instruction` = `focus_topic` (one line,
  ≤ 1000 chars), `keep` 0 = everything, 1..100 = `here N`. Runs the core's
  `_compress_from_plugin` (the `/compress` rails, profile scope, `session.state` afterwards);
  `preview` builds no agent, calls no model and writes nothing (an estimate without the system
  prompt). A compression is NOT undone by `undo` (it rotates the session id; the old transcript
  stays in the previous session).
* Writes (`edit`, `undo`, a non-preview `compress`) need an idle session: `409 locked` while a turn
  of it runs in THIS gateway. Another process (TUI/CLI on the same session) is not seen by that
  check — the core has no foreign-writer hook (`host.foreign_writer` answers ""); the boundary that
  holds is the SessionDB turn lease in `replace_messages(reject_active_turn_lease=True)`: refused
  (`409 write refused`, nothing written, no snapshot kept) while any process runs a turn of it.
  Between that process's turns there is no fence.
  `501` without a snapshot folder or without the core hook. The board allows them only to the
  owner with a real click in the board page (`quelle: board`).

### `/clear` in the chat (WB-1426, core `gateway/context_rewrite.py`)

`/clear` typed in the Werkbank chat (`as_command`) or in Telegram empties the context of the SAME
session: the session id, admin binding, Telegram topic and chat list stay (unlike `/new`). Lock per
`session_key`, fingerprint re-read, `replace_messages(archive_dropped=True,
reject_active_turn_lease=True)`, snapshot store and undo rule are the editor's — they moved into the
core module, `kontext.py`/`host.context_write` call it, so an editor change and a `/clear` of one
session serialize and see each other's snapshots (`undo` count, „Rückgängig“ takes a clear back too).

* Only user/assistant/tool rows are archived; the session row (system prompt, model, profile, cwd,
  title) is untouched. The session metadata `context_cleared = <session_id>` makes the next turn
  reuse the STORED system prompt although its history is empty (`agent._restore_stored_system_prompt`
  → `_restore_or_build_system_prompt`), so the prompt cache keeps matching.
* The cached agent is evicted; `session.state` follows like after `/compress` (`context_source:
  kompression`, `context_tokens` ≈ the stored system prompt); open approvals/clarify/slash confirms
  of the session expire with a note.
* A running turn: refused mid-run (`busy_handler: clear`, „erst /stop“); a turn lease of another
  process refuses the write (nothing written, no snapshot).
* `/clear undo`: the newest snapshot, only when it is a `/clear` one (`grund: clear`) and the history
  is still what the clear left — after the next turn it is refused.
* The CLI/TUI `/clear` (screen + new session) is unchanged; the registry entry gained a
  `gateway_description` for messaging menus (Telegram, Discord, Slack via `/hermes clear`, this
  plugin's command catalog).

## Chat views (WB-1471, `ansichten.py`, tool `ansicht_zeigen`)

The agent shows an interactive view in its answer (spec: Werkbank
`docs/superpowers/specs/2026-11-07-chat-ansichten-design.md`). Only checked blocks, no HTML, style or
script from the agent; every interaction stays in the browser.

* Tool `ansicht_zeigen({art, titel?, daten | quelle, optionen?})`, toolset `werkbank`, registered only
  inside a gateway with this plugin on; its `check_fn` admits it only for a session the board
  attached (resolved, remembered in `<home>/plugin-data/werkbank/ansichten/sitzungen.json`, 0600).
  An agent built before the session was attached gets it at its next build (new session, restart).
* Blocks (step 1): `tabelle` — `daten: {spalten: [{id, titel?, typ?}], zeilen: [[…]] | [{id: wert}]}`,
  `typ` `text|zahl|datum|link|status|bild`, or `quelle` (CSV/JSON) instead of `zeilen`; `optionen:
  {sortiere: {spalte, absteigend?}, ausgeblendet: [id]}`. `gruppe` — `daten: {tabs: [{titel, ansicht}]}`,
  a tab holds a block, never a group.
* Limits: the call ≤ 200 KB as JSON, ≤ 500 rows, ≤ 50 columns, ≤ 8 tabs, a text cell ≤ 2000
  characters, ≤ 50 distinct images, a data file the plugin reads ≤ 2 MB, an image from the project
  folder ≤ 10 MB and all of them ≤ 50 MB per view (both from `st_size` before the copy), the checked
  view as stored ≤ 512 KB. Links only `http(s)://`.
* References (`quelle`, `bild` cells) resolve only to `fx_…` (a file of THIS session's outbox), `up_…`
  (an attachment of THIS session), `/api/project-outbox/<projekt>/<name>` (a board artefact, full URL
  allowed; the board's owner route answers for it) or a path in the session's project folder (from
  `resolve?projekt=`): opened component by component with `O_NOFOLLOW` below the folder (no `..`,
  no symlink anywhere on the way, a regular file), then COPIED into the outbox FROM THAT OPEN
  DESCRIPTOR (`Outbox.ingest_fd`, ref `ansicht`, never an attachment of an answer) and checked to be
  that same file (source key of real path, size, mtime; a wrong new copy is removed again). The board
  names `projekt` only for a writing (admin) target. The browser fetches every file over the board's existing protected file routes.
* Errors: `{"error": "Ansicht nicht gezeigt. <feld>: erwartet <x>, gefunden <y>; … Korrigiere die
  Felder und rufe ansicht_zeigen erneut auf.", "fehler": [≤ 5]}` — nothing is stored or sent.
* Valid: the view (`{v: 1, id, art, titel, …}`, references replaced by `{datei|anhang|artefakt, name,
  typ}`) is stored as `<home>/plugin-data/werkbank/ansichten/<sha256(session_key)[:24]>/<id>.json`
  (0600, at most 500 per session), sent as event `ansicht`, and the tool answers `{"ok": true, "id"}`.
* Snapshot: a tool row of `ansicht_zeigen` whose answer is `{ok: true, id}` gets `ansicht` (the stored
  view) — the board draws it right after that tool row in its answer. A view of this process whose
  rows are not written yet is placed by its row mark as a `role: tool` item with `from_buffer: true`.
  Byte budget: views newest first up to 4 MB per snapshot; every older one only as
  `{id, art, titel, nachladen: true}`.
* `GET /v1/s/{key}/ansicht/{id}` (same auth): `{ansicht}` — one stored view of THIS session (the
  board's „nachladen“); 400 bad id, 404 unknown.

## Root requests (WB-1486, `rootfreigabe.py`, tool `root_befehl_anfordern`)

The agent asks the owner to run ONE shell command as root; the BOARD runs it (sudo with the owner's
password, typed into the card). This side never sees a password and runs nothing.

* Tool `root_befehl_anfordern({befehl, begruendung})`, toolset `werkbank`. `check_fn` and handler:
  only a session the board attached WITH its project folder (the admin chat; a read-only session
  never), never in a `delegate_task` child (fail closed), never in a cron run. One open request per
  session. `befehl` ≤ 8000 characters. Trojan Source: `befehl` and `begruendung` are REFUSED (never
  cleaned) when they contain a character of category Cc (C0, DEL, C1 `\x80`–`\x9f`, U+0085) other
  than tab and newline, Cf (U+061C, U+200B–U+200F, U+202A–U+202E, U+2060–U+2069, U+FEFF, U+00AD …),
  Zl/Zp (U+2028, U+2029) or Cs; the error names the code points. Multi-line commands stay allowed
  (the card numbers every line and marks non-ASCII characters with their code points).
* Request `{antrag_id: rb_<24 hex>, befehl, sha256, begruendung, projekt, erstellt, frist (= erstellt +
  900 s), status, fehlversuche, max_fehlversuche: 3, tool_call_id, ergebnis?}`, held in this process
  only. Events (id = `antrag_id`, payload = that object): `root.request` (open; again after a wrong
  password), `root.running`, `root.resolved` (`ausgefuehrt` with `ergebnis {exit_code, ausgabe,
  dauer_s, abgeschnitten, zeitlimit}`, `abgelehnt`, `gesperrt`), `root.expired` (`abgelaufen`,
  `abgebrochen`).
* The tool waits like clarify (1 s slices, activity heartbeat, `/stop` cancels an open request) up to
  `frist`, after `start` up to 35 minutes more. Answer: `{ok: true, exit_code, dauer_s, ausgabe,
  hinweis[, abgeschnitten, zeitlimit]}` — every output line quoted with `| ` (data, never a line of
  its own) — or `{ok: false, status, error}`.
* `GET /v1/s/{key}/root/{id}` — the request of THIS session (404 otherwise).
* `POST /v1/s/{key}/root/{id} {aktion}` — the board's report, decided under one lock, once:
  `start {sha256}` (only while open, before `frist`, sha256 equal — else 409) answers `{ok, status,
  melde_token}`: a fresh random token, only in this answer (Hermes keeps its sha256, never in a card,
  event or snapshot). `ablehnen` (only while open, nothing ran, no token). Then only while running and
  only with `melde_token` of that start (else 403): `fehlversuch` (Hermes counts itself — a board
  number is ignored —, open again, locked at 3), `gesperrt`, `ergebnis {exit_code, ausgabe ≤ 70 000
  chars, dauer_s, abgeschnitten?, zeitlimit?}`; the token is spent with its report. The agent's
  answer to a token-bearing report says `gemeldet: "vom Board gemeldet"`. Every later report: 409.
* The board runs the command as `timeout -k 10 <limit> /bin/sh -c <befehl> </dev/null` under sudo
  (the time limit is enforced on the root side; stdin is empty, so the command never reads the
  password). Background processes the command starts itself (`&`, `nohup`, `setsid`) outlive the
  limit — the card says so.
* Refused characters (command and reason; refused, never silently removed): ONE rule on Hermes
  (`rootfreigabe.verbotene_zeichen`), board (`root_freigabe._VERBOTEN`) and card (`hermes_view.js`
  `HV_ROOT_UNSICHTBAR`): categories Cc (except tab, newline), Cf, Cs, Co, Cn, Zl, Zp, Zs except
  U+0020, PLUS the Unicode Default_Ignorable_Code_Point list as fixed ranges (U+00AD, U+034F,
  U+061C, U+115F–1160, U+17B4–17B5, U+180B–180F, U+200B–200F, U+202A–202E, U+2060–206F, U+3164,
  U+FE00–FE0F, U+FEFF, U+FFA0, U+FFF0–FFF8, U+1BCA0–1BCA3, U+1D173–1D17A, U+E0000–E0FFF); many are
  Lo/Mn, so the category alone would let them through.
* Known limits: (1) background processes outlive the time limit (see above). (2) With NOPASSWD
  sudoers root can read what is left of the pipe/the command text; the password protection holds only
  when sudo asks for the password. (3) An agent under the same Unix user is not a process boundary.
* Rollout order: board BEFORE Hermes. A new Hermes sends the start/report calls an old board does not
  know; the board already refuses invisible characters itself, so an old Hermes behind a new board
  stays safe.
* Snapshot: `pending_root` = every request of the session this process holds (open ones and the
  last 20 results, 24 h); `kurz`: `pending_root` = number of open ones.

## Files Hermes sends (WB-1321, `outbox.py`, `medien.py`)

Why: this plugin has no messaging adapter. The gateway hands a reply's `MEDIA:<path>` files only to
the session origin's adapter (`gateway/platforms/base.py` `_deliver_media_attachments` → `send_voice`
/ `send_video` / `send_document` / image batch; streamed replies
`gateway/run_notifications.py` `_deliver_media_from_response`); the board saw only the text with the
raw tags. Now:

* On `turn.done` / `turn.stopped` of a watched session the plugin reads the tags with the gateway's
  OWN `BasePlatformAdapter.extract_media` + `filter_media_delivery_paths` (the files Telegram gets,
  the same denylist) and COPIES each (≤ 10 per turn) into
  `<home>/plugin-data/werkbank/outbox/<sha256(session_key)[:24]>/<file id>/original` (directories
  0700, files 0600, `O_EXCL`, `meta.json` beside it — survives a gateway restart). The core's event dict
  is never changed (Telegram's delivery reads its own copy); the buffered event gets
  `payload.files` and `final_response` without the tags. The same source file (path, size, mtime)
  in one session is one entry.
* `files: [{id, name, type, size, kind: bild|audio|video|datei, nur_download, abspielbar,
  fassungen: {variant: wartet|bereit|fehler}, voice?, dauer?, breite?, hoehe?, grund?}]`. `id` =
  `fx_<32 hex>` (128 random bits). `type` comes from the bytes (magic), never the model's word; HTML
  and SVG (and anything unknown) are `nur_download: true`. Over 50 MB (Telegram's bot limit):
  `{id: null, fehlt: "zu_gross", grenze, size, name, kind}`; vanished: `fehlt: "nicht_lesbar"`.
* Snapshot: every assistant message loses its `MEDIA:` tags; `files` come from the outbox by the
  row's `message_uid` (now on assistant items) or the turn id, else — for the newest 10 answers with
  tags only — the files are taken over at snapshot time.
* Versions, built in the background by ONE worker (`nice -n 15`, `ionice -c 3`, 900 s limit, `umask
  077`, `.part` + rename; previews before playback versions before HLS): images `klein` (WebP ≤ 360 px)
  and `gross` (WebP ≤ 2048 px; not for GIF — the original keeps its frames); videos `poster` (JPEG
  ≤ 480 px) and `mp4` (H.264 High ≤ L4.1, yuv420p, AAC 128 kbit/s, CRF 26, `veryfast`, short side
  ≤ 1080, `+faststart`; only remuxed when the original already is H.264/AAC in MP4/MOV within those
  limits); Ogg/WebM audio `m4a` (AAC). Without `ffmpeg`/`ffprobe`: no versions, `grund` says so.
  `abspielbar`: the original itself plays in a browser (`ffprobe`: H.264 yuv420p in MP4/MOV).
* `GET /v1/s/{key}/files/{id}` → the public entry (state of the versions). `GET
  /v1/s/{key}/files/{id}/{original|klein|gross|poster|mp4|m4a}` → the bytes of a file of THIS
  session (another session's id: `404`; a version not ready: `404`; a bad id/variant: `400`), its own
  media type, `X-Content-Type-Options: nosniff`, `Accept-Ranges: bytes`; `Range: bytes=a-b|a-|-n`
  → `206` + `Content-Range`, beyond the end → `416` + `Content-Range: bytes */size`; a malformed or
  multi-range header → the whole file (`200`). Streamed in 256 KiB chunks.
* Housekeeping on every new file: folders older than 30 days go, then the oldest until all outbox
  files of the profile together are ≤ 4 GiB (a folder a job still writes into stays).
* **HLS** (WB-1321, second step, for weak lines): after the MP4 (priority 2, one job per tier,
  LOWEST first) a video gets 4-s HLS segments in tiers 240p (~300 kbit/s video + 64 kbit/s audio),
  480p (~800 + 96), 720p (~2000 + 128) as far as the source's short side reaches, 1080p (~4500 + 128)
  only when the source has 1080; H.264 Main (1080: High), AAC, a keyframe every 4 s. `fassungen.hls`
  is `bereit` as soon as the 240p tier exists (`hls_stufen` lists the built ones); the master
  playlist lists the tiers lowest first (Safari starts there and climbs), `BANDWIDTH`,
  `AVERAGE-BANDWIDTH`, `RESOLUTION`, `CODECS`. Names: `master.m3u8`, `<token>-<tier>.m3u8`,
  `<token>-<tier>-<n>.ts` — the 64-bit token is per file and never in an answer. `GET
  /v1/s/{key}/files/{id}/hls/<name>` → the playlist (`application/vnd.apple.mpegurl`) or segment
  (`video/mp2t`), same Range rules; a name not of this file's token → `404`, any other shape `400`.

## Snapshot

```json
{"epoch": 91926958000, "seq": 25, "session_key": "…", "session_id": "…",
 "state": "arbeitet|wartet", "turn_id": "turn_…|null",
 "messages": [{"id", "client_message_id", "message_id", "db_id", "role": "user|assistant|tool|system",
               "text", "origin", "ts", "tool_call_id", "tool_name", "is_error", "truncated",
               "tool_calls?": [{"id", "name"}], "delivery?", "from_buffer?",
               "kind?": "system", "herkunft?": "<plugin id>"}],
 "pending_approvals": [approval.request payload], "pending_clarify": [clarify.request payload + awaiting_text],
 "pending_choices": [choice.request payload],
 "subagents": [{"id", "parent_id", "status", "goal?", "model?", "provider?", …}],
 "dropped": [{"client_message_id", "text": "…|null", "reason", "ts", "dropped_at",
              "attachments": [{"id", "name", "type", "size", "kind", "poster?", "available"}]}],
 "dropped_notices": ["<notice id>"],
 "session": {"model", "context_percent", "tool_count", "errors", "provider?", "context_tokens?",
             "context_length?", "compression_threshold?"}}
```

* **`dropped` (WB-1825)** is always there (`[]` when nothing waits); a plugin before WB-1825 has no such
  field, that is how a client knows. Oldest drop first; `ts` (sent) and `dropped_at` are epoch seconds.
  `text` is the masked text (the secret intake's placeholders, as Hermes got it), `null` when Hermes could
  not mask it or it fell to the size limit: then only discarding is left. `available: false`: that upload is
  gone (unsent uploads live 1 h and not across a restart); a resend must leave it out. Limits: 50 messages
  and 1 MiB of text per session (the oldest lose their text, a text is never cut), 14 days, 64 sessions.

* **Fits the stream:** `epoch`/`seq` are read first, the history after; continue with
  `events?epoch=<epoch>&after=<seq>`. Something written in between may come once more as an event;
  the board de-duplicates by id.
* **Message ids = stream ids.** `id` is the id the stream uses for the same message:
  `client_message_id`, else the platform message id (`platform_message_id` of the row), only when
  both are missing `db:<row id>`. `db_id` is the row id. A board message's row carries its id
  itself: the gateway stores `client_message_id` and `hermes_plugin_id` in the row's
  `display_metadata` (`gateway/run_plugin_injection.client_message_metadata`; context compression
  keeps both). `origin` of such a row is `werkbank` only when `hermes_plugin_id` is this plugin
  (`platforms/werkbank`), another plugin's id for its rows. Rows are never matched by text or time.
* **One session only:** buffered entries carry the session id they arrived under; a snapshot uses
  those of its `session_id` and its compression ancestors — never those of a session `/new` replaced.
* **Complete up to `seq`:** every `user.message` announced at or before `seq` (accepted, steered,
  queued) is in `messages` even when its SessionDB row is not written yet (`from_buffer: true`,
  with `delivery`); a steered message that never gets an own row stays there while the plugin
  keeps it (200 per session). Messages accepted but not announced yet arrive later as
  `user.message` with a higher `seq`. A buffered message counts as written only when a row with its
  id exists — a row without an id (e.g. a turn that failed before the agent persisted) and the
  buffered message are BOTH shown rather than paired by guesswork.
* **Folded messages (WB-1175).** A message steered or redirected into the running turn shares a
  row with others and its `content` carries the gateway's origin preamble (a redirect also the
  interruption scaffold in `api_content`). The core names them on the row:
  `display_metadata.folded_messages = [{ref, text, client_message_id?, hermes_plugin_id?,
  synthetic?} | {ref, internal: true}]` (`agent/folded_messages.py`, set by
  `gateway/session_events.folded_part`; `ref` = the id the `user.message` was announced under).
  Such a row becomes one user message per part — `id` = `ref` (without one `db:<row id>#<n>`),
  `text` = the sender's own words, same `db_id`; an internal part none. That confirms the buffered
  entry by its id. A row without the marker (an older core) stays as it is — never matched by text.
* **Not the owner's words (WB-1175), by markers only:** a compaction handoff
  (`_compressed_summary`) shows only the human part the core's `user_originated_turn_view` returns,
  a standalone handoff nothing; a user row with `display_kind` `hidden`, `internal_notification`,
  `async_delegation_complete` or `process_complete` is not shown unless it names a sender's
  `client_message_id` (a board message is injected as an internal event).
* **A plugin's own words (WB-1182): a system line.** A plugin injection WITHOUT a
  `client_message_id` (the Werkbank wake order `werkbank_admin_wake`: `ctx.inject_message(text,
  origin=…)`) still names its plugin: the gateway stores `hermes_plugin_id` on the row (via
  `client_message_metadata`), sets `injected_by` on its `user.message`, and a folded part keeps
  `hermes_plugin_id` with the plugin's text. Such a gateway-internal row (or folded part) becomes
  `{role: "system", kind: "system", herkunft: <plugin id>, origin: <plugin id>, text, id: db:<row>}`
  — never a user message, never by its text. A board before WB-1182 skips `role: system`. Internal
  rows without a plugin stay hidden; the board's own messages (with a client id) stay user messages.
* **Where a buffered message stands (WB-1175):** before the first history row whose id lies above
  its mark (the session's highest row id when it was announced) — row ids only grow, the clock is
  never read; without a mark at the end.
* **Final answer after `turn.done`:** the board re-syncs once after `turn.done`. When the turn's
  assistant row is not in the SessionDB yet, the snapshot carries the `final_response` of that
  `turn.done` as an assistant message (`id` = turn id, `from_buffer: true`) until an answer row of
  THAT turn exists. When `turn.done` names the row (`message_uid`), only a row with that uid counts
  (also after compression copied it). Otherwise by row ids, which only grow (`messages.id` is
  AUTOINCREMENT): the plugin notes the highest row id of the session at each `turn.start` (and when it
  first observes a session); the answer row of a turn is the first assistant text row (no tool calls)
  above that mark and not above the next `turn.start`'s mark. A turn begun before the plugin observed
  the session uses the observation mark. Never the clock, never the text — the same answer twice
  stays twice. Then it is shown once (as `db:<id>`). `turn.done` names only a row this turn wrote
  (the gateway's `history_offset`) and only one with visible text; an empty assistant row never
  stands for the buffered answer.
* **Buffered entries are a bridge, never a second history.** An entry leaves the plugin buffer for
  good once its row was confirmed: seen in a snapshot (by id / uid / the row-id rule above) or, for
  an answer, reported written by `turn.done` (`row_id` at or below the session's highest row id,
  `SELECT MAX(id)` via `SessionDB.max_message_row_id`). A compression (in place or by rotation) or
  `/undo` that later takes the row out of the active history never brings the buffered copy back.
  Independent of the window: an entry whose row (`row_id`) or mark lies below the first row of the
  active history is not shown; only answers of turns after the newest confirmed answer are shown
  (in practice the last one or two); a new session id drops the answers of the old one.
* **Remaining limits (honest):**
  - An answer whose `turn.done` carries no uid (older core, empty row) is matched by row marks; if
    it was never seen in a snapshot and a compression / `/undo` happens, it is dropped, not shown
    twice. Without a watermark (store unreadable) entries cannot be checked against row ids: an
    entry may then be missing until its row is read, never doubled by guesswork.
  - A message queued during a turn that compresses in place may be missing from a snapshot taken
    between the compression and its own row write (its mark lies below the new rows); the stream's
    `user.message` still carries it.
  - A row observed between the agent's flush and `turn.done` carries no uid in the buffer yet; the
    row itself is in the history, so nothing is lost.
  - Under a local connection flood a legitimate request can be delayed: unauthenticated
    connections are capped (`max_pending`, the oldest is hung up) and must send their headers
    within `HEADER_DEADLINE_S` (10 s); a client that sends its headers slowly may be dropped and
    has to reconnect.
  - `/retry` does NOT carry the board's id over: it rewinds the last user turn and sends its text as
    a new message without `client_message_id` (`gateway/slash_commands_session._handle_retry_command`).
    The snapshot then shows a plain row (`db:<id>`, origin of the session's platform); the board's
    message id is gone with the rewound row.
  - Rows written by a core before `hermes_plugin_id`: a `client_message_id` starting with `wb-`
    (the board's own ids) counts as origin `werkbank`.
* **Command replies (WB-1256)** have no SessionDB row: the last 20 `command.reply` texts of the
  session (its id or its compression lineage) are added as `{role: "system", kind: "system",
  herkunft: "befehl", command, id: "cmd:<client_message_id>", text, from_buffer: true}` where their
  mark says they arrived. `pending_choices`: the open cards (`choice.request` payload shape).
* A user message whose `client_message_id` has bound uploads carries `attachments` (WB-1174, same
  shape as on `user.message`; only while the plugin process knows them).
* History: newest 200 SessionDB rows via the store's read API (`get_messages`), tool output capped
  at 4 KB like `tool.end` (`truncated`). `pending_approvals` from `list_gateway_approvals`, commands
  redacted like the event; `pending_clarify` from `get_pending_for_session` (the oldest open one).
* `state: "arbeitet"` while a turn runs (open `turn.start` in the buffer or a running agent),
  else `"wartet"`. `session` counts tools/errors since the board first resolved the session in this
  plugin process. WB-1309: `provider`, `context_tokens` (prompt size of the last API call — what
  `/usage` shows, lower after a compression), `context_length` (window of the active model) and
  `compression_threshold` are those of the LAST turn end that named them (they survive epochs, like
  `model`); `context_percent` = `context_tokens / context_length`, `null` without both numbers.
  Nothing is estimated: an unknown number is absent.

### Weitere Restgrenzen (Review 4)
- Ohne uid gilt eine Antwort als bestätigt, sobald eine Assistant-Textzeile über ihrer Startmarke liegt. Schreibt eine In-place-Kompression alte Antworten mit neuen IDs neu, kann eine noch ungeschriebene Antwort ohne uid verworfen werden; sie fehlt, bis ihre Zeile geschrieben ist.
- Das Ausblenden gepufferter Nutzernachrichten unter der kleinsten History-Zeile greift auch bei Rotation (Nachricht unter alter Session-ID gepuffert, Zeile in der neuen).
- Ist die Antwortzeile leer oder kein Text, kommt `turn.done` ohne uid; die gepufferte Antwort verschwindet, sobald eine spätere bestätigt ist. Der Puffer ist Brücke, keine zweite History.
- Wird ein Puffer mitten im Snapshot-Bau verdrängt und neu angelegt, kann eine neue, noch ungeschriebene Antwort kurz fehlen, bis ihre Zeile geschrieben ist.

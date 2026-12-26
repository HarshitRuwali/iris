# The runs API contract

What the voice relay (`services/iris-voice-relay/iris_voice_relay.py`) sends to its agent and
reads back, and how `iris-claude-runs` meets it. Sources: the relay's own code, read end to
end for every call to the agent, and the Hermes API server (`gateway/platforms/api_server_runs.py`
and `api_server.py` in Hermes's checkout, read only) for the exact wire format. The test
`tests/claude-runs-relay-contract-test.py` drives this server with the relay's own client
functions, so a drift on either side fails a test.

Every request carries `Authorization: Bearer <API_SERVER_KEY>`. The relay reads the key from
the `API_SERVER_KEY=` line of its env file (`env_value`, `api_key`), at first use, never
printing it. For Claude that file is the service's token file (see [README.md](README.md)).
A wrong or missing token is `401` with `{"error": {"message", "type": "gateway_auth_error",
"param": null, "code": "gateway_auth_failed"}}`. Every other error uses the same envelope
(`type`, `code` vary).

## The five calls

### `POST /v1/runs`: start a run

Made by `Relay.post_run` (and `HeldRun.launch`, which calls it), timeout 30 s. The body
(`Relay.request_body`):

| Field | Sent when | Meaning for the relay | In iris-claude-runs |
|---|---|---|---|
| `input` | always | The words to answer (the speaker's transcript, or the fast tier's repaired text). Required. | The `<request>` of the prompt. A list of messages is accepted as in Hermes (the last one's `content`). |
| `instructions` | always | The voice rules, the time, the music device, notes on parallel runs and background jobs. Different on most requests. | Sent in an `<instructions>` block of the prompt, not as the system prompt, so the system prompt (the persona) stays identical and a warm client can serve any request. |
| `session_id` | always | `iris-voice-<ms>` for a fresh request, `iris-voice-test-<ms>` for a test run, the warm desk session's id in warm mode, or the id of the run that asked a question (the yes/no answer goes back into it). | Maps to a Claude session (`resume`). A known id continues its conversation; a new id starts one. Two runs of one id never overlap: the later waits `queued`. |
| `conversation_history` | a fresh request in its own session | Up to 24 recent messages (`{"role", "content"}`), because a fresh session has no memory. | Rendered into a `<conversation_history>` block of the prompt. |
| `model` | a fast-tier lookup | The model the run should use (default `claude-haiku-5-5`). | Applied with `set_model` before the turn. |
| `provider` | with `model` | Hermes's provider name (default `anthropic`). | Ignored: a Claude run has one provider. |
| `model_options.reasoning.effort` | when `IRIS_VOICE_REASONING` is non-empty (default `low`) | How much the model thinks. | `none` and `minimal` become `low`; `low`, `medium`, `high`, `xhigh` and `max` pass through. A different effort than `IRIS_CLAUDE_EFFORT` starts a client of its own instead of using a warm one. |

Reply: `202 {"run_id": "run_<hex>", "status": "started", "replayed": false}`. The relay reads
`run_id` only. A start that fails with a `model` set is retried once without `model` and
`provider` (and a fresh `session_id` when there was a history). Other fields Hermes accepts
(`previous_response_id`, `hosted_room_dispatch`, `Idempotency-Key`, `X-Hermes-Session-Key`)
are not sent by the relay and are ignored.

Errors: `400` (`invalid_json`, `invalid_input`, `invalid_session_id`, `invalid_instructions`,
`invalid_history`), `413` body over 1 MiB, `429 too_many_runs` when `IRIS_CLAUDE_MAX_RUNS`
runs are in flight (the relay's own limit is 4).

### `GET /v1/runs/<id>/events`: the event stream

Made by `read_events` in a thread per run (timeout 3600 s), parsed by `parse_sse`: a line
that starts with `data:` is JSON, every other line (`: open`, `: keepalive`, `id:`,
`: stream closed`) is ignored. Frames are `id: <seq>\ndata: <json>\n\n`. `Last-Event-ID` (or
`?last_seq=`) replays only the events after that seq, as in Hermes. The relay appends its own
`relay.stream_closed` when the stream ends and `relay.stream_error` when reading fails.

Every event is `{"event", "run_id", "timestamp", ...fields, "seq"}`. What the relay reads:

| Event | Fields the relay reads | What it does | Source in iris-claude-runs |
|---|---|---|---|
| `message.delta` | `delta` (or `text`) | Speaks the reply sentence by sentence as it arrives. | A `text_delta` of a main-agent stream event (`include_partial_messages`); a text block that was not streamed is sent whole. |
| `tool.started` | `tool` (or `tool_name`), `preview` | Ends the current sentence; may play a progress clip by the tool's kind. | A `tool_use` block of an assistant message. `tool` is the Hermes name when there is one (`Bash` is `terminal`, `WebSearch` is `web_search`, `WebFetch` is `web_extract`, `Read` is `read_file`, `Write` is `write_file`, `Edit` is `patch`, `Glob` and `Grep` are `search_files`, `Skill` is `skill_view`, `Agent` is `delegate_task`); an MCP tool keeps `mcp__<server>__<tool>`. `preview` is the command, path, query or url on one line, at most 200 characters. Also `tool_call_id`. |
| `tool.completed` | `tool` (or `tool_name`) | Cancels the clip still waiting for that tool. | A `tool_result` block. Also `duration` (seconds), `error`, `tool_call_id`. |
| `approval.request` | `description` or `command` | Asks a yes/no question and posts it to the room. | See Approvals below. |
| `run.completed`, `run.failed`, `run.cancelled`, `run.interrupted` | none (the event only ends the wait) | Reads the status next. | The terminal event. `run.interrupted` is not produced (a restart loses the run: see Limits). |
| `reasoning.available`, `reasoning.delta` | none | Counted as quiet events. | Not produced. |
| any other | none | Logged by name. | `approval.responded` (`choice`, `request_id`, `resolved`) after an approval. |

Order, as in Hermes: the status is already terminal when the terminal event is written, and
the stream ends right after it. A run's stream also replays from the start for a reader that
connects late, which the held-run buffer relies on.

Terminal event fields (`run.completed`): `completed: true`, `partial: false`,
`interrupted: false`, `output`, `usage` (`input_tokens`, `output_tokens`, `total_tokens`,
`cache_read_tokens`, `cache_write_tokens`), `runtime` (`provider`, `model`). `run.failed`:
`completed: false`, `error`. `run.cancelled`: `completed: false`, `interrupted: true`.

### `GET /v1/runs/<id>`: the status

Read by `RunWatcher.final_reply` once an end event arrived, up to 60 times a second apart
while the status is one of `running`, `queued`, `stopping`, `waiting_for_approval` (the relay's
`BUSY_STATES`). The relay reads `status` and `output`: the reply is `output` (stripped), or
`The run ended as <status>.` when it is empty, and `status == "failed"` makes a lookup run be
retried on the default model.

```json
{"object": "hermes.run", "run_id": "run_...", "status": "completed", "created_at": 0.0,
 "updated_at": 0.0, "session_id": "iris-voice-...", "model": "claude-sonnet-5-5",
 "last_event": "run.completed", "output": "...", "usage": {}, "runtime": {}}
```

Statuses: `queued` (waiting for a turn of the same session), `running`,
`waiting_for_approval` (the document then also has `approval`, the request event),
`stopping`, and the terminal `completed`, `failed` (`error` is set), `cancelled`. Unknown
run: `404 run_not_found`. Finished runs are forgotten after `IRIS_CLAUDE_RUN_TTL_S`.

### `POST /v1/runs/<id>/stop`

Sent by `HeldRun.send_stop` (a run the fast tier did not need, or one a barge-in or a repair
made pointless), no body, timeout 30 s, a failure only logged. Reply
`200 {"run_id", "status": "stopping"}`; for a finished run the status document; `404` for an
unknown run. In iris-claude-runs the pending approval is denied, the SDK client is
interrupted, and a run that has not ended within 8 s is cancelled; a run that is still
queued is cancelled at once. It ends `cancelled`.

### `POST /v1/runs/<id>/approval`

Sent by `Relay.answer_approval` with `{"choice": "once"}` (a yes) or `{"choice": "deny"}`
(a no, or a question that lapsed after 120 s). The relay never sends `request_id`.
Reply `200 {"object": "hermes.run.approval_response", "run_id", "choice", "resolved": 1}`.
`once`, `approve`, `approved`, `allow` and `yes` mean once; `deny`, `denied`, `no` and
`reject` mean deny. `session` and `always` are refused (`400 invalid_approval_choice`): a
spoken answer never widens into a standing grant. `409 approval_not_pending` when the run is
not waiting. A `request_id`, when sent, must match the pending request.

## Approvals

By default (`IRIS_RUNS_PLANS=0`) iris-claude-runs never asks: its unit sets
`NoNewPrivileges=yes`, so `sudo` cannot work, and a command that elevates (sudo, pkexec, doas, su) is refused outright (the model is told it
needs approval in Matrix) whether or not a deny rule matches. The endpoint and event below
are then reached only by the server's test-only `ask` mode (`Policy(elevation="ask")`), where
a command that no deny rule refuses waits for an answer. With `IRIS_RUNS_PLANS=1` a job that
changes something is asked about as a plan: `command` holds every command and file, one after
the other, `description` a summary followed by the same, and `pattern_key` starts with
`plan:`. A yes to a plan must carry its `request_id` (else `409`); a no need not. The relay
sends no `request_id`, so by voice a plan can only be declined.
The run emits `approval.request`, with the fields Hermes's event has: `command` and
`description` (the gate's text: "Iris wants to run this with sudo: ..."), `pattern_key` and
`pattern_keys` (a hash of the exact command), `allow_permanent` and `allow_session` (both
`false`), `choices` (`["once", "deny"]`), `request_id` and `expires_at` (when it lapses, seconds
since 1970); its status becomes
`waiting_for_approval`. No answer within `IRIS_CLAUDE_APPROVAL_TIMEOUT_S` (default 300 s,
or 3600 s with plans on) is a
deny, as in Hermes; the relay lapses the question after 120 s and sends the deny itself.

A run asks one question at a time: a second one waits until the first is answered.
`GET /v1/runs?status=waiting_for_approval` (used by the phone app, not by the relay) returns `{"runs": [...], "version"}`, the
status documents of the runs that wait, newest first, each with its `approval`. With
`&seen=<version>&wait=<seconds>` (25 at most) the answer comes when any run's status has changed
since that version, so a client need not ask again and again.

## What the relay does not use, and iris-claude-runs does not serve

`/v1/runs/<id>/clarify`, `/steer` and `/resolve-unknown`, idempotency keys, room grants,
`/v1/chat/completions`, `/v1/responses` and `/v1/models`: `404 not_found`. `GET /health` answers
`{"status": "ok"}` without a token.

## Differences from Hermes that the relay can notice

- `subagent.*` and `message.interim` events are not produced; a subagent's own tool calls are
  `tool.started` and `tool.completed` events like any other.
- A run that is waiting for a turn of its session reports `queued`; Hermes does the same.
- The server holds runs in memory: after a restart a run id is `404`, and the relay (which
  reads the end of a stream as a lost run) says `I lost track of that run`. Hermes keeps
  runs across a restart in a database.
- Voice rules are enforced by the server, not by the model alone: see the README, "Voice
  rules".

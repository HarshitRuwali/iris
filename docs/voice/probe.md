# The probe

`iris-probe` (`services/iris-probe`) tests Iris end to end the way a person uses her. It asks the
questions of a suite, judges the answers against what each case expects, remembers every run,
and posts a short scorecard to Matrix. Run nightly, it says that something broke before the
owner finds out by asking.

```
iris-probe run [--suite PATH] [--only ID]... [--driver matrix|voice] [--post] [--dry-run]
iris-probe check
iris-probe history [-n N]
```

Exit status: 0 when every case passed (a skipped case is not a failure), 1 when a case failed or a
check did not hold, 2 for a usage or configuration error. `iris-probe --help` prints the
options and the environment.

## What it tests

Two drivers, chosen per case.

- **matrix** talks to Iris as a person would: a message in a private room, answered by Iris
  through the gateway. This is the whole path a Matrix user gets: the gateway, Hermes, its
  tools, and the reply as it arrives (new messages, and edits of them).
- **voice** hands the relay a test session in the voice spool and reads what it logged. This is
  the relay's own path: the fast path that answers a command locally, and the Hermes run for
  everything else. It is silent: see [Why voice cases are silent](#why-voice-cases-are-silent).

A case is one question and what must be true of the answer. The probe does not judge whether
an answer is wise, only whether it has the shape of a working one: the text matches what it
should, it does not say the usual failures ("not set up", "isn't connected", "something went
wrong"), the first reply came in time, and Iris did not send more messages than the case
allows.

## Setting it up

The probe needs its own Matrix account, so a probe message is never mistaken for the owner's.

1. **A non-admin account.** A server admin creates it through the Synapse admin API
   (`PUT /_synapse/admin/v2/users/<user id>` with a password and `"admin": false`), then signs in
   once as that account to get an access token and a device id
   (`POST /_matrix/client/v3/login`). Do not paste the token into a chat or a shell history; write
   it straight to the credentials file.
2. **Let Iris answer it.** Add the account to Iris's `MATRIX_ALLOWED_USERS` (in Hermes's
   environment file) and restart the gateway when Hermes says to. Without this Iris ignores it.
3. **A private, unencrypted room.** Create it as the probe account (`POST /_matrix/client/v3/createRoom`
   with `"preset": "private_chat"`, `"is_direct": true` and Iris invited) and let Iris join. The room
   must not be encrypted: the probe reads plain events. An encrypted event from Iris in the probe
   room fails the case, as a finding.
4. **The credentials file**, mode 0600, at the path in `IRIS_PROBE_CONFIG` (default
   `~/.config/iris/probe-matrix.json`):

   ```json
   {
     "homeserver": "https://matrix.example.org",
     "user_id": "@probe:example.org",
     "access_token": "<the probe account's token>",
     "device_id": "<its device>",
     "iris_user_id": "@iris:example.org",
     "room_id": "!room:example.org"
   }
   ```

   The probe refuses a file that others can read, and never prints or logs the token. Every request
   carries a `User-Agent: iris-probe/<version>` header, because a homeserver behind a proxy such as
   Cloudflare answers 403 to a client without one.
5. **A suite** at `~/.config/iris/probe-suite.toml` (or `--suite PATH`). Start from
   `services/iris-probe/suites/example.toml`, which asks generic read-only questions, and
   change them to ones that mean something at your place.
6. `iris-probe check` reports each of: the credentials file readable and private, the token's
   account, both accounts joined to the room, the voice spool writable, and the relay's journal
   readable. `iris-probe run --dry-run` prints the cases it would send and sends nothing.
7. `deploy/voice/install.sh probe` installs the command, `iris-probe.service` and
   `iris-probe.timer`. The timer runs the probe daily at 04:30 local time, after the nightly Hermes
   update at 03:30, and is installed but never enabled: `systemctl --user enable --now iris-probe.timer`.
   It is not persistent, so restarting the machine never fires a catch-up run.

The probe asks real questions of the live Iris. Keep a suite read-only, and keep to questions
whose answers cost nothing and change nothing. The example suite is read-only for that reason; a
reminder case is the usual exception, because it sets a real timer on every run, so the example
carries it only as a commented block to copy on purpose.

## The suite

A TOML file of `[[case]]` tables, with an optional `[defaults]` table. Unknown keys are an error,
and so is a regex that does not compile, so a typo fails before anything is sent. Patterns match
without regard to case. The cases run in the order of the file, one at a time, in the same
room, so a case can follow up on the one before it.

| Key | Meaning |
|---|---|
| `id` | Required. Lowercase letters, digits, `-` and `_`; unique in the suite. |
| `driver` | Required. `matrix` or `voice`. |
| `text` | Required. What is said. |
| `must` | Regexes that must all match the reply. |
| `must_not` | Regexes that must not match. When absent the built-in list applies (see below); `must_not = []` turns it off for the case. |
| `max_first_s` | The first reply must come within this many seconds. |
| `max_messages` | New messages (not edits) Iris may send for the case. Default 1: a second message is noise. |
| `expect_later` | `{ regex = "...", within_s = 180 }`: a message that must arrive later in the same room, for a reminder. Matrix only. The message that satisfies it is not counted against `max_messages`, and the case stays open for it. |
| `local` | Voice only. The local intent the relay must answer with, in place of a Hermes reply. The case then has no reply text, so it takes no `must`. |
| `quiet_s` | Matrix only. A case ends when this many seconds (default 25) pass after Iris's last activity; typing counts as activity. |
| `timeout_s` | The case ends at this many seconds (default 240) whatever Iris is doing. |

`[defaults]` accepts `must_not`, `max_first_s`, `max_messages`, `quiet_s` and `timeout_s`, and a
case's own value wins.

The built-in `must_not` list catches the phrases of a feature that is down: `not set up`,
`isn't connected` (also `set up`, `available`), `couldn't connect`, `unable to connect`,
`something went wrong`, `I can't`, `I cannot`, `I'm unable to`, `I don't have access`. It is the
`DEFAULT_MUST_NOT` list in `services/iris-probe/src/suite.rs`.

`services/iris-probe/suites/smoke.toml` is three fast cases for a check right after a deploy:
`iris-probe run --suite services/iris-probe/suites/smoke.toml`.

### How a Matrix case is read

The probe takes an initial `/sync` for a starting point, sends the text, then long-polls
`/sync` from that point and collects the events from Iris in the probe room; the starting point
already leaves out everything before the question, so no event is filtered by the clock of the
probe's machine. New messages and edits are counted apart (a reply streamed as a message and
edited as it grows is one message and several edits), and the last edit is the final text. An
edit of a message that is not this case's (a late reply to an earlier question) is ignored.
Typing by Iris is noted and keeps the case open. The first reply is the time to Iris's first
message.

A case that ends at its time limit may have a reply still on the way. The probe then keeps
polling until Iris has shown no activity (a message, an edit or typing) for `quiet_s`, at most
five minutes, before the next case is asked, so a late reply is never read as the answer to
the next question. A poll that fails after the time limit does not discard what was collected.

### How a voice case is read

Before writing a voice case the probe waits while `.pending` or `.speaking` exists in the voice spool, because a real
request is in flight. After ten minutes it gives up, skips that case and every voice case after it, and reports them as
skipped, not failed. It then writes `{"text": ..., "test": true, "origin": "wake"}` as
`<ms>.json` (through `.<ms>.json.tmp` and a rename, so the relay never sees half a file) into
`voice-spool/` of the data directory (`IRIS_DATA_DIR`, default `~/.local/share/iris`), and follows
`journalctl --user -u iris-voice-relay -o cat`. While the case runs and when it ends the probe looks at
`.pending` and `.speaking` again: a real request that started meanwhile makes the case `skipped` (the
journal then holds another session's lines too), not failed.

The relay ends each line it logs for a test session with the session file's id, the `<ms>` of its
name, and the probe reads only the lines that carry the id it wrote:

| Journal line | Meaning |
|---|---|
| `test reply: [<id>] <text>` | The Hermes answer (the relay logs the first 200 characters). |
| `test: local <intent> would run <function>, not run [<id>]` | A command the fast path answers locally. |

A line without the id (another session's, or an error or tool event, which the relay does not tag)
is not read, so the probe reports no tool count and no relay error for a voice case; a case whose
session produced no tagged line ends as `no reply` at its time limit.

## Reading the result

`iris-probe run` prints one JSON line per case as it finishes (`"type": "case"`, with `id`,
`driver`, `status` of `pass`, `fail` or `skipped`, `first_s`, `messages`, `edits`,
`reasons` and the start of the `reply`), then one line for the run (`"type": "run"`). It appends the run, without the replies,
to `probe/history.jsonl` in the data directory (mode 0600). `reasons` name the patterns that failed
and never quote the reply, so the history holds no reply text. `iris-probe history -n 5` lists the last runs.

Each case is compared with the latest earlier run that actually ran it. A case that passed
then and fails now is a **regression**. A first reply more than 50 percent slower and more than
3 s slower is a **latency regression**.

With `--post`, one short scorecard goes to the home room through the matrix-outbox socket
(`iris-matrix-send`'s own client, never `hermes send`), at most 600 characters:

```
Iris scorecard: 12/14 pass, first reply p50 6.2 s. Failed: calendar-today (reply matched /not set up/). Regressed: weather-home.
```

Failed cases come first with their first reason, then regressions, then slower replies, and
when the list is long the rest are counted (`+3 more`). A skipped case is counted apart. A scorecard that cannot
be posted makes the run exit 1.

## Why voice cases are silent

The relay never speaks or posts a session marked `"test": true`: it logs what it would have
done and stops. A probe at 04:30 must not wake the house or put a test question in the owner's
Matrix room, so a voice case reads the journal instead of listening for sound. What a voice case
does not cover is the audio path: the listener, the wake word and the speech server. The
deploy check ([deploy-check.md](deploy-check.md)) covers those.

## Files

| Path | Job |
|---|---|
| `services/iris-probe` | The command. |
| `services/iris-probe/suites/example.toml`, `services/iris-probe/suites/smoke.toml` | A generic example suite and a three-case smoke suite. |
| `deploy/voice/iris-probe.service`, `deploy/voice/iris-probe.timer` | The nightly run (installed, never enabled). |
| `deploy/voice/install.sh probe` | The installer drop-in (`deploy/voice/components/` holds one per component). |
| `~/.config/iris/probe-matrix.json`, `~/.config/iris/probe-suite.toml` | The credentials and the suite: yours, never in the repository. |
| `probe/history.jsonl` in the data directory | One line per run. |

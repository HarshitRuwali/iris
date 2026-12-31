# Phone and watch endpoint

A push-to-talk client (an iPhone, and an Apple Watch through it) can send Iris one request
over the tailnet and get her answer back as text and as her voice, instead of speaking to
the desk microphone. The endpoint is a part of the relay: a small HTTP server that the relay
starts itself. The Python relay has it in `services/iris-voice-relay/iris_phone.py`, the
[Rust relay](relay-switch.md) in `services/iris-relay-live/src/phone`; the two behave the same and
read the same token file. There is no extra systemd unit. The Python file is also the `iris-phone`
command that manages the devices allowed to use either. The app that calls it is in this repository, in [`apps/iris-phone`](../../apps/iris-phone/README.md).

The endpoint listens on `127.0.0.1` and nowhere else, and it is never exposed publicly: it
is published inside the tailnet only, behind `tailscale serve`, which is the proxy that
terminates TLS. No setting widens the address.

## How a request runs

1. The client sends one recording (or a typed text) with its device token to
   `https://<the box's tailnet name>/iris/v1/ask`. `tailscale serve` passes it to
   `127.0.0.1:8651`.
2. The token is checked before anything else, for every path and for GET, POST, PUT, PATCH,
   DELETE, HEAD and OPTIONS (any other method gets a 501 and nothing runs).
3. A recording is transcribed by one `iris-listen --transcribe <dir>` child of the relay
   (see [iris-listen](config/iris-listen.md#iris-listen): no microphone, no wake
   detection). It is started when the relay starts if at least one device token exists, and
   otherwise on the first recording. It stays loaded, unless `IRIS_PHONE_IDLE_S` says to
   unload it while no recording comes ([Recogniser](#recogniser)). The model directory, hotwords file, vocabulary and
   score come from the desk listener's own unit (see [Recogniser](#recogniser)). A text
   request skips this step.
4. The request goes through the relay's own order, once and synchronously, in the request's
   own thread: nothing heard, a yes or no to a question of hers, the local commands
   ([the local fast path](fast-path.md#the-local-fast-path)), [the fast tier](fast-tier.md#the-fast-tier),
   then Hermes with phone instructions. The local handlers are the relay's own, so a timer
   set from the phone rings at the desk, and music, volume and lamp commands act on the desk.
   A phone request is push to talk, so there is no `[IGNORE]` rule: every request gets an
   answer.
5. Phone requests share the desk's conversation history. Each exchange is posted as
   `You (phone, <device>): ...` and `Iris: ...`, to the voice notes room, or, when the reply
   holds work content, to the work room (the relay's own rule, see
   [Work room](work-room.md#work-room): the `=> work` header, which is removed, a work
   term, or the work-mark marker of the run's session). A work exchange never reaches the
   voice notes room or the fast tier's history. A Hermes run for the phone never takes one of
   the desk's run slots.
6. The answer goes back as JSON. Unless the client asked for none, it carries the spoken
   part (at most the first sentences of the reply) as a WAV in her voice, synthesised by
   `iris-tts` (its socket first, else one spawn, as for the desk).

What the phone path does not do, because it is a different shape of request: compound
commands ("pause and set a timer") go to the fast tier and Hermes as one request; the focus
that makes "again" or "chill" mean the last action is neither used nor set; a command the
recogniser bent, or a learned alias that needs music playing, is not matched; the voiceprint
gate does not apply (the device token is the proof of who is asking); call mode does not
hold or drop the request, and the memory search and the warm desk session are not used.

## Approvals and questions

- A Hermes approval request (a tool that needs permission) on a phone run is denied at once,
  and the desk is never asked. The reply says the action was refused from the phone and has
  to be asked again at the desk. This holds for a run that outlives the wait too.
- When her reply ends "Yes or no?" (a critical action: deleting data, restarting a service,
  pushing code, sending messages, spending money), nothing has been done yet. The next
  request from the same device within two minutes (`IRIS_YESNO_LAPSE_S`, the desk's own limit),
  if it is a yes or no in any wording the desk takes ("do it", "sounds good", "never mind"),
  goes back into the same Hermes session as the answer, but only when the request is marked as a
  press (below).
- A yes or no without that mark starts no run while the question waits. A yes is answered with
  "A yes needs a press: press to talk, then say it again.", and the question stays open for the
  press; a no, or a yes with a "but don't" in it, cancels the question and is answered with
  "Okay, I won't do it." A plain command that reads like an answer ("cancel the timer") runs as
  one. Any other request clears the question, and a question belongs to the device that was asked.
- Her "Yes or no?" questions are left out of the conversation that the fast tier and Hermes get
  with a request that may not answer them: every request without a press, and a yes or no that
  came too late or from another device. Otherwise a model could read those words as the consent.
- A press is a person's own action: a recording they started and ended (a press, a tap, the
  Action Button, a widget or the watch), or typed text. The client says so with `?press=1`
  on a WAV request or `"press": true` in JSON; without it a yes is never taken as
  consent, so a TV or another person saying "yes" in a recording the app
  started by itself cannot confirm an action. The app never starts listening on its own
  after a reply that waits for a yes or no (the reply's `asks_yes_no` is true, or its text
  ends "Yes or no?"): that answer needs a press. After other replies that end in a
  question it may listen on its own, and what it records then is sent without the press
  mark.
- A Hermes run that lasts longer than the wait is answered with "Still working on it; the
  answer will go to the voice notes room.", and the answer is posted to its room when the
  run ends.

## API

Every call needs `Authorization: Bearer <token>`. Paths work with or without a leading
`/iris` (`tailscale serve` may or may not strip its mount point), so the same calls can be
tried against `http://127.0.0.1:8651/v1/ping` on the box.

`GET /v1/ping` returns `{"ok": true, "device": "<name>"}`.

`POST /v1/ask` takes one of:

- a WAV body, `Content-Type: audio/wav` (also `audio/x-wav`, `audio/wave` or
  `application/octet-stream`): 16 kHz, mono, 16-bit, at most 60 s. A recording up to a
  second over is cut to its first 60 s; a longer one is refused. The body may be up to
  64 KiB more than 60 s of audio, which leaves room for the header an Apple recorder writes.
  `?audio=0` leaves the reply audio out.
  `?press=1` marks it as started by a person (see [Approvals and questions](#approvals-and-questions)).
- JSON `{"text": "...", "audio": true, "press": false}`, for tests with curl: `text` is 1 to
  2000 characters, `audio` asks for the reply audio (default true), `press` says a person
  typed it (default false: a yes or no in it is not taken as an answer).

The reply is JSON:

| Field | Content |
|---|---|
| `transcript` | What was heard (the text itself for a JSON request). |
| `reply` | Iris's full answer as text (a work reply without its `=> work` line). |
| `spoken` | The part read out: at most three sentences of `reply`. |
| `path` | Who answered: `local`, `fast`, `hermes`, or `none` (nothing was heard). |
| `audio` | `spoken` as a base64 WAV in her voice, or `null` (none was asked for, or it could not be made). |
| `asks_yes_no` | `true` while a "Yes or no?" question of this device's waits for an answer; the app then does not listen on its own. |
| `ms` | How long the request took, in milliseconds. |

Errors, all `{"error": "<short reason>"}`; none carries a path, a stack trace or a
transcript:

| Code | Meaning |
|---|---|
| 400 | A JSON body that is not valid: not JSON, not an object, `text` missing, empty or too long, `audio` or `press` not true or false. |
| 401 | The token is missing, wrong or revoked. Every method and path answers this before it does anything else. |
| 404 | Unknown path or method, with a valid token. |
| 408 | The body did not arrive in full: the connection stalled for 30 s, or the upload took over 60 s. |
| 411 | No `Content-Length`, or one that is not a plain number. |
| 413 | The body is over the limit (60 s of audio plus 64 KiB, 1,985,536 bytes; it applies to JSON too). The answer is sent without waiting for the upload, and up to 4 MiB of the rest is read and dropped so the client can read it. |
| 415 | The `Content-Type` is not one of those above, or the audio is not a 16 kHz mono 16-bit WAV, is empty, has no whole samples, or is more than a second over 60 s. |
| 500 | The relay failed while answering. |
| 503 | `busy`: three requests are already being handled. Or `speech to text unavailable`: the recogniser could not be started or failed during the request (the next request starts it again). |

A JSON test, a plain command with no reply audio, with the token read into a variable
instead of typed on the command line:

```sh
read -rs TOKEN
curl -s -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"text": "what time is it", "audio": false}' \
  https://<the box's tailnet name>/iris/v1/ask
```

## Device tokens

Each device has its own token. `iris-phone` manages them and needs only the standard library:

| Command | Does |
|---|---|
| `iris-phone add NAME` | Makes a token for device `NAME` (1 to 32 letters, digits, dot, dash or underscore) and prints it once. Only its SHA-256 hash is stored. |
| `iris-phone list` | Prints the device names. |
| `iris-phone revoke NAME` | Removes the device. The relay rereads the file when it changes, so the token stops working at once, with no restart. |

The hashes are in the file `IRIS_PHONE_TOKENS` names (default `~/.config/iris/phone-tokens`,
mode 0600, one `<sha256> <name>` line per device); a missing directory is created with mode
0700 and an existing one keeps its mode. The option `--tokens PATH` goes before the
subcommand and uses another file, which then also has to be the relay's `IRIS_PHONE_TOKENS`.
A token is compared against every stored hash in constant time. A lost device is revoked by
name; the token cannot be recovered from the file.

## Enable it

In this order:

1. `deploy/voice/install.sh relay` copies `iris_phone.py` beside the relay (the relay loads
   it from there) and installs the `iris-phone` command. It restarts nothing without
   `--restart`.
2. `iris-phone add <device-name>`, and give the token to the client.
3. `systemctl --user restart iris-voice-relay`, so the relay starts the endpoint and the
   recogniser. (`install.sh --restart relay` restarts it too, but that happens before the
   first token exists.)
4. Publish the endpoint inside the tailnet, adding only the path `/iris` and leaving the rest
   of the serve configuration as it is:
   `tailscale serve --bg --set-path /iris http://127.0.0.1:8651`. Never use
   `tailscale funnel` or another way to publish it on the internet, and never put it on a
   non-loopback address.
5. Check with the token in a variable: `read -rs TOKEN`, then
   `curl -H "Authorization: Bearer $TOKEN" https://<the box's tailnet name>/iris/v1/ping`.
   It answers `{"ok": true, "device": "<name>"}`; a 401 is a wrong or revoked token.

`IRIS_PHONE_PORT=0` turns the endpoint off, and no recogniser is started. The settings are in
[iris-voice-relay](config/iris-voice-relay.md#iris-voice-relay). A failure to start the
endpoint (a busy port, a broken module) is logged and the desk relay runs on without it.

## Recogniser

The endpoint hears what the desk hears: the model directory, hotwords file, BPE vocabulary
and hotword score are the ones the desk listener runs with, read from its unit, not copied
into the endpoint. Before each recording the relay reads `~/.config/systemd/user/iris-listen.service`
(with its `iris-listen.service.d/*.conf` drop-ins, so a `systemctl --user edit` override
counts); `IRIS_LISTEN_UNIT` names another unit file to read first, which is how to run the
relay from a checkout against `deploy/voice/iris-listen.service`. The
Parakeet directory is the third argument of the `iris-listen` command in `ExecStart`, with
`%h` and `$M` resolved, and `HOTWORDS_FILE`, `BPE_VOCAB` and `HOTWORDS_SCORE` are its
`Environment=` lines (one assignment per line, as the unit is written). Two things win over
the unit: `IRIS_PHONE_PARAKEET` for the directory, and a `HOTWORDS_FILE`, `BPE_VOCAB` or
`HOTWORDS_SCORE` set in the relay's own environment. When neither the unit nor
`IRIS_PHONE_PARAKEET` names a directory, speech to text is off (a recording gets a 503, a
text request still works) and the journal says so once at start.

A setting that changed since the last recording, by a new drop-in for example, is taken up without
a restart: the journal says `phone: the listener's recogniser settings changed`, and a recogniser
with the new settings loads beside the one that works, which goes on hearing until the new one is
ready. Settings that do not load, such as a model folder that is not there, change nothing: the
journal says `phone: the changed recogniser did not start, the old one stays`, and they are tried
again after a minute or when they change. For the time of a load both models are in memory. The desk
listener itself takes a changed unit up only when it is restarted. Two things are not read: the
unit's `EnvironmentFile`, and drop-ins outside `~/.config/systemd/user`.

The recogniser is a second copy of the model, about 1 GB next to the desk listener's, and it stays
in memory whether or not the phone is used. On a machine that is short of memory, or that seldom
hears from the phone, set `IRIS_PHONE_IDLE_S` (off by default; `600` is a good value): when no
recording came for that many seconds the child is ended, and the journal says `phone: transcriber
unloaded, no recording for a while`. The next recording starts it again as soon as its headers
have arrived and the token is checked, so the model loads while the recording uploads; that
request takes longer by what is left of the load (about 3 seconds on a 16-thread desktop CPU, more
on a slower one). The ones after it find it loaded. A text request never loads it.

It runs at `nice 10`, below `iris-listen` and `iris-tts` (`Nice=5`), so the
desk loop gets the CPU first.

## Limits and bounds

- At most three `/v1/ask` requests are handled at once; a fourth is answered 503 at once.
- A body is limited by its declared `Content-Length` before any of it is read; the audio is
  limited to 60 s before it reaches the recogniser; a text to 2000 characters.
- The request line and the headers have to arrive within 10 s in all, a body within 60 s, and a
  body that stalls for 30 s ends the request.
- At most 32 connections are open at once, with a token or without; a further one is closed at
  once, and the journal says so at most once a minute. The desk is served whatever connects here.
- A Hermes run is waited for 120 s (`IRIS_PHONE_RUN_S`), then followed for up to 30 minutes for its late reply.
- A critical action cannot be done from the phone: its approval request is denied.
- A timer set from the phone rings at the desk, not on the phone.
- No push notification: a late answer arrives in its room, not on the phone.
- The endpoint is reachable only while the box and the client are on the tailnet.

## Where the two relays differ

The Python relay's server and parsers are the standard library's; the Rust relay's are its own and
stricter. A client that sends what [API](#api) describes sees no difference.

| Sent | Python relay | Rust relay |
|---|---|---|
| A request line without a version, or of blanks | handled as HTTP/0.9, or closed | 400 |
| `HTTP/0.9` as the version | the body alone, without a status line | a whole answer |
| A target with an address in brackets | the connection is closed | 400 |
| `press` or its value percent-encoded in the query | decoded, so it counts as a press | not a press |
| JSON in UTF-16, or with `NaN`, a number out of range or half a surrogate pair | taken | 400 |
| A WAV with a damaged header | 415, or 500 when the library fails on it | 415 |
| A fast tier reply of a stall and then only a header line | an empty reply | Hermes answers |

The page that answers a request that cannot be read is shorter in the Rust relay, and its reason
text differs in places.

## Privacy and the journal

Recordings are never written to disk: the audio is held in memory, handed to the recogniser
and dropped. Neither a transcript, a reply, audio nor a token (nor the `Authorization`
header) is logged. A request logs one line with the device name, the path, the character
counts and the time; an unauthenticated request logs its method, path and status only, with
anything but printable ASCII replaced and the line cut short. A request that cannot be read logs
its status alone (`phone: http - - 400 device -`), since what stands in the place of the request
line may be a token. The transcript goes to the
fast tier and to Hermes as a desk request does, and the exchange is posted to its room as
text only (no recording).

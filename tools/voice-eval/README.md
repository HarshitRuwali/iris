# voice-eval

An offline evaluation harness for the voice loop. It replays a recorded take through the
real `iris-listen` binary with nothing wired to act, then scores what the listener did
against a ground-truth script, so a change to the wake word, the speech model or the
matcher is judged by numbers instead of by ear.

## Run it

```
tools/voice-eval/replay.sh <in.wav> <outdir>
python3 -I tools/voice-eval/score.py <script.jsonl> <outdir>
```

`replay.sh --help` lists the environment overrides (binary, model directory, keyword and
hotword files). A 3-minute take replays in about 16 s; the listener decodes on the CPU the
voice loop shares, so run it when the desk is quiet.

- **Input.** A 16 kHz mono 16-bit PCM WAV with a plain 44-byte header. `replay.sh` refuses
  anything else, and says which model or binary is missing instead of failing later.
- **What the replay does.** It runs the installed listener under `env -i` with
  `WAKE_TEXT=1 WAKE_DEBUG=1`, `KWS_MODE=shadow`, `DUCK=0`, `MIC_SILENT_S=0`, the unit's
  `DISPATCH_S`, `HEARD_MAX_WORDS` and `HEARD_MAX_S`, and a spool directory inside
  `<outdir>`. `ACK_WAV`, `ACK_SINK`, `SAVE_DIR` and `MISS_DIR` are unset, so nothing plays,
  nothing is saved elsewhere, and the relay, the music and the microphone are untouched. It
  starts no service and needs no unit.
- **Priority.** The listener runs at `nice -n 15`, and in the idle I/O class when `ionice`
  exists, so it yields to the live listener on the same machine.
- **Unit values.** `DISPATCH_S`, `HEARD_MAX_WORDS`, `HEARD_MAX_S`, `WAKE_TEXT` and `KWS_MODE`
  are copied by hand from `deploy/voice/iris-listen.service` into `unit_*` variables in
  `replay.sh`. Before each replay it compares them with the installed unit
  (`~/.config/systemd/user/iris-listen.service`, or `IRIS_LISTEN_UNIT`) and prints a warning
  for any that differ; it does not stop. Update the variables when the unit changes.
- **How replay differs from live.** There is no `ACK_WAV`, so a bare wake ("Iris." then a
  pause) plays no acknowledgement and that flow is not the live one. There is no relay, so
  no follow window opens after a spoken reply and no intent is executed; intents are only
  resolved offline by `score.py`. Treat the results as a measure of wake, transcription and
  matching, not of a whole conversation.
- **Output.** `<outdir>` is created mode 0700 with `events.log` (the listener's stdout; `t=`
  is audio time), `stderr.log` and `spool/` (one `<ms>.json` per session). `score.py` adds
  `score.json` (mode 0600).

`score.py` prints a summary and a per-line table and writes `score.json`:

- **Wake recall** on the lines that address Iris, and which were missed.
- **False wakes** on `talk` and `mention` lines, listed by line. A quiet line the listener
  took as a follow-up or a lone media command (not a wake) is listed apart, and so is a wake
  event that belongs to no line.
- **Intent accuracy** for each woken addressing line: the session text the listener
  produced is run through `iris_intents.match` (with the relay's origin rule, `allowed`)
  from `services/iris-voice-relay`, and compared with `expect`; `model` means no local
  intent. An `ideal` field, when a line has one, is scored separately. The listener's own
  `intent` from `spool/` is kept in `score.json` for comparison.
- **WER**, overall and per kind, over all script lines. A woken line is judged against its
  `cmd` or its whole `text`, whichever the listener's words fit better (a name inside a
  sentence makes the listener keep the whole sentence).
- A per-line table: outcome (`woke`, `followed`, `heard`, `ignored`, `missing`), expected
  and actual intent, word errors, and what was heard.

## How utterances are matched to lines

The listener's per-utterance events (`ignored ... text=`, `WAKE`, `COMMAND`, `HEARD`) are
aligned to the script in order with one word-level edit-distance alignment over the whole
take (lower case, no punctuation, digits spelled out). A `SESSION` line closes the wake and
follow-up events before it and gives the text the relay would receive. Consequences:

- A line read twice (a stumble, then the whole line) aligns its last copy. The stumble is
  reported as an extra utterance and left out of the WER; a stray wake in it is counted as
  a wake event that belongs to no line, not as a false wake.
- A bare wake and a command after a pause (`Iris. [wait one second] Next song.`) are one
  line; the command's session is the one scored.
- For an addressing line, the words outside `cmd` need not appear in the listener's text
  (it drops what comes before a leading wake phrase).

## Ground-truth script

JSONL, one line per script line:

```json
{"id":3,"kind":"command","text":"The graph was wrong. Iris, what time is it?","cmd":"what time is it","expect":"time"}
{"id":14,"kind":"hinglish","text":"Iris, gaana thoda dheere karo.","cmd":"gaana thoda dheere karo","expect":"model","ideal":"volume_down"}
{"id":5,"kind":"mention","text":"I told my friend about Iris.","expect":"no_wake"}
```

| Field | Meaning |
|---|---|
| `id` | Unique; any JSON value. |
| `kind` | `talk` (must not wake), `mention` (has her name or a sound-alike but is not addressed to her; must not wake), `command`, `question`, `hinglish` (address her; must wake). |
| `text` | What is read aloud. A `[wait one second]` style marker is a pause, not a word. |
| `cmd` | The command part, for the three addressing kinds (defaults to `text`). |
| `expect` | An intent name from `iris_intents.py`, `model` (the relay sends it to Hermes) or, for `talk` and `mention`, `no_wake`. |
| `ideal` | Optional: the intent the line should resolve to when `expect` records a known gap. |

Lines are in the order they are read. `score.py` refuses a script with a missing key, an
unknown kind, a duplicate `id`, or `no_wake` on an addressing line.

## Privacy

Recordings and transcripts are his voice and his room. Keep them, the scripts for them and
every `<outdir>` in `~/.local/share/iris/eval/` (mode 0700) and nowhere else: never in this
repository, the vault, a PR or a log. `score.py` prints only transcripts from `<outdir>`
and counts, and never the environment. The tests use hand-written text fixtures only.

## Tests

```
python3 -I tools/voice-eval/test_score.py
```

CI runs it in the `python` job.

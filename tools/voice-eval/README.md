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

`replay.sh --help` lists the environment overrides and what is not passed. A 3-minute take replays in about 16 s; the listener decodes on the CPU the
voice loop shares, so run it when the desk is quiet.

- **Input.** A 16 kHz mono 16-bit PCM WAV with a plain 44-byte header. `replay.sh` refuses
  anything else, and says which model or binary is missing instead of failing later.
- **What the replay does.** It runs the installed listener under `env -i` with the unit's
  settings, `WAKE_DEBUG=1`, `DUCK=0`, `MIC_SILENT_S=0` and a spool directory inside
  `<outdir>`. `ACK_WAV`, `ACK_SINK`, `SAVE_DIR` and `MISS_DIR` are not passed, so nothing
  plays, nothing is saved elsewhere, and the relay, the music and the microphone are
  untouched. It starts no service.
- **Priority.** The listener runs at `nice -n 15`, and in the idle I/O class when `ionice`
  exists, so it yields to the live listener on the same machine.
- **Settings come from the unit.** `replay.sh` reads the repository's copy of
  `deploy/voice/iris-listen.service` (or the file in `IRIS_LISTEN_UNIT`) through
  `replay_config.py`: every `Environment=NAME=value` line (`%h` is `$HOME`), and the listener
  binary, keyword spotter directory, keywords file and speech model directory named on the
  `ExecStart` line. The model, its vocabulary, `HOTWORDS_SCORE` and every other tuning value
  are therefore the ones the unit runs; nothing is copied into the script, so a change to
  the unit needs no change here. An environment variable of the same name overrides the
  unit's value (`MODELS` moves the model directory and every unit path under it).
- **What is not passed.** From the unit: `M` (a shell variable of the `ExecStart` line),
  `SRC` (the microphone; the audio is the WAV), `SAVE_DIR` and `MISS_DIR` (would write into
  the live data directories), `ACK_WAV` and `ACK_SINK` (would play sound), and `SPOOL_DIR`
  (replaced by `<outdir>/spool`). Any later unit variable named `*_DIR`, `*_WAV`, `*_SINK`,
  `*_CMD`, `*_BIN`, `*_ROOT`, `CORPUS_*`, `ENROLL_*` or `COHORT_*` is held back by name the
  same way. `WAKE_DEBUG=1`, `DUCK=0` and `MIC_SILENT_S=0` are set by the replay whatever the
  unit says, and an environment variable cannot switch any of these back on.
- **See the settings.** `tools/voice-eval/replay.sh --print-config` prints every setting the
  listener would get, with its source (`unit`, `environment` or `replay-only`), and the unit
  variables that are not passed. It needs no WAV, models or listener binary; run it before a
  comparison to confirm which model and vocabulary a number was measured with.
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
take (lower case, no punctuation, numbers up to 99 spelled out, as `tools/textmetrics.py`
defines it for every tool, so the error rates of `score.py`, `asr-finetune/ft.py` and
`reading/cut_lines.py` can be compared). A `SESSION` line closes the wake and follow-up
events before it and gives the text the relay would receive. Consequences:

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

## Garbled transcripts

`garbled_eval.py` measures how the fast tier reads noisy far-field text, the prompt in this
checkout against an older one (`--old-ref`, default `origin/perf/fast-prompt-cache`).
`garbled-cases.jsonl` holds the invented cases (text, the state the model is told, and what
is wanted: `local:<intent>`, `ask:<part of the guess>`, `do:<part of the request>`, `hermes` or
`drop`; the state may hold the player, `lamp` and `timers` lines, the `origin` (wake or follow) and
the conversation so far). A case the
relay's matcher takes is a local command for both prompts and is not sent to the model. It
posts one request per other case to `IRIS_FAST_URL` (the environment, else that one key of
`~/.config/iris/env`), once for each prompt, and prints how many cases each prompt got
correct, wrong, asked about when it should not have (ask-on-clear), dropped when they
were real (drop-of-real) and acted on when they should not have been (bad-do). The model server is shared with the voice loop: run it once, not in
a loop. `--dry-run` builds every body and sends nothing. See
[the fast tier](../../docs/voice/fast-tier.md#a-garbled-request-and-a-question-when-unsure).

```
python3 -I tools/voice-eval/garbled_eval.py [--cases FILE] [--old-ref REF] [--dry-run]
python3 -I tools/voice-eval/test_garbled_cases.py
```

## The repairs store

`repairs_report.py` reads the relay's repairs store (every request whose words heard and words
acted on differ, with the recording) and prints counts by how, outcome, intent and player state
and the share that is a training label; `--export MANIFEST` writes the labelled pairs as a NeMo
manifest. It uploads nothing and changes nothing in the store. Fields, location and the pause
file are in [the repairs store](../../docs/voice/corpus-and-eval.md#the-repairs-store).

```
python3 -I tools/voice-eval/repairs_report.py [--dir DIR] [--export MANIFEST]
python3 -I tools/voice-eval/test_repairs_report.py
```
## Repair eval

`repair_eval.py` measures the fast tier's repair of a transcript (see "Repair with context" in
[docs/voice/fast-tier.md](../../docs/voice/fast-tier.md#repair-with-context)) on real past
requests:

```
python3 -I tools/voice-eval/repair_eval.py --dry-run --limit 5
python3 -I tools/voice-eval/repair_eval.py [--limit N] [--out DIR] [--url URL]
```

It reads the session jsons in `~/.local/share/iris/voice-notes/` (`--notes`; real sessions of
origin `wake` or `follow`, `--origins`, with some words), asks the model twice per request with
the relay's own prompt code, once as the prompt was before the context and once with the
reference block (his vocabulary of today, and the requests of the 15 minutes before as `He said`
lines), and judges each repair: the old column by the relay's guards from before the
vocabulary rule (`only_drops`, `repair_ok`, `grounded_repair`), the new column by the cap as it
runs now (`repaired_text`). The model is the one at `IRIS_FAST_URL` (or `--url`); only a
loopback, private, tailnet (`100.64.0.0/10`), `localhost` or `*.ts.net` host is accepted (a
name must resolve to such addresses), anything else is refused, and the call uses no proxy and
follows no redirect. `--limit N` replays the newest
N requests. `--dry-run` builds the prompts and calls nothing. Each call is one non-streamed
request on a model the voice loop shares: keep `--limit` small and run it when the desk is
quiet.

`report.jsonl` in `~/.local/share/iris/eval/repair-<UTC time>/` (`--out`) has one object per
request: `file`, `origin`, `raw`, and for `old` and `new` the `route`, the `repair` text,
`accepted` (the cap let it stand) and `widened` (only the vocabulary rule did); `summary.json`
holds the counts (answered, dropped, routed, repairs that differ from the raw words, accepted,
widened, errors, and the requests where old and new differ). A call that fails is counted as an
error and the replay goes on. The directory is made mode 0700 when the tool creates it (an existing one keeps its mode) and the files are 0600; the report holds
his words, so it never goes into the repository, a PR or the vault. The tool prints counts only.
`python3 -I tools/voice-eval/test_repair_eval.py` tests it with a stand-in model server.

## Privacy

Recordings and transcripts are his voice and his room. Keep them, the scripts for them and
every `<outdir>` in `~/.local/share/iris/eval/` (mode 0700) and nowhere else: never in this
repository, the vault, a PR or a log. `score.py` prints only transcripts from `<outdir>`
and counts, and never the environment. The tests use hand-written text fixtures only.

## Tests

```
python3 -I tools/voice-eval/test_score.py
python3 -I tools/voice-eval/test_replay_config.py
python3 -I tools/voice-eval/test_garbled_cases.py
python3 -I tools/voice-eval/test_repairs_report.py
python3 -I tools/voice-eval/test_repair_eval.py
```

The second one runs `replay.sh --print-config` against a fixture unit and the real unit, and
one replay with a stand-in listener; it needs no models. The third checks the garbled cases against the relay's own matcher, the fourth the repairs report on a fixture store. CI runs all of them in the `python` job.

# iris-learn

A weekly job that learns, from the week's voice sessions, which misheard whole utterances
meant which local command ("Scoop the soul." for "skip the song"), applies the safe ones
and posts a plain-text report. Standard library only. Nothing leaves the box except the
report, which goes to the owner target (`IRIS_OWNER_TARGET`: the Matrix voice notes room by
default, or the Hermes app or another gateway platform) through `iris-matrix-send`.

Installed by `deploy/voice/install.sh learn` as `~/.local/bin/iris-learn`, run by
`iris-learn.timer` (Fridays at 22:00 local time, not persistent). The learned entries live
in `aliases.learned.json` in the data directory (`IRIS_DATA_DIR`, default
`~/.local/share/iris`), which `iris_intents.py` reloads when it changes (see "Learned
aliases" in `docs/voice/fast-path.md`). Earlier versions kept the file beside `iris_intents.py`
in `~/.local/bin`, a `PATH` directory that holds programs: such a file is read while the data
directory has none, its entries are carried over the first time the job adds or forgets one,
and it is never written. Once the new file exists the old one is ignored and can be deleted.

## How it learns

1. `mine` reads each session in `IRIS_DATA_DIR/voice-notes/*.json` (test sessions skipped) and
   gives it an outcome from the relay journal: `local:<intent>`, `repair:<intent>`, `hermes`,
   `dropped`, `skipped` or `unknown`. The first outcome line within 20 s after the session's
   `session (N chars)` line is its outcome. For `hermes` sessions the reply is read from
   Hermes's SQLite (read-only) and flagged `clarified` (a question asking to repeat) or
   `ignored` (`[IGNORE]`).
2. `pairs`: a `wake` or `follow` session that went nowhere (clarified, ignored, dropped or
   unknown) followed within 90 s by the next session when that one ran a local command.
3. `propose`: pairs grouped by (normalised text, intent). Kept: texts of at most 6 words that
   the matcher does not handle yet, for a media or volume intent or the lamp's on and off, with
   only one intent per text. The lamp toggle is never learned: "turn the lamp" is a guess at
   a command with its last word lost.
4. `apply` adds those seen at least `--min-count` times (default 2) to
   `aliases.learned.json` in the data directory, atomically, never twice and never a text the
   matcher or the curated `aliases.json` already handles.

## Usage

```
iris-learn mine --days 7 --out /tmp/rows.jsonl
iris-learn pairs --rows /tmp/rows.jsonl
iris-learn propose --rows /tmp/rows.jsonl
iris-learn apply --rows /tmp/rows.jsonl --min-count 2 --dry-run
iris-learn report --rows /tmp/rows.jsonl
iris-learn forget "scoop the soul"
iris-learn weekly --post
```

`weekly` runs the whole chain in memory (no rows file is kept) and, with `--post`, sends the
report to the owner target with `IRIS_MATRIX_SEND` the way the relay does. `apply --dry-run` prints what it
would add. `forget` removes one entry and exits 1 when there is none.

Paths and tools, each with a flag and an environment variable:

| Flag | Environment | Default |
|---|---|---|
| `--data-dir` | `IRIS_DATA_DIR` | `~/.local/share/iris` (`voice-notes/`, and `aliases.learned.json`, which is written there) |
| `--hermes-state` | `HERMES_STATE` | `~/.hermes/state.db` (opened read-only) |
| `--relay-dir` | `IRIS_RELAY_DIR` | `~/.local/bin` (`iris_intents.py`, and the old place of `aliases.learned.json`, read only) |
| `--journalctl` | `IRIS_JOURNALCTL` | `journalctl` |
| `--matrix-send` | `IRIS_MATRIX_SEND` | `~/.local/bin/iris-matrix-send` |
| `--owner-target` | `IRIS_OWNER_TARGET` | `matrix`: the voice notes room (it must exist); `push` (the Hermes app) or another gateway platform, `<platform>[:<chat_id>]`, is used as is; an invalid value is `matrix` |

## Report and privacy

The report has counts (sessions by origin, share handled locally, share sent to Hermes,
clarifications, ignored, follow chains of three or more), the entries learned this run each
with its `iris-learn forget` command, and training-data readiness (minutes of audio in the
week's wake and follow sessions, and in `corpus/index.jsonl`). It holds no transcript except
the learned phrases. A rows file does hold transcripts and is written mode 0600; a failure is
logged without any.

## Tests

```
python3 -I tools/iris-learn/test_iris_learn.py
```

Uses a temporary data dir, a stub `journalctl`, a temporary SQLite, a copy of the relay's
`iris_intents.py` and a stub Matrix client. Nothing real is read or written.

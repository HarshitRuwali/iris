# Wake-free listening

The wake rule in [Wake detection](wake.md) takes her name when it stands first or last
("Iris, play music", "play music, Iris"). Real speech is looser: "Hey, good morning, Iris,
what's the weather", a name the recogniser wrote as "it is" or "Eris", or a request that only
makes sense with the line before it ("the pasta needs ten minutes ... Iris, remind me of that").
`iris-judge` covers those. It reads what the rule ignored, asks a local model whether the last
utterance was meant for her, and on a yes hands it to the relay as a wake session.

## How it works

1. `iris-listen` writes every decoded utterance to a day directory of `ROOM_DIR`,
   `ROOM_DIR/YYYY-MM-DD/<ms>.wav`, then `<ms>.json` with the text, the rule's `route` and
   `"speaking"` (true when Iris herself was speaking during the capture). The day is the UTC
   date of `heard_ms`.
2. `iris-judge run` polls today's and yesterday's day directories (UTC) every 100 ms, so the poll
   stays cheap as the archive grows. An entry with `"speaking": true` is skipped entirely: it is
   neither a candidate nor context, so her own replies leaking back through the microphone are
   never judged. Of the others, only an utterance with route `ignored` and a text is a
   candidate. Every utterance with a text, whatever its route, is kept as context: the last
   `IRIS_JUDGE_CONTEXT_N` of them inside `IRIS_JUDGE_CONTEXT_S` seconds.
3. The mode (below) decides which candidates go to the model. The model gets the context lines
   with their age and the last utterance, and answers `YES` or `NO`. Anything else counts as no.
4. On a yes that arrives within `IRIS_JUDGE_MAX_AGE_S` of the end of his speech, the judge copies
   the recording into the spool and writes a session json with `"origin": "wake"`,
   `"judged": true` and `"judge_mode"`. The relay treats it as a wake and, because it is
   `judged`, always checks the voice first ([The voiceprint gate](voiceprint-gate.md)); when the
   voiceprint scorer gives no answer, a judged session fails closed (it is dropped, not run).
   Before spooling, the judge looks at its history: when a newer utterance with route `wake`,
   `bare` or `follow` arrived after the candidate, within `IRIS_JUDGE_MAX_AGE_S`, the relay is
   already answering, so the yes is not spooled and the line is logged `superseded`.
5. The relay attaches the room note (the lines before the request) to a judged session only when
   his words point back to earlier talk ("that", "it", "remind me", and the like); a request that
   stands alone does not carry it.
6. The relay appends what became of each judged session to `judge/outcomes.jsonl`.

Candidates are judged one at a time in a worker thread, so the poller never waits for the model.
When more than three candidates are waiting, the oldest is dropped (`shed`).

### Rate cap

`all` mode can send every line of a TV to the shared model server. `IRIS_JUDGE_MAX_PER_MIN`
(default 20) limits the candidates sent in a rolling minute. A candidate beyond it is logged
`shed` and is not sent. A name-like candidate has priority: it may still go while the minute
holds fewer than twice the cap (the hard cap).

## Modes

| Mode | Candidates sent to the model |
|---|---|
| `name` | Only a text with her name or a sound-alike: a word one edit from "iris" (iris, eris, iri, irs, iras), "irish", "friday", or the phrase "it is" (a slow "Iris" is written as "it is"). |
| `all` | Every candidate. |
| `alternate` | `all` on odd local days of the year, `name` on even days, so both get whole days and comparable traffic. This is the default. |
| `off` | Nothing is judged. |

The mode is read for every utterance, so a change needs no restart. Where it comes from, first
match wins: the first word of the file `~/.config/iris/judge-mode`, then the environment variable
`IRIS_JUDGE_MODE`, then `alternate`. A word that is not a mode is skipped.

To turn it off at once: `echo off > ~/.config/iris/judge-mode`. To go back: remove the file, or
write `alternate`, `name` or `all` in it.

## Settings

Set them in `~/.config/iris/env` (the unit reads it). `IRIS_JUDGE_URL` is the model server of the
machine, so it is a [site setting](../site-settings.md).

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_JUDGE_URL` | `http://127.0.0.1:8099/v1/chat/completions` | The OpenAI-style chat completions endpoint. Empty: nothing is sent and every candidate is logged as `error`. |
| `IRIS_JUDGE_MODEL` | `qwen3.8-27b` | The model id. The request sets `enable_thinking` to false and the temperature to 0. |
| `IRIS_JUDGE_MODE` | `alternate` | The mode when `judge-mode` does not set one. |
| `IRIS_JUDGE_CONTEXT_N` | `6` | Most earlier utterances sent as context. |
| `IRIS_JUDGE_CONTEXT_S` | `120` | Seconds back that an earlier utterance still counts as context. |
| `IRIS_JUDGE_TIMEOUT_S` | `4.0` | Seconds the model gets to answer. |
| `IRIS_JUDGE_MAX_AGE_S` | `6.0` | A yes that arrives later than this after the end of his speech is not spooled (`late`). It is also how far after a candidate a `wake`, `bare` or `follow` utterance still supersedes it. |
| `IRIS_JUDGE_MAX_PER_MIN` | `20` | Candidates sent to the model per rolling minute; more are `shed` (name-like ones up to twice this). |
| `IRIS_JUDGE_LOG_DAYS` | `30` | Days of `log.jsonl` and `outcomes.jsonl` that `iris-judge prune` keeps. |
| `IRIS_ROOM_MAX_GB` | `60` | `prune` removes the oldest room days while the room log is larger than this. |
| `IRIS_ROOM_MIN_FREE_GB` | `30` | `prune` also removes them while the filesystem has less than this free. |
| `IRIS_JUDGE_DIR` | `~/.local/share/iris/judge` | Where the log and outcomes are kept. |
| `IRIS_JUDGE_MODE_FILE` | `~/.config/iris/judge-mode` | The mode file. |
| `ROOM_DIR`, `SPOOL_DIR` | as `iris-listen.service` | The room log and the spool; the unit sets both. |

A numeric setting that is not a number above zero (`IRIS_JUDGE_CONTEXT_N` may be 0) is replaced
by its default, with a line in the journal.

## Files

All under `~/.local/share/iris/judge/` (mode 0700).

| File | Written by | Holds |
|---|---|---|
| `log.jsonl` | `iris-judge` | One line per candidate: `heard_ms`, `mode`, `sent`, `verdict` (`yes`, `no`, `late`, `error`, `unparsed`, `shed`, `superseded`, `skipped`), `latency_s`, `words`, `name_like`, `spooled`, and the `text` for a candidate that was sent to the model (not for `skipped` or rate-capped `shed` ones). The text stays on this machine only. Trimmed to `IRIS_JUDGE_LOG_DAYS` days. |
| `outcomes.jsonl` | the relay | `{"heard_ms", "mode", "outcome", "at"}` per judged session; `outcome` is `voiceprint-dropped`, `ignored` or `handled`. Trimmed like the log. |
| `report.md` | `iris-judge-report.service` | The daily report, with no transcripts. |

The journal line of `iris-judge.service` for each candidate that was sent has the mode, verdict,
latency and word count, and never the text.

`late` is a yes that came after `IRIS_JUDGE_MAX_AGE_S`, or a candidate that had already waited
that long before it was sent. `skipped` is a candidate the mode did not send. `shed` is a candidate over the rate cap or
pushed out of the queue. `superseded` is a yes that the relay no longer needed (see step 4).

## Retention

The owner keeps all room audio for training, so nothing is deleted by age. The room log is only
trimmed for disk safety: `iris-judge prune` deletes the oldest whole day directories of
`ROOM_DIR`, one at a time, while the room log is larger than `IRIS_ROOM_MAX_GB` (default 60) or
the filesystem has less than `IRIS_ROOM_MIN_FREE_GB` (default 30) free. It never deletes
today's directory (UTC), and it prints which days it removed with file counts and sizes, never
transcripts. It then trims `log.jsonl` and `outcomes.jsonl` to the last `IRIS_JUDGE_LOG_DAYS`
(default 30) days, rewriting each file atomically. `iris-judge-report.service` runs it every day
before the report, so a failed prune does not stop the report.

The nightly labeller (`tools/room-label/README.md`) reads the same day directories and skips
`speaking` clips.

## Report

```
iris-judge report --days 14 --out report.md
```

`iris-judge-report.timer` runs it every day at 23:55 local time (after `iris-judge prune`, see
Retention) and writes `~/.local/share/iris/judge/report.md`. Per local day and mode it counts
candidates, sent, yes, spooled, late, errors, shed and superseded, gives the p50 and p95 model latency, and joins the spooled ones
to the relay's outcomes on `heard_ms` (`no outcome yet` is a spooled session the relay has not
reported on). A second table totals each mode. Without `--out` it prints to the terminal.

## Benchmark

`services/iris-judge/judge-cases.jsonl` holds invented cases (`context`, `text`, `for_iris`,
`note`); `install.sh judge` copies it to `~/.local/share/iris/judge-cases.jsonl`, which `bench`
uses unless `--cases` names another file. To score the prompt and the model, from any directory:

```
iris-judge bench --modes name,all --rule ~/.local/bin/iris-listen
```

It applies each mode's filter, asks the model, and prints a markdown table: true positives, false
positives, false negatives, precision, recall, p50 and p95 latency and the number of model calls.
`--rule` adds a row for today's wake rule (`iris-listen --match`) as a baseline; `--repeat N`
runs every case N times; `--show-errors` lists the cases that were wrong. Run it again after any
change to the prompt or the model.

## Limits

- Every judged request waits for the model: about 0.6 s on an idle GPU, longer when the model
  server is busy. A request the rule takes is not slowed.
- When the model server is down, the judge logs the candidates as `error` and backs off for 30 s
  after a connection error. Nothing is spooled, so only what the rule takes wakes her.
- A mention is not a request. The model is told that talk about her, TV, lyrics and talk to
  another person are not for her, and to answer no when unsure; it is not perfect, so every judged
  session is voiceprint-checked by the relay, and a voice that is not his is dropped.
- The model sees text only, not who spoke.
- Where the judge is installed: `deploy/voice/install.sh judge` (the units are installed, never
  enabled).

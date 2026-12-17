---
name: iris-setup-learning
description: Sets up the weekly job (`iris-learn`) that learns which misheard whole utterances meant which local command and sends a plain-text report to the owner target (Matrix by default). Use when the person wants Iris to get better at commands the speech recogniser keeps mishearing, or as one optional part of setting the whole project up.
---
# Set up weekly learning of misheard commands

`iris-learn` reads the week's voice sessions and the voice relay's journal, finds the cases where a wake or follow-up utterance went nowhere (Hermes asked to repeat it, it ended in `[IGNORE]`, or it was dropped) and the next session within 90 seconds ran a local command, and adds the short, recurring ones to a file of learned aliases. Example from the repo: "Scoop the soul." heard for "skip the song". The relay reloads that file by itself. It then sends a plain-text report to the owner target: the owner channel, `IRIS_OWNER_TARGET`, set during setup in `iris-setup-site`: the voice notes room (else the home room) by default, the Hermes Mobile app with `push`, or another platform; the Matrix home room is the fallback when that channel cannot send. When this is done `iris-learn.timer` runs the job every Friday at 22:00 local time. It is optional. It needs the relay installed and used for a while (it learns from `voice-notes/` and the relay journal, so a new install has nothing to learn from for the first week), `iris_intents.py` installed beside the commands (the relay component does that), and, for the report, `iris-matrix-send` (`iris-setup-hermes`) and, for a channel's fallback, the Matrix home room (`iris-setup-matrix`); the voice notes room id file is needed only when the target is `matrix`.

Follow the ground rules in `skills/iris-setup/RULES.md`.

In commands below, `<checkout>` is the directory of this repository's checkout (the one that holds `deploy/voice/install.sh`); `<name>`-style words in angle brackets are values to fill in.

Privacy: nothing leaves the machine except the report, which goes to the owner target through `iris-matrix-send`, the same client the relay uses. The report holds counts, the entries learned in that run (each with its `iris-learn forget` command) and the minutes of training audio; it holds no transcript except the learned phrases themselves.

## Ask the person

Nothing is needed from them to install it. Do ask for their yes to two things, because the job changes how Iris understands them without asking each time:

1. That the weekly run may add learned phrases by itself (the repo documents no "report only" mode of `weekly`: a run applies what it finds and then reports; `--post` only controls the posting). The safeguards are in the code: only texts of at most 6 words that the matcher does not handle yet, only for media and volume commands and the lamp's on and off, only when seen at least 2 times, never the lamp toggle, and each is listed in the report with the command that removes it.
2. That the report goes to the owner target: the owner channel they chose in `iris-setup-site` (the voice notes room, else the home room, by default), with the Matrix home room as the fallback when another channel cannot send.

## Needs root

Nothing. Everything is a user unit and a file under the person's home.

## Check first

```bash
cd <checkout>
deploy/voice/install.sh --check learn; echo "exit $?"
ls -l ~/.local/bin/iris-learn ~/.local/bin/iris_intents.py ~/.local/bin/iris-matrix-send
ls -l ~/.local/share/iris/voice-notes-room
systemctl --user is-enabled iris-learn.timer; systemctl --user list-timers 'iris-learn*' --no-pager
ls -l ~/.local/share/iris/aliases.learned.json
```
- `--check learn` prints `same`, `differs` or `missing` for `iris-learn` and the two units; exit 0 means all current.
- `iris_intents.py` missing means the relay component is not installed (the job stops with `no iris_intents.py in <dir>`). `iris-matrix-send` missing means the report cannot be sent (`post failed (...)`); `voice-notes-room` missing matters only with the target `matrix` (the default, `IRIS_OWNER_TARGET=matrix` or `--owner-target matrix`) (`no voice notes room (...)`; with another channel the job does not read it). Finish the Matrix setup first, or install the job without enabling the timer and say so.
- `enabled` means the timer is on; `list-timers` shows its next run (a Friday, 22:00 local time).
- `aliases.learned.json` present means something was already learned. Count the entries without printing them:
  ```bash
  python3 -c 'import json,os; print(len(json.load(open(os.path.expanduser("~/.local/share/iris/aliases.learned.json")))["learned"]))'
  ```
  (An older install may have the file beside `iris_intents.py` in `~/.local/bin`: it is read while the data directory has none and carried over the first time the job adds or forgets an entry; it can be deleted afterwards.)

## Steps

1. Install the command and the two units (installed, never enabled):
   ```bash
   cd <checkout>
   deploy/voice/install.sh --dry-run learn
   deploy/voice/install.sh learn
   ```
   The dry run writes nothing: it prints `+ install ...` (or `unchanged`) for `~/.local/bin/iris-learn` (from `tools/iris-learn/iris_learn.py`, mode 0755), `~/.config/systemd/user/iris-learn.service` and `~/.config/systemd/user/iris-learn.timer`, then `+ systemctl --user daemon-reload` when a unit would change; the real run does it. It never overwrites `aliases.learned.json`, so an upgrade keeps what was learned. A real run needs a clean checkout of `master` (rules). Good result: exit 0 and `--check learn` says `same` for all three.

2. Check the command runs and its tests pass (they use a temporary data directory, a stub `journalctl`, a temporary SQLite, a copy of the relay's `iris_intents.py` and a stub Matrix client; nothing real is read or written):
   ```bash
   iris-learn --help
   python3 -I tools/iris-learn/test_iris_learn.py
   ```
   Good result: the usage lists `mine,pairs,propose,apply,report,forget,weekly`, and the test prints `ok: iris-learn mine, pairs, propose, apply, forget, report and weekly`.

3. A dry run by hand, looking at what the job finds before the timer is on. There is no dry-run flag on `weekly` (it applies), so run the chain step by step; `apply --dry-run` writes nothing. The rows file holds transcripts of the person's sessions, so keep it in a private directory and delete it afterwards:
   ```bash
   umask 077
   d="$(mktemp -d "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/iris-learn.XXXXXX")"
   iris-learn mine --days 7 --out "$d/rows.jsonl"
   iris-learn propose --rows "$d/rows.jsonl"
   iris-learn apply --rows "$d/rows.jsonl" --min-count 2 --dry-run
   iris-learn report --rows "$d/rows.jsonl"
   rm -rf "$d"
   ```
   `mine` writes one JSON row per session (mode 0600) and logs `N sessions` on standard error. `propose` prints the proposals as JSON lines (empty on a new install). `apply --dry-run` prints `would add: "<heard>" -> "<to>" (seen N times)` lines and `N entries, would add above`, and writes nothing. `report` prints the report that would be posted (counts, no entries applied) and posts nothing. Read the output yourself; tell the person the counts, and show the learned phrases only if they ask (they are their own words).
   On a machine with no sessions yet, `0 sessions` and no proposals is the right answer: report it as "nothing to learn from yet" and go on.
   The defaults are the data directory `~/.local/share/iris` (`--data-dir`, env `IRIS_DATA_DIR`), Hermes's database `~/.hermes/state.db` (`--hermes-state`, env `HERMES_STATE`, opened read-only), the commands directory `~/.local/bin` (`--relay-dir`, env `IRIS_RELAY_DIR`), `journalctl` (`--journalctl`, env `IRIS_JOURNALCTL`) and `~/.local/bin/iris-matrix-send` (`--matrix-send`, env `IRIS_MATRIX_SEND`). The service loads `~/.config/iris/env`, so `IRIS_DATA_DIR` set there moves the job's data directory with the relay's; a command run by hand does not read that file.

4. Enable the timer, after the person's yes. The timer is `OnCalendar=Fri *-*-* 22:00:00`, `Persistent=false`, in the machine's local time:
   ```bash
   systemctl --user enable --now iris-learn.timer
   systemctl --user list-timers 'iris-learn*' --no-pager
   ```
   Good result: `list-timers` shows the next Friday 22:00. If the person later changes the time (or a drop-in for a time zone, see `deploy/fleet/hermes-autoupdate/README.md`, which `docs/site-settings.md` points to), run only `systemctl --user daemon-reload`; never restart the timer (`skills/iris-setup/RULES.md`: a restart can run it at once).
   To run the job once now instead of waiting (only with the person's yes: it applies entries and posts the report):
   ```bash
   systemctl --user start iris-learn.service
   journalctl --user -u iris-learn.service -n 20 --no-pager
   ```
   The service is a one-shot that runs `iris-learn weekly --post`. A failure exits 1 with `iris-learn: failed: <reason>` in the journal (`no voice notes room (...)`, `post failed (...)`, `no iris_intents.py in ...`, `journal unavailable (...)`, `aliases.learned.json is unreadable (...)`, `aliases.learned.json has no learned list`). Entries are applied before the report is posted, so a failed post still leaves the learned entries in place.

## Verify

```bash
cd <checkout>
deploy/voice/install.sh --check learn; echo "exit $?"
python3 -I tools/iris-learn/test_iris_learn.py
systemctl --user is-enabled iris-learn.timer
systemctl --user list-timers 'iris-learn*' --no-pager
```
- `--check` exits 0, the test prints `ok: ...`, the timer is `enabled` and lists a next Friday 22:00 run.
- The dry run of step 3 completed with no error line (a `failed:` line on standard error is the job's way of saying what is missing).
- If the person agreed to a manual run: the journal of `iris-learn.service` shows no `failed:` line and the report appeared on the owner channel, or in the Matrix home room if it fell back (ask the person to look; you cannot read the room from here unless the Matrix side gives you a reader).
Done means: the command is installed and tested, the dry run ran cleanly, the timer is enabled (or the person declined it, reported as such), and the person knows where learned entries live and how to remove one.

## Tell the person

- What it does and when: every Friday at 22:00 (local time) it reads the week's sessions, adds the recurring misheard commands it is sure about, and sends a report to the owner target (the owner channel) with the counts (sessions by origin, share handled locally, share sent to Hermes, clarifications, ignored, follow chains of three or more), each phrase learned that week with its removal command, and training-audio readiness (minutes of wake and follow audio this week, minutes in the speech corpus).
- That nothing leaves the machine except that text report.
- That on a new install it will find nothing for the first week or so.
- Where the learned entries live: `aliases.learned.json` in the data directory (`~/.local/share/iris/aliases.learned.json` unless `IRIS_DATA_DIR` moves it), a JSON file of `heard`, `to`, `while_playing`, `count` and `added`. The relay reloads it when it changes, with no restart. `install.sh` never writes or overwrites it. To remove an entry: `iris-learn forget "<heard phrase>"` (prints `removed`, or `no such entry` and exits 1).
- What was skipped (timer not enabled, Matrix side missing, no sessions yet), and what to do about it.
- That model fine-tuning is a separate, manual thing: the report only says whether enough training audio exists (this skill does not set it up).

## When it goes wrong

- `iris-learn: failed: no iris_intents.py in <dir>`: the relay component is not installed (or `IRIS_RELAY_DIR` is wrong). `deploy/voice/install.sh relay`.
- `iris-learn: failed: no voice notes room (FileNotFoundError)`: only with the target `matrix` (the default, `IRIS_OWNER_TARGET=matrix` or `--owner-target matrix`): `~/.local/share/iris/voice-notes-room` does not exist, the Matrix room is not set up (`iris-setup-matrix`, step 4). With another channel this error cannot occur; a send that cannot go out falls back to the Matrix home room inside the outbox.
- `iris-learn: failed: post failed (exit N)` or `(FileNotFoundError)`: `iris-matrix-send` is missing or failing (the `hermes-plugins` component installs it; `IRIS_MATRIX_SEND` points elsewhere). Do not send with `hermes send`: it forks the gateway's encrypted device; use `iris-matrix-send` only.
- `0 sessions` although the relay has been used: there is no `voice-notes/*.json` in the window in the data directory the job reads (a hand run does not read `~/.config/iris/env`, so an `IRIS_DATA_DIR` set there is not seen: pass `--data-dir`). Sessions come only from those files.
- `iris-learn: failed: journal unavailable (exit N)`: `journalctl --user -u iris-voice-relay` failed for the person's user (the job reads the relay journal for each session's outcome). Check `journalctl --user -u iris-voice-relay -n 5 --no-pager`; a journal with no outcome lines does not fail, it gives the outcome `unknown`.
- `iris-learn: failed: aliases.learned.json is unreadable (...)` or `has no learned list`: the file of learned entries is damaged. Keep a copy, show the person, and do not overwrite it without their yes.
- Sessions found, no proposals: normal until a misheard command repeats at least twice, is at most 6 words, is for a media or volume intent or the lamp's on and off, and has one intent only. The lamp toggle ("turn the lamp") is never learned.
- A learned phrase is wrong (it fires a command it should not): `iris-learn forget "<heard>"`. Entries with `while_playing: true` apply only while music plays; others only to `wake` and `follow` sessions.
- The timer fired at a surprising time or twice: someone restarted it after changing its time (the ground rules forbid that). After any change to when it fires run `systemctl --user daemon-reload` only.
- The relay does not use a new entry: the relay reloads the file when its mtime or size changes; check the file is in the data directory the relay uses (`~/.local/share/iris` unless `IRIS_DATA_DIR`), and that the entry's `to` is a phrase the matcher resolves (an entry whose `to` matches nothing is skipped).

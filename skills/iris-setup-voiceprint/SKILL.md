---
name: iris-setup-voiceprint
description: Sets up the voiceprint gate (the scorer that lets the voice relay drop wakes and follow-ups that are not the owner's voice) and, optionally, the speech collector that keeps only the owner's own speech for later training. Use when a room has a TV, music or other voices that wake Iris by mistake, or when the person wants their own speech kept for training.
---
# Set up the voiceprint gate and the speech collector

Two optional parts that share one program (`iris-corpus`, built from `services/iris-listen`) and one voiceprint (a mean speaker embedding of the person's own voice):

- The gate: `iris-voiceprint.service` scores a recording on request. The voice relay asks it, before anything runs, whether a wake or follow-up was the owner's voice. In a busy room (a TV talking), on a sound-alike wake, or on a wake by name that stands first or last in the sentence, a request that scores below `IRIS_VOICEPRINT_MIN` (0.12) is dropped: nothing runs, nothing is said or posted.
- The collector: `iris-corpus.service` listens to the microphone beside `iris-listen` and writes to disk only stretches of speech that match the voiceprint (score above 0.55), as training audio for the speech recogniser. Nothing else is written, and no transcript is made.

It is worth having when a TV or other people in the room wake Iris or take the follow-up window. In a silent flat with one person it gives little. Without the scorer running the relay lets every request through (no answer from the scorer means "let it through"), so the gate is harmless to leave off. It runs after the core: the listener, the speech server and the relay working (`iris-setup-voice`), the microphone and the speaker in `~/.config/iris/env` (`SRC` and `IRIS_SINK`, `iris-setup-site`), a Rust toolchain for the build (the same as the listener), and a working microphone.

Follow the ground rules in `skills/iris-setup/RULES.md`.

In commands below, `<checkout>` is the directory of this repository's checkout (the one that holds `deploy/voice/install.sh`); `<name>`-style words in angle brackets are values to fill in.

Read before starting, because it decides whether this skill can be finished here: the repo ships the scorer, the units and a recording helper, but it does not ship (a) the cohort mean file `cohort-mean.txt` that both the scorer and the collector need, or (b) a command that builds the voiceprint from recordings. The docs describe how the first owner's voiceprint was made (`docs/voice/corpus-and-eval.md`, "Speech corpus") but give no command for either. Step 4 checks for the cohort mean before anything is recorded: without it this skill stops there, and the gate and the collector stay off. Say this to the person when you offer the part, so nobody records nine minutes for nothing. Do not invent a substitute silently.

## Ask the person

1. The cohort mean file, if the person has one or can get one from whoever published this repo (see step 4). Not secret, but it is part of the calibration. Without it this part stops at step 4: then ask nothing else of this skill.
2. Whether they want the gate, the collector, both or neither, after you say what each does and the limit above. The gate needs the voiceprint; the collector needs the voiceprint too, and also keeps audio of the person's voice on disk (30 days, at most 5 GB; "Tell the person" has the privacy facts).
3. Their voice, in one session of about 9 minutes (8.4 minutes of recording plus the spoken instructions): the helper `record-wake-session.py --free` speaks instructions through Iris's voice, beeps, and records four takes: "Iris" for 120 s, "Hey Iris" for 60 s, "Iris" while walking about for 90 s, and 180 s of normal talk (reading something aloud, describing their day, anything, without saying "Iris"). Only the last take (the talk) is used for the voiceprint. The person must be alone, with the TV, music and any call off, and must be the only voice in the room for the whole session: enrolment audio must be known to be theirs alone (the docs record that adding mixed clips made the voiceprint worse). The person's part here is speaking, with the microphone unmuted by them (you never unmute it; if it is muted, say so and wait).
4. Their yes to the recordings staying on this machine only (directories mode 0700, files 0600), never in a repo, a note app or a hosted service.
5. Optional: a few minutes with the TV on and nobody talking, for the impostor check in step 6 (the room's TV talking is what the gate is for).

Nothing in this skill needs a password or a key.

## Needs root

Nothing. The installs are under the person's home, the units are user units, and the recorder uses the person's own PipeWire session.

## Check first

```bash
cd <checkout>   # the repo root, where deploy/voice/install.sh is
deploy/voice/install.sh --check corpus; echo "exit $?"
```
Prints `same`, `differs`, `missing` or `unbuilt` per file (the binary and the two units) and exits 1 unless all are `same`. Anything but `same` means step 1.

```bash
deploy/voice/fetch-models.sh --list | grep -E '^(speaker|vad) '
```
Shows `installed` or `missing` for the speaker model and the voice activity model (the collector needs `vad`, the scorer only `speaker`).

```bash
ls ~/.local/share/iris/voiceprint/enroll-free/*.wav 2>/dev/null | wc -l
test -s ~/.local/share/iris/voiceprint/cohort-mean.txt && echo "cohort mean present" || echo "cohort mean MISSING"
```
A count above 0 and a present cohort mean mean the voiceprint exists: skip steps 4 to 6 unless the person wants to enrol again (replacing the voiceprint changes who the gate accepts: ask first, and keep the old folder renamed, not deleted).

```bash
systemctl --user is-enabled iris-voiceprint.service iris-corpus.service
systemctl --user is-active iris-voiceprint.service iris-corpus.service
ls -l "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/iris-voiceprint.sock"
grep -n '^IRIS_VOICEPRINT' ~/.config/iris/env
```
`enabled` and `active` show what is already on. The socket is `srw-------` while the scorer runs. The grep shows gate settings already set (no output means all defaults).

## Steps

1. Install the binary and the two units. The build is the `iris-listen` package; if the listener was built from this checkout, cargo reuses it. It is the heaviest step: it shares the CPU with the voice loop, so run it once and do not repeat it.
   ```bash
   cd <checkout>
   deploy/voice/install.sh --dry-run corpus
   deploy/voice/install.sh corpus
   ```
   The dry run prints `cargo build --release -p iris-listen`, then installs `~/.local/bin/iris-corpus`, `~/.config/systemd/user/iris-corpus.service` and `~/.config/systemd/user/iris-voiceprint.service`, then `systemctl --user daemon-reload`. Nothing is enabled. A real run needs a clean checkout of `master` (rules). Good result: exit 0 and `deploy/voice/install.sh --check corpus` prints `same` for all three.

2. Get the speaker model (24 MB, sha256 checked against `deploy/voice/models.tsv`; it is not in the default `voice` set):
   ```bash
   deploy/voice/fetch-models.sh --dry-run speaker
   deploy/voice/fetch-models.sh speaker
   ```
   Good result: `present    speaker (...nemo_en_speakerverification_speakernet.onnx)` or `installed  speaker (...)`. The collector also needs `silero_vad.onnx`: `ls ~/.local/share/iris/models/silero_vad.onnx`; if missing, `deploy/voice/fetch-models.sh vad`. A download that fails its sha256 is deleted and the script exits 1 (see "When it goes wrong"). The model directory is `$M`, or `--dir DIR`; the units read `~/.local/share/iris/models`.

3. Make the private folders:
   ```bash
   install -d -m 0700 ~/.local/share/iris/voiceprint ~/.local/share/iris/voiceprint/enroll-free
   ```
   Both units set `ENROLL_DIR=~/.local/share/iris/voiceprint/enroll-free` and `COHORT_MEAN=~/.local/share/iris/voiceprint/cohort-mean.txt` themselves. `iris-corpus.service` also loads `~/.config/iris/env` (`EnvironmentFile=`), which is where its microphone `SRC` comes from, the same line the listener uses; `iris-voiceprint.service` loads no settings file (it opens no device). Leave the unit paths as they are: the steps below use them.

4. The cohort mean. `COHORT_MEAN` is a text file with one number per line, as many numbers as the speaker model's embedding has (the program stops with `COHORT_MEAN has N numbers, the model gives M` otherwise). Per `docs/voice/corpus-and-eval.md` it is "the mean embedding of LibriSpeech and room captures": every embedding is L2-normalised, the cohort mean is subtracted, and the result is normalised again, so the score measures what is particular to a voice. The gate's numbers (0.12 for the gate, 0.55 for the collector) were calibrated with that centring.
   - The repo has no script that makes this file and no `iris-corpus` mode that prints embeddings (`--score` prints only scores). Check once more that nothing was added: `grep -rIl 'cohort' tools deploy services docs`.
   - If the person was given the file, install it: `install -m 0600 <their file> ~/.local/share/iris/voiceprint/cohort-mean.txt`. It must be the one made for this model.
   - If there is none, stop here, before anything is recorded: leave the gate and the collector off, say exactly this in the report ("the voiceprint needs cohort-mean.txt, which this repo does not provide a way to make"), and give the person the rest of the setup done so far. Do not write a file of zeros or of invented numbers. (A file of zeros would run, since centring then changes nothing, but every score would be higher than the calibrated numbers assume; that is unverified and not a supported setup.)

5. Enrol: record the person, then build the voiceprint folder. **Not a documented procedure of this repo:** the recorder is the repo's own (`deploy/voice/record-wake-session.py --free`), but the repo has no enrolment command; the folder layout and the use of the talk take follow `docs/voice/corpus-and-eval.md` ("Speech corpus" and "What was learnt on the way"). The recording itself was not run while this skill was written (it records audio); the plan and the clip names were checked with `--dry-run` and in the script's code.
   The recorder needs the speech server (`iris-tts`) running to speak its instructions, the microphone unmuted, and it stops `iris-listen` for the session and starts it again at the end (a stop and a start nine minutes apart; do not restart the listener by hand around it). Check:
   ```bash
   systemctl --user is-active iris-tts.service iris-listen.service
   grep -c -E '^(SRC|IRIS_SINK)=' ~/.config/iris/env
   ```
   Both `active`, and `2`. Check the microphone is not muted with `wpctl get-volume <source id>` (the id from `iris-setup-machine` step 6): the line must not end in `[MUTED]` (if it does, ask the person to unmute; never do it yourself). The recorder reads `SRC` (the microphone) and `IRIS_SINK` (the speaker) from its environment with the same meaning as the units (unset means the default device); a command run by hand does not read `~/.config/iris/env`, so the step below loads the file into the shell and passes both on.
   See the plan (records nothing):
   ```bash
   python3 -I deploy/voice/record-wake-session.py --free --dry-run
   ```
   It prints `4 free takes, about 8.4 min in all` and the four takes. Tell the person what is about to happen and wait for their go. Then record as a transient unit so it outlives your shell (absolute script path; a transient user unit does not start in your current directory):
   ```bash
   ( set -a; . ~/.config/iris/env; set +a
     systemd-run --user --unit iris-enroll-session -p UMask=0077 -p KillMode=mixed \
       --setenv=SRC="$SRC" --setenv=IRIS_SINK="$IRIS_SINK" \
       python3 -I "$PWD/deploy/voice/record-wake-session.py" --free --condition enroll )
   ```
   Follow it with `systemctl --user is-active iris-enroll-session` and `journalctl --user -u iris-enroll-session -n 20 --no-pager`. The person follows Iris's spoken instructions. When it ends, the last line names the session folder: `4 takes, N clips (unchecked: review before training), S s recorded: ~/.local/share/iris/wake-sessions/<UTC stamp>-enroll`. The folder is mode 0700 and holds `session.wav`, `takes/*.wav`, `clips/*.wav` and `labels.csv`.
   Now build the voiceprint from the talk take only. Its clips are the ones whose labels are `negative` (names like `NNN-negative-desk+enroll-normal-talk.wav`); the "Iris" clips are not used, because a voiceprint made from name clips alone matched the owner's wake calls but not ordinary sentences (`docs/voice/corpus-and-eval.md`, "What was learnt on the way"). Hold back half of them to test against (the repo's own check was to build from half the stretches and score the other half):
   ```bash
   s="$(ls -dt ~/.local/share/iris/wake-sessions/*-enroll | head -1)"
   install -d -m 0700 ~/.local/share/iris/voiceprint/heldout
   n=0
   for f in "$s"/clips/*-negative-*.wav; do
     n=$((n+1))
     if [ $((n % 2)) -eq 1 ]; then d=enroll-free; else d=heldout; fi
     install -m 0600 "$f" ~/.local/share/iris/voiceprint/$d/
   done
   ls ~/.local/share/iris/voiceprint/enroll-free | wc -l; ls ~/.local/share/iris/voiceprint/heldout | wc -l
   ```
   The clips are cut at pauses and are not checked; if the person coughed, someone else spoke, or the TV ran, take the session again. The reference enrolment in the docs was 31 stretches and 145 s of speech from a 3-minute talk; a count far below that means the take was too quiet or too short.

6. Check the voiceprint on the held-out clips, and (optionally) on the TV:
   ```bash
   M=~/.local/share/iris/models
   ENROLL_DIR=~/.local/share/iris/voiceprint/enroll-free COHORT_MEAN=~/.local/share/iris/voiceprint/cohort-mean.txt \
     iris-corpus --score "$M/nemo_en_speakerverification_speakernet.onnx" ~/.local/share/iris/voiceprint/heldout/*.wav
   ```
   It prints `READY enroll_clips=N dim=D`, then one `<score> <file>` line per clip (`none` for a clip too short to embed). The owner's own held-out stretches scored 0.56 to 0.86 (docs); scores mostly above 0.55 are a good result, scores near 0 mean the voiceprint, the cohort mean or the clips are wrong. A different person, microphone and room will differ from the owner's numbers, so treat 0.55 and 0.12 as starting points and say what the person's numbers were.
   If the person agreed to the TV check: with the TV on and nobody talking, record a minute (960000 samples at 16 kHz) and score it; the owner's TV-only stretches scored at most 0.10 and the TV sessions that woke Iris at most 0.06:
   ```bash
   ( set -a; . ~/.config/iris/env; set +a
     umask 077; pw-record ${SRC:+--target "$SRC"} --rate 16000 --channels 1 --format s16 -n 960000 ~/.local/share/iris/voiceprint/tv-check.wav )
   ```
   then `iris-corpus --score ... ~/.local/share/iris/voiceprint/tv-check.wav` as above. That recording is one whole file, not the 1.5 s and longer stretches the docs scored; compare with care. It was not run while this skill was written. A speakerphone that hangs on a quick open and close is in use by the listener at the same time: if `MIC SILENT` appears in the listener journal afterwards, see `iris-setup-voice`, "When it goes wrong".
   Good result: held-out clips well above the TV's score. If the held-out numbers are good, add the held-out clips to the voiceprint as well: `mv ~/.local/share/iris/voiceprint/heldout/*.wav ~/.local/share/iris/voiceprint/enroll-free/`. (The docs do not say whether the owner did this; more of the person's own clean speech is the documented direction, "enrollment must be audio known to be his alone".)

7. Enable the scorer (the gate). The unit retries every 5 s if it cannot start, so enable it only after steps 3 to 5:
   ```bash
   systemctl --user enable --now iris-voiceprint.service
   sleep 3
   journalctl --user -u iris-voiceprint.service -n 10 --no-pager
   ```
   Good result: a line `READY enroll_clips=N dim=D` and `SERVING /run/user/<uid>/iris-voiceprint.sock`. Bad: see "When it goes wrong". Ask the scorer for a score once, with a clip under `~/.local/share/iris` (the scorer reads only absolute `.wav` paths under `VOICEPRINT_ROOT`, default `~/.local/share/iris`):
   ```bash
   python3 -c 'import glob,os,socket; clip=sorted(glob.glob(os.path.expanduser("~/.local/share/iris/voiceprint/enroll-free/*.wav")))[0]; p=os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d"%os.getuid(),"iris-voiceprint.sock"); s=socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(p); s.sendall((clip+"\n").encode()); print(s.recv(100).decode().strip())'
   ```
   Good result: one line with a score such as `0.812`. `none` means the clip is too short to embed; `error <reason>` names the problem.
   The relay needs no restart for the default settings: it looks for the socket each time (`IRIS_VOICEPRINT_SOCKET`, default `$XDG_RUNTIME_DIR/iris-voiceprint.sock`), and from now on it judges the cases listed in `docs/voice/voiceprint-gate.md`.

8. Gate settings (optional; the defaults are right to start with). These are read by the voice relay, so they go in `~/.config/iris/env` (the relay's unit has `EnvironmentFile=-%h/.config/iris/env`), set with the helper `iris_env_set` from `iris-setup-site` (section "The helper"), for example `iris_env_set IRIS_VOICEPRINT_MIN 0.10`:
   | Setting | Default | Meaning |
   |---|---|---|
   | `IRIS_VOICEPRINT_SOCKET` | `$XDG_RUNTIME_DIR/iris-voiceprint.sock` | The scorer's socket; `off` turns the gate off. |
   | `IRIS_VOICEPRINT_MIN` | `0.12` | A judged session scoring below this is dropped. A value that is no number gets the default. While presence says away the relay uses at least 0.30 instead. |
   | `IRIS_VOICEPRINT_BUSY` | `3` | A wake's `busy` count (utterances without a wake phrase in the 15 s before it) from which the room counts as busy. |
   | `IRIS_VOICEPRINT_HOLD_S` | `600` | Seconds the room stays busy after a busy wake or a request dropped for `busy` or `weak`. |
   | `IRIS_OWNER_ONLY` | `away` | `1`: the relay answers only the owner's voice, always (another voice may still run lamp, music, volume, timer and stop commands). `0`: any voice. `away`, or unset: only the owner's voice while presence says away. |
   | `IRIS_VOICEPRINT_NAME` | unset (on) | `0` turns off only the name rule (a wake by name standing first or last is judged in any room). |

   These names are listed in `docs/voice/config/iris-voice-relay.md`; the relay needs one restart after the last change (`systemctl --user restart iris-voice-relay.service`), once, after everything is changed. Do not edit them if the defaults work.
   The collector's own settings are `CORPUS_THRESHOLD` (default 0.55), `CORPUS_MIN_S` (1.5), `CORPUS_KEEP_DAYS` (30), `CORPUS_MAX_GB` (5) and `CORPUS_PAUSE_FILE` (default `~/.config/iris/corpus-paused`), from the header of `services/iris-listen/src/bin/iris-corpus.rs`; the unit loads `~/.config/iris/env`, so a changed value goes there too (with the same helper), followed by one restart of `iris-corpus`. Leave `CORPUS_DIR`, `ENROLL_DIR` and `COHORT_MEAN` as the unit sets them.

9. The collector (only if the person said yes to it). It records the microphone named by `SRC` in `~/.config/iris/env` (the line `iris-setup-site` wrote for the listener), so it needs no setting of its own:
   ```bash
   grep -c '^SRC=' ~/.config/iris/env
   systemctl --user enable --now iris-corpus.service
   sleep 3
   journalctl --user -u iris-corpus.service -n 10 --no-pager
   ```
   Good result: `READY enroll_clips=N dim=D`, then `LISTENING threshold=0.55 min_s=1.5 pause_file=...`; an `HOUR kept=... kept_s=... other=... short=... paused=... full=... hist=[...]` line follows every hour (counts only, and a histogram of scores in tenths for tuning). Clips appear in `~/.local/share/iris/corpus/clips/` (mode 0700 folder, files 0600) once the person talks. To pause it without stopping the unit: `touch ~/.config/iris/corpus-paused`; remove the file to resume. The unit restarts slowly on failure (30 s) because the microphone firmware of some speakerphones hangs on rapid reopen.

## Verify

```bash
cd <checkout>
deploy/voice/install.sh --check corpus; echo "exit $?"
systemctl --user is-active iris-voiceprint.service
journalctl --user -u iris-voiceprint.service -n 5 --no-pager | grep -E 'READY|SERVING'
ls -l "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/iris-voiceprint.sock"
ls -ld ~/.local/share/iris/voiceprint ~/.local/share/iris/voiceprint/enroll-free
find ~/.local/share/iris/voiceprint ~/.local/share/iris/wake-sessions \( -perm /077 \) -print | head
```
- `--check` exits 0; the scorer is `active` and logs `READY` and `SERVING`; the socket is `srw-------`.
- The folders are `drwx------`. The last command lists anything readable by group or others: it must print nothing (fix with `chmod -R go-rwx` on what it lists, which are the person's own recordings).
- The scorer answered a score in step 7 and the held-out clips scored as described in step 6.
- If the collector was enabled: `systemctl --user is-active iris-corpus.service` is `active` and its journal shows `LISTENING`.
- Reading the relay's journal after a real wake in a busy room shows the gate's line: `voiceprint: wake score ... his voice` or `... dropped, not his voice reason=busy` (`journalctl --user -u iris-voice-relay.service -n 50 --no-pager | grep voiceprint`). The phone endpoint is never judged, and neither is an `armed` or `heard` session.
Done means: the scorer runs and returns a score for the person's own clip, the recordings and the voiceprint are private, and the person has been told what the gate will and will not do. The gate itself drops real TV wakes only when a busy room happens; you cannot prove that without a TV, so say it was not exercised if it was not.

## Tell the person

- What works: the scorer is running and the gate is active (or not enabled, and why); which cases it judges (a busy room, a sound-alike wake, a wake by name standing first or last), the threshold, and what it does with a request it drops (nothing runs, nothing is said or posted, the recording stays in `voice-notes/`).
- What to try: with a TV on and a wake by the TV, the request should be dropped; say "Iris, what time is it" from the desk and it should pass. From across the room, in a busy room, they may need to stand nearer (the owner's own far-away "Good morning." scored below the gate, `docs/voice/voiceprint-gate.md`, "The numbers").
- Their own scores from step 6 against the 0.12 and 0.55 starting points, and that the starting points were calibrated for another voice, microphone and room.
- The privacy facts: the recordings (`~/.local/share/iris/wake-sessions/`, `voiceprint/`, and `corpus/` if the collector is on) stay on this machine, owner-only, never in a repo or a hosted service; the collector keeps 30 days and at most 5 GB, and keeps nothing while `~/.config/iris/corpus-paused` exists.
- How to switch it off: `systemctl --user disable --now iris-voiceprint.service` (no scorer means every request passes), or `IRIS_VOICEPRINT_SOCKET=off` in the env file plus one relay restart; for the collector `systemctl --user disable --now iris-corpus.service`.
- What was skipped (cohort mean missing, collector declined, TV check not run) and what still needs them.

## When it goes wrong

- `fetch-models: ... does not match its sha256; nothing was installed` (exit 1): a bad or changed download, deleted automatically. Run again once; if it repeats, the upstream file changed and `deploy/voice/models.tsv` needs updating: report it.
- `ENROLL_DIR ... has no .wav files`, or `No such file` on the cohort mean, in the scorer's journal: steps 3 to 5 are incomplete. The unit retries every 5 s; `systemctl --user stop iris-voiceprint.service` until the files exist.
- `COHORT_MEAN has N numbers, the model gives M`: the file is for another model. It must match `nemo_en_speakerverification_speakernet.onnx`.
- `no embedding for <file>`: a clip in `enroll-free/` is too short; remove it.
- `<name> is required` (for `ENROLL_DIR`, `COHORT_MEAN` or `CORPUS_DIR`): the variable is not set in the unit; the units set them, so this happens when `iris-corpus` is run by hand without them.
- The relay log says `voiceprint: no answer (...)` or `no score (...)` on every request: the scorer is not running, took longer than 0.5 s, the recording is too short, or its path is outside `VOICEPRINT_ROOT` (default `~/.local/share/iris`, where `voice-notes/` is unless `IRIS_DATA_DIR` moves it). A request with no answer is let through.
- Everything the person says is dropped (`not his voice`): the voiceprint is wrong (a different speaker in the take, wrong cohort mean) or the microphone differs from the one enrolled. Re-score held-out clips as in step 6; lower `IRIS_VOICEPRINT_MIN` only on evidence, or turn the gate off with `IRIS_VOICEPRINT_SOCKET=off`.
- The TV is not dropped: the room was not counted busy (a wake needs `busy` of at least 3 utterances without the wake phrase in the 15 s before it) and her name was not first or last, so it was not judged; see the table in `docs/voice/voiceprint-gate.md`.
- `iris-corpus` restarts every 30 s: the microphone name in `SRC` (in `~/.config/iris/env`) is wrong for this machine, or the microphone is in use. Fix it with `iris-setup-site` step 3; the journal shows the `pw-record` error. A drop-in under `~/.config/systemd/user/iris-corpus.service.d/` from an older setup that sets `SRC` is overridden by the env file, so it is not the cause. Do not restart `iris-listen` to try.
- The recorder fails at once with a socket error: `iris-tts.service` is not running (`$XDG_RUNTIME_DIR/iris-tts.sock`, or `IRIS_TTS_SOCKET`). It renders its instructions before it touches the listener, so a failure here changed nothing.
- The listener did not come back after the recording: `systemctl --user start iris-listen.service` once (the recorder starts it itself at the end, also on Ctrl-C).
- `FULL clips hold ... bytes, keeping nothing new` in the collector's journal: the collector reached `CORPUS_MAX_GB` (5); old clips go after `CORPUS_KEEP_DAYS` (30).

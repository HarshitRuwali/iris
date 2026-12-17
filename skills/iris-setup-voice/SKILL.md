---
name: iris-setup-voice
description: Installs and starts the Iris voice loop, the last core part - speech models, the listener, the speech server, the relay, the spoken clips - then runs the smoke test and the deploy check. Use after iris-setup-machine, iris-setup-hermes, iris-setup-matrix and iris-setup-site, when the person wants Iris to hear the wake word and answer out loud.
---
# Set up the voice loop

The voice loop is three systemd user services: `iris-tts` (the speech server, Kokoro kept
loaded), `iris-listen` (reads the microphone, recognises the wake word "Iris" and the
command, writes sessions to a spool directory) and `iris-voice-relay` (takes sessions from
the spool, answers plain commands itself, sends the rest to Hermes, speaks the reply, posts
to the Matrix voice notes room). When this is done, the three services run, saying "Iris,
what time is it?" gets a spoken answer, and `smoke-test.sh` and `iris-deploy-check` pass.

It is the fifth and last core part, and it always finds the four before it in place:
`iris-setup-machine` (tools, Rust, the devices chosen), `iris-setup-hermes` (the API key the
relay reads), `iris-setup-matrix` (the voice notes room file the relay reads) and
`iris-setup-site` (`~/.config/iris/env` with the microphone and the speaker). The relay
exits at start without the API key or the room file, so "Check first" stops this skill
with a pointer when one is missing, before anything is installed or started. This skill
writes no line of `~/.config/iris/env`.

Follow the ground rules in `skills/iris-setup/RULES.md`.

## Ask the person

Nothing that only the person can give. Before step 1, tell them (it is not a question):

- the downloads are about 890 MB from GitHub (step 1) and the first build uses every CPU
  core for a while (step 2);
- the microphone must be unmuted by them for the last check, and they will be asked to say
  "Iris, what time is it?".

The devices were chosen in `iris-setup-machine` and written by `iris-setup-site`; no
secret is needed here.

## Needs root

Nothing. Every command here runs as the person's own user. (If `journalctl --user` later
shows no logs, the one root command is in `iris-setup-machine`, under "Needs root".)

## Check first

Run these from the checkout root (the directory that holds `deploy/` and `services/`).

The four earlier parts. Each line prints one word; any `MISSING` stops this skill: report
it, name the skill that fixes it, and start nothing.

```
grep -q '^API_SERVER_KEY=' ~/.hermes/.env 2>/dev/null && echo "hermes api key: ok" || echo "hermes api key: MISSING (iris-setup-hermes, step 3)"
test -s ~/.local/share/iris/voice-notes-room && echo "voice notes room: ok" || echo "voice notes room: MISSING (iris-setup-matrix, step 4)"
systemctl --user is-active --quiet hermes-gateway && echo "hermes gateway: ok" || echo "hermes gateway: MISSING (iris-setup-hermes, step 10)"
test -f ~/.config/iris/env && echo "settings file: ok" || echo "settings file: MISSING (iris-setup-site, step 1)"
[ "$(grep -c -E '^(SRC|IRIS_SINK)=' ~/.config/iris/env 2>/dev/null)" = 2 ] && echo "devices: ok" || echo "devices: MISSING (iris-setup-site, step 3)"
command -v cargo >/dev/null || . "$HOME/.cargo/env" 2>/dev/null; command -v cargo >/dev/null && echo "cargo: ok" || echo "cargo: MISSING (iris-setup-machine, step 4)"
```

These only test; never print or open `~/.hermes/.env`. (`IRIS_DATA_DIR` moves the room
file; when the person set it, look there.) The relay also needs a running gateway for every
Hermes answer and every Matrix post; it starts without one, but nothing beyond the local
commands would work.

The checkout:

```
git rev-parse --abbrev-ref HEAD; git status --porcelain | wc -l
```

Good: `master` and `0`. A real `deploy/voice/install.sh` run stops on any other branch or on
local changes (`--force-branch` overrides it; use it only when the person asked for that
branch). On another branch, ask the person before switching: do not discard their changes.

The models:

```
echo "M=${M:-unset}"; deploy/voice/fetch-models.sh --list
```

Good: `M=unset` and the four rows with need `voice` (`parakeet`, `kws`, `vad`, `kokoro`)
say `installed`. A set `M` redirects the model directory of the script and the smoke test:
unset it for this session unless the person put it there on purpose and the units match.

The install:

```
deploy/voice/install.sh --check listen tts relay deploy-check; echo "exit $?"
```

Good: every file `same` and `exit 0` means the install is done: skip step 2. `missing` for
everything is a clean machine. `differs` means an older checkout is installed: step 2
updates it. `unbuilt` means the checkout's `target/` has no build to compare with: step 2
builds it.

Leftovers of an older device setup, and what runs:

```
grep -s -l -E '^Environment=(SRC|ACK_SINK|IRIS_SINK)=' ~/.config/systemd/user/iris-listen.service.d/*.conf ~/.config/systemd/user/iris-voice-relay.service.d/*.conf ~/.config/systemd/user/iris-corpus.service.d/*.conf
systemctl --user is-active iris-tts iris-listen iris-voice-relay
ls ~/.local/share/iris/ack 2>&1 | head -3
```

- The `grep` prints nothing on a clean machine. A file it names is a drop-in from an older
  version of the setup that put the devices in the unit. `SRC` and `IRIS_SINK` from
  `~/.config/iris/env` win over it (systemd lets `EnvironmentFile=` override `Environment=`),
  but an `ACK_SINK` there still wins over `IRIS_SINK` for the acknowledgement clip. Show the
  person the file's name, and with their yes move it aside (`mv <file> <file>.old`, which
  keeps it); then `systemctl --user daemon-reload`. Do not edit a drop-in that holds other
  settings: remove only the device lines, after copying the file.
- Three `active` and clips listed: the loop already runs; run only the steps whose checks
  failed, and restart `iris-listen` at most once (step 6).

## Steps

Work from the checkout root. A unit change is applied once, at step 6, with a single start
or restart of each unit: never restart `iris-listen` twice in a row.

1. **The speech models.** `deploy/voice/fetch-models.sh` reads `deploy/voice/models.tsv`,
   downloads each model that is not installed from the official sherpa-onnx release,
   checks its sha256 (a mismatch deletes the download and stops with exit 1), and installs
   it into `~/.local/share/iris/models`, the directory the units read. A model that is
   already there is left alone, so it is safe to run again.

   ```
   deploy/voice/fetch-models.sh --dry-run voice
   deploy/voice/fetch-models.sh voice
   deploy/voice/fetch-models.sh --list
   ```

   Good: the dry run prints `would get` lines (or `present`); the real run prints `getting`
   and `installed` per model and ends with exit 0; `--list` shows all four `voice` rows as
   `installed`. The default (no argument) is `voice`: the recogniser (Parakeet Unified,
   502 MB), the keyword spotter (33 MB), the Silero VAD (1 MB) and Kokoro (350 MB). The
   `speaker` model (24 MB, `extra`) is only for the voiceprint gate and the speech collector,
   not the voice loop: do not fetch it here (`all` would); `iris-setup-voiceprint` does. When
   a download fails, run the same command again (curl retries 3 times itself); when a sha256
   mismatches, do not work around it: the file at the URL changed or the download was
   damaged, report it.

2. **The install.** `deploy/voice/install.sh` is the engine; each part is a drop-in under
   `deploy/voice/components/` (`deploy/voice/components/README.md` has the format). The four
   parts of the voice loop are:

   | Component | Installs |
   |---|---|
   | `listen` | `~/.local/bin/iris-listen`, the keyword, hotword and vocabulary files in `~/.local/share/iris/`, `iris-listen.service`, and the private directories `voice-samples/` and `wake-misses/` (mode 0700) |
   | `tts` | `~/.local/bin/iris-tts` and `iris-tts.service` |
   | `relay` | `~/.local/bin/iris-voice-relay` and the Python modules it loads from beside itself, `aliases.json`, `iris-latency`, the phone endpoint and `iris-phone`, the Spotify search helper, the morning brief command `iris-morning`, `iris-voice-relay.service`, and the morning brief's service and timer (installed, never enabled) |
   | `deploy-check` | `~/.local/bin/iris-deploy-check` |

   The Hermes components (`hermes-skills`, `hermes-plugins`, `runbook`) were installed by
   `iris-setup-hermes`. The engine builds only the Rust packages these components name
   (`cargo build --release -p iris-listen -p iris-tts`), copies a file only when it
   differs, never enables a unit, restarts nothing without `--restart`, runs
   `systemctl --user daemon-reload` when a unit changed, and records the commit in
   `~/.local/share/iris/deployed.json`. Nothing is running yet, so do not pass `--restart`.

   ```
   deploy/voice/install.sh --dry-run listen tts relay deploy-check
   deploy/voice/install.sh listen tts relay deploy-check
   ```

   Read the dry run first: it prints the build command, one `+ install ...` or `unchanged`
   line per file, and `Dry run: nothing was changed.`. The real run needs `cargo` on `PATH`
   (`. "$HOME/.cargo/env"` in the same call when it came from `rustup`) and the network.
   The first build downloads the sherpa-onnx static library (about 160 MB) and compiles for
   a while, using all cores: do not time it out, and run it so that it keeps going if your
   session ends, as a transient user unit that carries this shell's `PATH` (the user
   manager's own `PATH` has no `~/.cargo/bin`):

   ```
   systemd-run --user --unit iris-voice-build --same-dir --setenv=PATH="$PATH" deploy/voice/install.sh listen tts relay deploy-check
   journalctl --user -u iris-voice-build -n 30 --no-pager
   ```

   It is finished when `systemctl --user is-active iris-voice-build` no longer prints
   `active`; the journal then holds `Recorded ...` and the "Next steps" text (success) or
   ends with an `error:` line. After a
   failure, `systemctl --user reset-failed iris-voice-build` frees the name for the next try.
   This way of running it is not part of the repo's docs and was not run here. Good: one `installed` or
   `unchanged` line per file, `Recorded listen tts relay deploy-check in ...deployed.json.`,
   exit 0. Then:

   ```
   deploy/voice/install.sh --check listen tts relay deploy-check; echo "exit $?"
   ~/.local/bin/iris-tts --help | head -1
   ```

   Good: every line `same`, `exit 0`, and a usage line from `iris-tts`. (`--check` also says
   `unbuilt` and exits 1 when the checkout's `target/` was deleted after the install, because
   it compares against the built binaries: that is not a broken install, rebuild or ignore.)
   Failures: `refusing to install from branch ...` (see "Check first"), `missing required
   command: cargo` (`iris-setup-machine`, step 4), a `warning: ... is missing; iris-listen
   will not start without it` before the build (step 1 was skipped: run it, then re-run this
   step), and `error: the unit's BPE_VOCAB ... is not in services/iris-listen/data` (the
   checkout is not intact: report it). The "Next steps" the install prints are covered by
   this skill: the models (`fetch-models.sh`, or the manual `curl` lines it also prints) are
   step 1; the clips are step 4; the settings file is `iris-setup-site`'s (do not run the
   `install -m 0600 deploy/voice/iris.env.example ...` line it prints: without a guard it
   would overwrite the person's file); the voice notes room is `iris-setup-matrix`'s; the
   start is step 6; the morning brief timer is `iris-setup-notifications`'s; the phone
   endpoint is `iris-setup-phone`'s.

3. **The devices are already set.** The listener records `SRC` and the relay and the
   acknowledgement clip play on `IRIS_SINK`, both from `~/.config/iris/env`, written by
   `iris-setup-site` (step 3 of that skill; "Check first" here confirmed both lines). Confirm
   the two nodes still exist (a USB device can be unplugged between the parts):

   ```
   grep -E '^(SRC|IRIS_SINK)=' ~/.config/iris/env | cut -d= -f2- | tr -d '"' | while read -r n; do
     pw-dump | grep -q "\"node.name\": \"$n\"" && echo "node present: $n" || echo "NODE MISSING: $n"
   done
   ```

   Good: two `node present` lines. A `NODE MISSING` line: ask the person to plug the device
   in, or go back to `iris-setup-machine` step 6 and `iris-setup-site` step 3. `iris-tts`
   needs no device (it writes WAV files, the relay plays them). The model directory `M` and
   `IRIS_TTS_MODEL` already point at `~/.local/share/iris/models`, which step 1 filled:
   leave them. Optional, only on a machine with fewer than 6 free cores: the speech
   server's `--threads 6` is in its `ExecStart`, so changing it needs a drop-in that first
   clears `ExecStart=` and repeats the full line with another number (see
   `deploy/voice/iris-tts.service`); leave it unless the machine is small.

4. **The spoken clips.** `deploy/voice/make-clips.sh` renders the acknowledgement clips
   (played after a bare "Iris"), the "on it" clips and one clip per kind of work, from the
   phrases in `services/iris-voice-relay/phrases/`, using `iris-tts` in its one-shot form,
   and trims them with `ffmpeg`. It replaces old clips only after every clip rendered.

   ```
   deploy/voice/make-clips.sh --dry-run ~/.local/bin/iris-tts ~/.local/share/iris/models/kokoro-multi-lang-v1_0
   deploy/voice/make-clips.sh ~/.local/bin/iris-tts ~/.local/share/iris/models/kokoro-multi-lang-v1_0
   [ "$(ls ~/.local/share/iris/ack | wc -l)" -eq "$(grep -c '[^[:space:]]' services/iris-voice-relay/phrases/ack.txt)" ] && echo "ack clips complete"
   ```

   Good: `Clips written to ...ack, ...working and ...progress.` and `ack clips complete`. It
   needs the `iris-tts` binary from step 2 and the Kokoro model from step 1. A missing
   clip directory is not fatal later (the listener then plays no acknowledgement), but the
   person will think Iris did not hear them: do not skip it.

5. **Lingering.** The three units are `WantedBy=default.target`: without lingering they run
   only while the person is logged in. `loginctl show-user "$(id -un)" -p Linger --value`
   prints `yes` when `iris-setup-machine` step 3 switched it on (the person may have said
   no; then say so in the report).

6. **Enable and start, in order, once.** The units are installed but not enabled. The
   speech server starts before the relay (`Before=iris-voice-relay.service`). Start them one
   by one and check each:

   ```
   systemctl --user enable --now iris-tts
   sleep 5; ls -l "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/iris-tts.sock"; journalctl --user -u iris-tts -n 10 --no-pager
   ```

   Good: the socket exists (it appears only once the model is loaded and warm, about two
   seconds after the start) and the journal shows no error. If it is missing, wait ten more
   seconds before deciding: the unit restarts every 10 s on failure.

   ```
   systemctl --user enable --now iris-listen
   sleep 20; journalctl --user -u iris-listen -n 40 --no-pager | grep -E 'READY|HOTWORDS|VAD|MIC SILENT|rror'
   ```

   Good: a `READY` line, a `HOTWORDS on ...` line (`HOTWORDS off` means hotword boosting
   is not loaded: its reason names the missing file) and a `VAD` line; no `MIC SILENT`. Run
   this once. If the listener was already running before this skill (a re-run) and its unit
   or `~/.config/iris/env` changed, use `systemctl --user restart iris-listen` once instead,
   not twice. The listener's restart delay is 30 s on purpose (some speakerphones hang when
   a stream is opened and closed quickly).

   ```
   systemctl --user enable --now iris-voice-relay
   sleep 10; journalctl --user -u iris-voice-relay -n 15 --no-pager
   ```

   Good: a `relay up, spool ...` line, and no `API_SERVER_KEY missing` or `No such file`
   line ("Check first" made sure of both). On a re-run where the relay already ran, a
   changed relay file needs one `systemctl --user restart iris-voice-relay` instead.

7. **The checks.**

   ```
   systemctl --user status iris-tts iris-listen iris-voice-relay --no-pager
   deploy/voice/smoke-test.sh ~/.local/bin/iris-tts ~/.local/share/iris/models/kokoro-multi-lang-v1_0
   ```

   `smoke-test.sh` renders spoken requests with the speech binary, pipes them through the
   listener binary with the real models and the unit's settings (it never opens the
   microphone, plays nothing and writes only to a temporary directory) and checks what
   reaches the spool: a wake, a follow-up, a short media command, noise, hotwords, the
   keyword spotter. Good: `PASS` lines, the last line `smoke test passed`, exit 0. A `FAIL`
   line is followed by that case's listener log, indented: read it. It loads the recogniser
   many times, so it takes a while and about 1 GB of memory at a time.

   The end-to-end check of the live loop. It restarts nothing, plays nothing and, with
   `--quiet`, posts nothing. Its default list of required units also contains the lamp,
   which this machine may not have, so name the units of the core:

   ```
   ~/.local/bin/iris-deploy-check --quiet --units iris-listen,iris-voice-relay,iris-tts,hermes-gateway
   echo "exit $?"
   ```

   Good: only `PASS` lines (and `SKIP` for the relay model run, which is expected: it would
   cost a real model call; a `WARN microphone` means the microphone is muted, which the run
   reports without failing), then a `deploy check: pass (N checks)` line and `exit 0`. A real
   utterance during the few seconds of the check can fail it: run it once more before
   believing a relay failure. Without `--quiet` the same command also posts its summary
   line through `iris-matrix-send` to the gateway's Matrix home room (`iris-setup-matrix`
   step 5); a failed post makes it exit 1 with `matrix post failed: ...`. Run that once, as
   the Matrix proof, after telling the person a line will appear.

   The site settings that needed the relay installed (`iris-setup-site` steps 4 and 5):

   ```
   ( set -a; . ~/.config/iris/env; set +a; ~/.local/bin/iris-morning --dry-run )
   journalctl --user -u iris-voice-relay --since '-5 min' --no-pager | grep -E 'fast: (off|keepalive failed)'
   ```

   Good: the brief ends with the weather sentence for the person's place (or has none when
   no place was given), and the `grep` prints nothing when the fast tier is off
   (`IRIS_FAST="0"`) or its server answers.

   What to say aloud (the person, near the microphone, with the microphone unmuted):
   "Iris, what time is it?" She should answer with the time, out loud. Then "Iris, set a
   timer for ten minutes", which she confirms, and "Iris, cancel the timer". Saying just
   "Iris" plays a short acknowledgement clip and waits about 8 seconds for the command.
   "Friday" at the start of a sentence works the same way. While watching:

   ```
   journalctl --user -u iris-listen -u iris-voice-relay -n 30 --no-pager
   ```

   Good: a `WAKE ... command=...` line, a `SESSION ...` line, then the relay's `local ...`
   line for a plain command.

## Verify

Each line fails (non-zero exit, or no output where output is expected) when the setup is
wrong. Run them after the last change.

```
deploy/voice/install.sh --check listen tts relay deploy-check; echo "install check exit $?"
deploy/voice/fetch-models.sh --list | awk '$2 == "voice" && $5 != "installed" {bad=1; print "model not installed: " $1} END {exit bad}'; echo "models exit $?"
systemctl --user is-active iris-tts iris-listen iris-voice-relay; echo "units exit $?"
test -S "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/iris-tts.sock" && echo "tts socket present"
journalctl --user -u iris-listen -n 200 --no-pager | grep -E 'HOTWORDS on' | tail -1
deploy/voice/smoke-test.sh ~/.local/bin/iris-tts ~/.local/share/iris/models/kokoro-multi-lang-v1_0 | tail -1
~/.local/bin/iris-deploy-check --quiet --units iris-listen,iris-voice-relay,iris-tts,hermes-gateway | tail -1
```

Done when every check says `same` or exit 0, the three units are `active`, the socket
exists, the listener logged `HOTWORDS on`, the last line of the smoke test is `smoke test
passed`, the last line of the deploy check starts `deploy check: pass`, the one
non-quiet deploy check posted its line, and the person heard Iris answer.

## Tell the person

- What runs now: the speech server, the listener and the relay, and that they start by
  themselves at login, or at boot when lingering is on.
- What to say: "Iris, what time is it?", "Iris, set a timer for ten minutes", "Iris,
  cancel the timer". Local commands answer at once; anything else goes to Hermes, and each
  session is written to the voice notes room.
- That the microphone must be unmuted by them (a speakerphone's mute button gives the
  listener silence; after 10 s it logs `MIC SILENT`, and the relay posts a notice to the
  room), and that wake recognition was tuned on one owner's voice and may miss or mishear
  the name at first (`docs/voice/wake.md`).
- What was skipped and why: the `speaker` model (for the voiceprint only), the morning
  brief timer (installed, not enabled; `iris-setup-notifications` enables it), and the
  extras not chosen.
- Where recordings are kept: `~/.local/share/iris/voice-samples/` holds recordings of
  utterances that woke Iris and their follow-ups, and `voice-notes/` holds every handled
  session, with no retention timer (`docs/voice/operations.md` lists what is kept and
  where). Both stay on the machine, owner-only.
- How to update later: `git pull` on `master`, then
  `deploy/voice/install.sh --restart listen tts relay deploy-check`, which restarts each
  changed service once, then `iris-deploy-check`.

## When it goes wrong

- **"Check first" printed `MISSING`**: finish the skill it names; do not start any unit of
  this skill before. A relay started without the key or the room file exits at once and
  systemd restarts it every 10 s.
- **A model is missing** (`iris-listen` or `iris-tts` exits at start; the install warns
  `... is missing; iris-listen will not start without it`): run
  `deploy/voice/fetch-models.sh voice`. The listener needs the recogniser, the keyword
  spotter and `silero_vad.onnx`; the speech server needs Kokoro. systemd keeps retrying
  (every 30 s for the listener, 10 s for the speech server), so after fixing the files they
  come up by themselves: do not restart the listener in a loop.
- **The listener does not start** (`systemctl --user status iris-listen` shows failed or
  restarting): read `journalctl --user -u iris-listen -n 50 --no-pager`. Causes from the
  docs: a sherpa-onnx error about tokens or model files (a keywords line with a token that
  is not in the spotter's `tokens.txt`, or `KWS_STEM` not matching the files in the spotter
  directory: the shipped files match, so a hand edit did it); an out-of-range setting
  (`DUCK_LEVEL`, `MISS_KEEP` and similar stop it at start with a message naming the
  variable); `pw-record` failing because `SRC` names a node that is not there (list the
  nodes again, fix the line with `iris-setup-site` step 3, then restart the listener once).
- **`HOTWORDS off (...)` in the listener journal**: Parakeet decodes greedy and the name is
  recognised worse. The reason names the unset variable or missing file: `HOTWORDS_FILE`
  and `BPE_VOCAB` point at files `install.sh listen` copies into `~/.local/share/iris/`;
  re-run step 2.
- **No sound** (she answers in the journal but nothing is heard): the relay plays with
  `pw-play --target "$IRIS_SINK"`; check that `IRIS_SINK` in `~/.config/iris/env` names the
  right sink (step 3) and that the sink is not muted (`wpctl get-volume <sink id>`). An audible
  sink with no sound is a speakerphone whose card reports a bogus dB range (the EMEET OfficeCore
  M0 Plus): `iris-deploy-check` says `WARN speaker`, and the fix is `deploy/voice/install.sh
  speaker` plus one `systemctl --user restart wireplumber` (see `docs/voice/operations.md`). Also
  check the speech server: without its socket the relay falls back to spawning `iris-tts`
  for every sentence (slower; `tts socket failed` lines), and
  `systemctl --user status iris-tts` says why. If only the clip after a bare "Iris" is
  silent: `IRIS_SINK` is unset (then no clip is played at all), a leftover drop-in sets
  `ACK_SINK` ("Check first"), or `~/.local/share/iris/ack` has no clips (step 4).
- **The wake word does not wake her**: look at the listener journal while saying "Iris,
  what time is it?". No line at all: the microphone is silent or muted (`MIC SILENT`;
  `wpctl get-volume <source id>` for `[MUTED]`; the person unmutes it) or `SRC` is the wrong
  device. `ignored (no speech)` or `ignored (no wake phrase)`: the audio was heard but not
  recognised as the name; ask the person to speak closer and clearly. To read what the
  recogniser wrote, set `WAKE_DEBUG=1` for a short test only, then remove it: it writes
  everything the room says into the journal (`docs/voice/operations.md`). A `KWS` line but
  no `WAKE` means the transcript decides, not the spotter. Recognition was tuned on one
  owner's voice: other voices and accents wake her less reliably, and that is not a
  configuration error (`docs/voice/wake.md`).
- **The relay exits at start anyway** (`API_SERVER_KEY missing from ...` or `No such file
  ... voice-notes-room`): the line or the file went away after "Check first". Stop the loop
  from restarting it (`systemctl --user disable --now iris-voice-relay`), finish the skill
  that owns it (`iris-setup-hermes` step 3, or `iris-setup-matrix` step 4), then step 6.
- **She says "Sorry, something went wrong reaching Hermes."**: the relay runs, Hermes does
  not answer (the API server on `HERMES_API`, default `http://127.0.0.1:8642`, is down or
  the key is wrong). `iris-setup-hermes` owns the fix; the relay's journal has an `error:`
  line naming it. "Sorry, something went wrong." alone is a failure inside the relay: the
  journal has a traceback.
- **The speakerphone hangs after a quick restart** (the microphone stream stops delivering,
  `MIC SILENT` appears, or `pw-record` blocks): some speakerphones' firmware hangs when a
  stream is opened and closed quickly, which is why the listener restarts only every 30 s
  and why you must never restart it twice in a row. Stop the listener
  (`systemctl --user stop iris-listen`), ask the person to power-cycle the device (its
  power button, or unplug and replug it), wait, and start the listener once. The notes in
  `docs/voice/operations.md` name a PCI controller rebind for one machine; that address and
  command are specific to it and are not a general fix.
- **A request is heard but never answered**: look in
  `~/.local/share/iris/voice-notes/` for `<ms>.json.bad` (a spool file the relay could not
  read; the journal has the reason) and read `journalctl --user -u iris-voice-relay`.
- **`install.sh` refuses to run** (`refusing to install from branch ...`): the checkout is
  not a clean `master`. Do not pass `--force-branch` unless the person asked for that
  branch.
- **`smoke-test.sh` fails with `not executable` or cannot find a model**: the first
  argument is the `iris-tts` binary (step 2), the second the Kokoro directory (step 1);
  `M` in the environment changes the model directory it reads.
- **`iris-deploy-check` fails on `iris-lamp.service`**: it is in the default required list;
  name the units this machine runs with `--units` (see `docs/voice/deploy-check.md`).
- **The non-quiet deploy check says `matrix post failed`**: the post to the home room
  failed: `iris-matrix-send --ping`, and `iris-setup-matrix` step 5 (home room) and step 7.

# Deploy check

`iris-deploy-check` (installed by `deploy/voice/install.sh deploy-check` from `deploy/voice/deploy-check.py`, standard
library only, ffmpeg on `PATH`) is the check to run after any deploy of the voice loop. It
checks the loop that is running now, where `smoke-test.sh` checks a listener binary against
a temporary spool before it goes live, so the two do not overlap: run the smoke test while
building, the deploy check once the services are up. The deploy check is safe at any time: it
restarts no service, plays nothing, sends nothing to the lamp or the player, reads no secret
(not `~/.hermes/.env`) and leaves nothing behind in the spool or in `voice-notes/`.

```
iris-deploy-check [--quiet] [--dry-run] [--with-model] [--units a,b,c]
```

| Flag | Effect |
|---|---|
| `--quiet` | Print the result but post nothing to Matrix. |
| `--dry-run` | Print what a real run would do (`would: ...`) and do nothing. |
| `--with-model` | Also run the one test session that goes to Hermes. Off by default, see below. |
| `--units` | Replace the list of units (a name without a dot gets `.service`). Every unit named here is required, installed or not. Without it the list is `REQUIRED_UNITS` in the script (listener, relay, speech server, lamp, Hermes gateway) plus `OPTIONAL_UNITS` (the presence timer and the dashboard), which are checked only when installed. A box that does not run one of the required ones passes the list it does run. |

What it checks, in order. Each line prints as `PASS`, `WARN`, `FAIL` or `SKIP` with its detail. A `WARN` is reported and counted but does not fail the run.

1. **Units.** Each required unit is active (`systemctl --user show`; one that is not
   installed fails as `not installed`). An optional unit (`OPTIONAL_UNITS`: the units of features
   a box may not have, `iris-presence.timer` and `iris-dashboard.service`) that is not installed
   is a `SKIP ... not installed`, not a failure; one that is installed must be active, and one
   that `--units` names is required. Then, from the journal of the listener's current
   invocation: it logged `READY` and `HOTWORDS on` since its last start (`HOTWORDS off`
   fails). Then the model directory is read from the arguments of the running `iris-listen`
   process of the listener unit, and must exist. Then the `test-session-guard` Hermes plugin
   (see [Test sessions](development.md#test-sessions)): not installed is a `SKIP`; installed
   and listed under `plugins.enabled` in `$HERMES_HOME/config.yaml` (a block list indented or
   level with its key, or an inline list) is a `PASS`; installed but not enabled is a `WARN`
   naming `hermes plugins enable test-session-guard` and `systemctl --user reload
   hermes-gateway`, because the plugin is copied by the installer and enabled by hand
   afterwards, so a first deploy must not fail (and be rolled back) before that step; an
   unreadable `config.yaml` fails.
2. **Listener path.** Three phrases ("Iris, what time is it?", "Set a timer for ten minutes.",
   "Turn off the desk lamp.") are rendered by the running `iris-tts` over its socket into a
   temporary directory, converted to 16 kHz PCM with ffmpeg and sent through one
   `iris-listen --transcribe <model dir>` child, started at `nice -n 10` with the
   `HOTWORDS_*` and `BPE_VOCAB` values of the listener unit (the `Environment=` lines, as
   `systemctl --user show` prints them). The child's `READY` line must say `HOTWORDS on`, and
   each transcript must be non-empty and hold the expected words (`iris` and `time`; `timer`
   and `minutes`; `desk` and `lamp`; case and punctuation ignored, so "10 minutes" counts).
   The speech is synthetic: no recording of anyone is used. The child loads the Parakeet model
   once, so the check costs a few seconds of CPU and the model's memory for that time. The mode
   is the listener's own (see [iris-listen](config/iris-listen.md#iris-listen)); a build without
   it exits with its usage text and these checks fail.
3. **Relay path.** The check writes a spool session with `"test": true`, the way the listener
   does (temporary file, then a rename), and reads the relay journal from that moment (see
   [The spool directory](data-flow.md#the-spool-directory): a test run is silent, uses its own session and
   is never posted). Two cases, each removed from the spool and from `voice-notes/` afterwards:
   - `"what time is it"`, origin `wake`: the relay must log `test session` and
     `test: local <intent> would run`, and nothing that shows it ran or spoke (a
     `local <intent> (<ms> ms)` line, `latency:`, `announce`, `error:`, a run or a
     `session (` line).
   - a sentence with no wake and no media word, origin `heard`: the relay must log
     `test: heard session would be dropped`, with the same nothing-ran rule.

   A test session that goes to Hermes, such as "reply with the single word ok", starts a
   real run on a session of its own (`-test-` in its id) and so costs a real model call;
   what that run may do is limited by the test-session-guard plugin, which check 1 reports on
   when it is installed but not enabled (see [Test sessions](development.md#test-sessions)).
   It is skipped unless `--with-model` is given (`SKIP relay model run` in the output and a
   skipped count in the summary); with it, the relay must log `test reply:` and nothing that
   shows it spoke. "Not spoken and not posted" is shown by the relay's own test lines and the
   absence of the lines above: the journal has no line for a Matrix post, so a post is ruled
   out by the relay's code (`test` returns before posting), not by the check. A real
   utterance that reaches the relay during the few seconds of the check can show up in the
   same journal window and fail it; run the check again.
4. **Microphone.** One check, `microphone`, from two independent signals, both read only. The listener's
   `.mic-state` in the spool (see [The spool directory](data-flow.md#the-spool-directory)) saying `silent`
   is a `WARN`, not a failure, because a mute may be deliberate (the EMEET button during a call): the
   line says `microphone silent for <time> (since <local time>); muted? press the EMEET button or run:
   wpctl set-mute <source> 0`, and the run still exits 0. `ok` passes; an absent or unreadable file (a
   listener older than the file) is a skip with its reason. Second, when `wpctl` is installed, the source the
   listener records from must not be muted (`wpctl get-volume` prints `[MUTED]`), a `WARN` too, even when
   the listener has not noticed yet. That source is the `--target` of the listener's `pw-record` (the unit
   passes `--target "$SRC"` when `SRC` is set in `~/.config/iris/env`), found as its id in `wpctl status -n`;
   without `SRC` it is `@DEFAULT_AUDIO_SOURCE@`, and a `SRC` that `wpctl` does not list skips that signal.
   Without `wpctl` that signal is skipped. The check never runs an unmute command: the line above is
   only the message.
5. **Speaker.** One check, `speaker`, read only (it never changes a volume and never plays a sound). It
   asks the sink replies play on (`IRIS_SINK` from the environment, `~/.config/iris/env` or the relay
   unit's `Environment=`, else `@DEFAULT_AUDIO_SINK@`) and the sink's ALSA card, through
   `iris_speaker.py` (installed beside `iris-deploy-check`, the module the relay and `iris-notify`
   use too; it opens the card's mixer with `libasound`, so `alsa-utils` is not needed). `wpctl`
   takes a node id, never a node name, so a name in `IRIS_SINK` is looked up once in
   `wpctl status -n` and the id is used for every call and in the fix text. It is a `WARN` (the run
   still exits 0) in two cases, worded differently:
   - **silent now** (`speaker silent: ...`): the sink is muted or under 5 %; or the card's playback
     switch is off; or its playback volume is at a minimum that is silence whatever
     `wpctl get-volume` says. A minimum counts as silence when the card's dB range is unknown, bogus
     (a span under 1 dB, as the EMEET OfficeCore M0 Plus has) or starts at the mute value; a card
     whose minimum is a real audible level is not silent there.
   - **at risk** (`speaker at risk: ...`): the hardware is up now, but the card has a bogus dB range
     and `wpctl inspect` of its device was read without `api.alsa.soft-mixer = "true"`, so any sink
     volume under 100 % would silence it. The rule
     `deploy/voice/wireplumber/51-emeet-soft-volume.conf` (installed by `deploy/voice/install.sh
     speaker`) is the fix, and that property is the signal that it is active. A property that could
     not be read warns of nothing.

   The `WARN` line names what is wrong and the one-line fix, for example `run install.sh speaker,
   then systemctl --user restart wireplumber once (the listener drops and returns by itself within
   about 30 s)` (the command is `deploy/voice/install.sh speaker` from the repository; the printed
   text omits the folder because the module is installed outside it). The `PASS` line says whether
   the card's own volume was read. No `wpctl`, no ALSA card behind the sink (Bluetooth, HDMI without
   a mixer), or no `libasound` is a `SKIP` when nothing at all could be read. The card's output is
   its `PCM`, else `Master`, else its only playback volume; a card with several other ones (Speaker
   and Headphone) is not guessed at. `iris-notify` runs the same reader every minute and posts a
   change to Matrix ([Notifications](notifications.md#notifications)).
6. **Matrix.** Unless `--quiet`, one line is posted with `iris-matrix-send`, the text on its
   standard input (see [Matrix sends](matrix-sends.md#matrix-sends)):
   `deploy check: pass (N checks)` or `deploy check: fail (N checks) | fail: <names>`, with
   `, W warned` and `, M skipped` inside the brackets when a check warned or was skipped (the
   skipped ones are not counted in N), and ` | warn: <names>` at the end when a check warned
   (so a muted microphone reads `deploy check: pass (N checks, 1 warned) | warn: microphone`).
   The same line is printed last.

The exit status is 0 when no check failed (a warning does not count) and the post (when made) went through, 1 otherwise
(a failed post, such as the gateway not running, also fails the run), 2 for a usage error.
It reports and does not repair: it never restarts a service. It does not compare installed files
with the checkout: `deploy/voice/install.sh --check` does that (see [Install](install.md#install)).
Tests: `tests/deploy-check-test.py` runs it against stub `systemctl`, `journalctl`, `ffmpeg`,
`iris-listen`, `wpctl` and `iris-matrix-send`, a fake `iris-tts` socket and a fake relay.

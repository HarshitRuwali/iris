---
name: iris-voice-debug
description: Finds why the Iris voice loop misbehaves by following one utterance through iris-listen, iris-voice-relay and iris-tts in the journal, then reproduces it with replay tools. Use when someone says "she did not wake", "she woke by herself", "the TV keeps waking her", "she cut me off", "she misheard", "no reply", "slow reply", "no sound", "the mic is stuck", "music will not duck", or asks to read the voice logs or latency. Not for first-time installation (iris-setup-voice) or for changing code once the cause is known (iris-dev).
---
# Debug the voice loop

Find the stage where one utterance went wrong before changing anything. Run these on the box
(the machine that runs the voice services). Reading is safe; everything under "Needs the
owner's explicit yes" is not. Get the time it happened, the words said and what she did.

## 1. Is the loop up, and which code is it

    systemctl --user status iris-tts iris-listen iris-voice-relay
    journalctl --user -u iris-listen -u iris-voice-relay -u iris-tts --since "15 min ago" -o short-precise
    iris-deploy-check --quiet          # --quiet: without it a line is posted to Matrix
    deploy/voice/install.sh --check    # installed files against this checkout, writes nothing

Debug the installed version: a fix in the checkout may not be deployed, and
`~/.local/share/iris/deployed.json` names the commit that is. The deploy check covers units,
recogniser, relay, microphone and speaker (`docs/voice/deploy-check.md`).

## 2. Follow the utterance

Microphone, `iris-listen`, spool json, relay, local command or fast tier or Hermes,
`iris-tts`, speaker, Matrix (`docs/voice/data-flow.md`). The first stage with no line is it.

| Stage | Where to look | Lines that matter |
|---|---|---|
| Listener started | `iris-listen` | `READY`, `HOTWORDS on` (`off` names what is missing) |
| Heard and judged | `iris-listen` | `KWS`, `SHADOW`, `WAKE`, `COMMAND`, `HEARD`, `ignored (...)`, `FOLLOW`, `ARMED` |
| Handed over | `iris-listen` | `SESSION ... origin= silence_s= decode_s= wait_s=`, `SPOOL failed` |
| Taken or dropped | `iris-voice-relay` | `session (N chars)`, `session skipped`, `session dropped (...)`, `voiceprint:`, `call mode:`, `fast: dropped`, `ignored as background audio` |
| Answered | `iris-voice-relay` | `local <intent> (N ms)` or `local <intent> declined`, `fast:`, `error:`, `latency:` |
| Spoken | `iris-voice-relay` | `tts socket failed`, `synthesis error`, `speaker muted: reply posted to Matrix` |
| Recording and text | `~/.local/share/iris/voice-notes/` | `<ms>.json` and `.wav`; `.json.bad` is a session the relay could not read |

Every listener event is described in `docs/voice/config/iris-listen.md`. `t=` there is audio
time, not clock time. There is no metrics endpoint: timings come from the `latency:` lines,
tabulated by `iris-latency --since "1 hour ago"`.

## 3. Symptom, likely cause, next step

**Missed wake.**
- `ignored (name mid-sentence)`: her name counts only alone, first or last.
- `ignored (no wake phrase)`: the recogniser wrote something else. `ROOM_DIR` clips under
  `~/.local/share/iris/room/` hold the text and route of each decoded utterance, and
  `wake-misses/` the empty captures just before a wake. `WAKE_DEBUG=1` prints dropped text.
- No line at all: nothing crossed the capture threshold, or the mic is silent (below).
- Check the spelling with `printf '%s\n' 'text' | iris-listen --match` (no models, no audio).

**False wake.** The `SHADOW ... rule=` line names the rule; `weak` is a sound-alike, silent by
design. A TV saying her name is a known limit handled by the voiceprint gate
(`docs/voice/voiceprint-gate.md`). `KWS_MODE=enforce` drops weak wakes the spotter missed, and
also real calls: compare the `SHADOW` counts first (`docs/voice/wake.md`).

**Cut off, split or misheard.**
- A pause longer than `DISPATCH_FINAL_S` after a finished sentence splits one request in two.
- `EARLY intent=` means a plain command closed the capture early.
- The acknowledgement clip's words are cut from a command said over it
  (`ignored (acknowledgement)` when nothing is left).
- A command with no wake word needs a media word and must be short (`HEARD_MAX_WORDS`).
- `BARGE` means her own reply was interrupted: a TV saying "stop" or "wait" does that.

**No reply.** Walk the table. `voiceprint: ... dropped, not his voice reason=` is the gate
(busy room, weak wake, name first or last, away). `heard` and `armed` sessions never reach
Hermes. A `yes` needs an open question, and a Hermes approval needs "Iris, yes". The relay
exiting with `API_SERVER_KEY missing` or no `voice-notes-room` file is unfinished setup.

**Late reply.** In `latency:`, `listen` is the listener's wait, `fast` the fast tier,
`first_text` Hermes, `synth` the speech server. A `synth` of several seconds means the relay
spawned the TTS binary because `iris-tts` was not answering; with the socket file missing it
logs nothing, so check the unit.

**No sound, journal says she answered.** Check `wpctl get-volume` on the sink. An audible
volume with silence is the speakerphone's hardware level stuck at 0 (bogus dB range). The fix
is the WirePlumber rule (`install.sh speaker`), see `docs/voice/operations.md`,
"Troubleshooting".

**Stuck or silent mic.** `MIC SILENT` and `.mic-state` in `voice-spool/` mean digital silence:
`wpctl get-volume @DEFAULT_AUDIO_SOURCE@` shows `[MUTED]`, often on purpose during a call. The
EMEET firmware also hangs on rapid stream open and close; the cure is its power button or a
replug, not restarting `iris-listen` in a loop.

**Music does not duck or does not come back.** By design there is no duck for a weak wake, a
locally matched command, or when this box's Soloist is not the active Spotify device. Read
`DUCK` and `UNDUCK` lines; `voice-spool/.duck` holds the volume still owed, and
`.speaking` or `.pending` delay the restore (`docs/voice/music.md`, "Ducking the music").

## 4. Reproduce

- Wake rule: `iris-listen --match` over a list of transcripts, before and after.
- A recording through the real listener: `tools/voice-eval/replay.sh <in.wav> <outdir>`, then
  `python3 -I tools/voice-eval/score.py <script.jsonl> <outdir>`. 16 kHz mono WAV with a
  44-byte header; no acknowledgement or follow window, so it does not test a conversation.
- Recogniser or hotword changes: `tools/asr-bench/README.md`.
- End-of-turn timing: `tools/turn-replay/README.md`.
- Relay behaviour: a scenario with `cargo test -p iris-scenarios`, which fakes the gateway,
  speaker and player. A spool json with `"test": true` runs silently on the live relay, but one
  that reaches Hermes costs a real model call (`docs/voice/development.md`, "Test sessions").

Before calling it new, search `git log --grep 'fix(listen)' --grep 'fix(voice' --grep 'fix(relay)'`:
split yes/no replies, early-closed commands, speech over the acknowledgement, ducking another
device's music, chained follow-ups and the silent speaker were each fixed there.

## Needs the owner's explicit yes

Restarting or editing units (`systemctl --user restart` or `edit`, including WirePlumber, and
turning `WAKE_DEBUG`, `LISTEN_DEBUG` or `KWS_MODE` on or off), unmuting or changing volume,
installing, `iris-probe run` (it talks to Iris), `deploy/voice/record-wake-session.py` (plays
audio and stops the listener). Never restart `iris-listen` twice in quick succession.

Recordings and transcripts are private (the journal's `SESSION` lines hold the words): keep
them and replay output under `~/.local/share/iris/`, and put none of them in the repo, a PR or
an issue.

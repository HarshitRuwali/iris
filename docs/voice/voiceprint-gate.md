# The voiceprint gate

A TV in the next room says "Iris" often enough to wake her, and the follow-up window then
takes whatever it says next. In a busy room the relay asks whether a request was his voice
before anything runs. The check is `VoiceprintGate`, called from `on_session` as soon as a
session arrives: before the session is routed, so before a local command, the fast tier,
Hermes or the call-mode checks see it. One command is let through unjudged: while
[call mode](call-mode.md) is on, "call's over" (from a `wake` or `follow` session) is never
scored, so a busy room or a low score cannot keep her stuck in call mode. Every other session
is judged as usual, and is then dropped by call mode as before; outside call mode "call's over"
is judged like any other session.

## When the room is busy

- The room turns busy with a wake session whose `busy` count (utterances without a wake
  phrase in the 15 s before it, see [Missed wakes and the busy count](wake.md#missed-wakes-and-the-busy-count))
  is at least `IRIS_VOICEPRINT_BUSY` (default 3). It stays busy for `IRIS_VOICEPRINT_HOLD_S`
  (default 600 s) after that wake and after any request the gate dropped. A TV keeps
  talking, and the speech a dropped wake took up no longer counts toward the next wake's
  `busy` (seen 2026-11-27: the second TV wake 30 s after a dropped one had `busy` 1). Wakes
  and follow-ups in that time are judged.
- A weak wake (a sound-alike of her name, the spool json's `"wake": "weak"`) is judged in any
  room, busy or not, and dropping one makes the room busy too: a TV woke her with "Brown"
  with only one utterance before it, so the busy count never reached the threshold. His own
  weak wakes that week scored 0.13 to 0.33.
- In a quiet room a name wake is not scored and nothing changes.

## How a request is judged

- Only a `wake` or `follow` session is judged. An `armed` or `heard` session has its own
  limits and is never scored.
- In a busy room the recording is scored by `iris-voiceprint.service` (`iris-corpus --serve`,
  see [Speech corpus](corpus-and-eval.md#speech-corpus)) over the socket
  `IRIS_VOICEPRINT_SOCKET` (default `$XDG_RUNTIME_DIR/iris-voiceprint.sock`). Below
  `IRIS_VOICEPRINT_MIN` (default 0.12) the request is dropped: nothing runs, nothing is said
  or posted, the music comes back (the pending claim is released), and the recording stays in
  `voice-notes/`. The log says `voiceprint: wake score -0.22 busy room: dropped, not his
  voice`; a request that passes logs `his voice` in the same place. Neither line carries
  the words.
- No answer from the scorer lets the request through: it is not running, it took longer than
  0.5 s, the recording is too short to embed, or the recording is outside the scorer's
  `VOICEPRINT_ROOT` (default `~/.local/share/iris`, where `voice-notes/` is unless
  `IRIS_DATA_DIR` moves it). The log says `voiceprint: no answer (...)` or `no score (...)`.

## The numbers

Measured on 2026-11-27: five minutes of TV alone, in 2.5 s pieces, scored at most 0.10; the
TV sessions that woke her scored at most 0.06; his own short commands from the desk scored
0.16 and up. Said from far away his voice can score lower (his "Good morning." from across
the room scored -0.10, in a quiet room, which the gate leaves alone), so with the TV on he
may need to be nearer the desk.

## Switching it off

`IRIS_VOICEPRINT_SOCKET=off` turns the gate off. The relay's tests set it (see
[The speaker guard](development.md#the-speaker-guard)), so no test reaches a live scorer.

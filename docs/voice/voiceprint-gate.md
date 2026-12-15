# The voiceprint gate

A TV in the next room says "Iris" often enough to wake her, and the follow-up window then
takes whatever it says next; a guest or someone on a call can say her name too. For the cases
below the relay asks whether a request was his voice before anything runs. The check is
`VoiceprintGate`, called from `on_session` as soon as a session arrives: before the session is
routed, so before a local command, the fast tier, Hermes or the call-mode checks see it. One
command is let through unjudged: while [call mode](call-mode.md) is on, "call's over" (from a `wake` or `follow` session) is never
scored, so a busy room or a low score cannot keep her stuck in call mode. Every other session
is judged as usual, and is then dropped by call mode as before; outside call mode "call's over"
is judged like any other session.

## When a session is judged

A `wake` or `follow` session is judged; an `armed` or `heard` session has its own limits and is
never scored, with one exception: when it would run a playlist request (`no-wake`, below). A
session is judged for one of these reasons, and the log line names it (`reason=`). When more
than one applies, the first in this list is the one logged.

| `reason=` | A session is judged when | Dropping one |
|---|---|---|
| `busy` | the room is busy: any wake or follow-up while it is | keeps the room busy |
| `weak` | the wake is a sound-alike of her name (`"wake": "weak"`), in any room | keeps the room busy |
| `name-first` | the wake is by her name, which stands first (`"name_at": "first"`), in any room, unless the request is a local command | leaves the room as it is |
| `name-last` | the wake is by her name, which stands last (`"name_at": "last"`), in any room, a local command included | leaves the room as it is |
| `no-wake` | an `armed` or `heard` session (no wake phrase) says a playlist request, in any room | leaves the room as it is |

- **Busy room.** The room turns busy with a wake session whose `busy` count (utterances
  without a wake phrase in the 15 s before it, see
  [Missed wakes and the busy count](wake.md#missed-wakes-and-the-busy-count)) is at least
  `IRIS_VOICEPRINT_BUSY` (default 3). It stays busy for `IRIS_VOICEPRINT_HOLD_S` (default
  600 s) after that wake and after any request the gate dropped for `busy` or `weak`. A TV
  keeps talking, and the speech a dropped wake took up no longer counts toward the next
  wake's `busy` (seen 2026-11-27: the second TV wake 30 s after a dropped one had `busy` 1).
  Wakes and follow-ups in that time are judged.
- **Sound-alike wake.** A TV woke her with "Brown" with only one utterance before it, so the
  busy count never reached the threshold. His own weak wakes that week scored 0.13 to 0.33.
  A dropped one makes the room busy too, so a follow-up after it is judged.
- **Where her name stands.** The listener writes where the name stood in a wake by her name
  ([Where her name stands](wake.md#where-her-name-stands)) and the relay reads it. A name that
  stands alone ("Iris.") is too short for the voiceprint to judge: his voice and other voices
  score alike, so a bare name is never judged for its position. A name that is the first or
  last word of a sentence separates well on saved wakes (his median about 0.5, other voices
  about -0.05), so it is judged in a quiet room too. Real requests never had the name last
  without being his. The one exemption is a name that stands first when the command is a local
  one (skip, pause, the lamp, a timer; the matched intent of the session, the listener's own
  or the relay's, said as one command or several): anyone may run those, and they stay fast.
  The relay asks its matcher once for the gate and the dispatch together. A local command can
  still end with a handler that declines and hands the request to Hermes (a track that is not
  found, say); the gate does not look at that. `IRIS_VOICEPRINT_NAME=0` turns this rule off
  and leaves the others as they are.
- **A playlist request without a wake phrase.** A playlist's name is free text, so a TV line
  such as "from the playlist ..." could start music from his account while Soloist plays. A
  `heard` or `armed` session whose text says `play_playlist` (the intents of
  `HEARD_IN_CONTEXT`, as it would inside a music context, whether or not there is one) is
  scored before anything runs and must be his voice, at the same `IRIS_VOICEPRINT_MIN` as a wake
  or follow session. Unlike every other reason, **no answer from the scorer drops it** (it is
  not running, too slow, the recording too short or outside the scorer's root, the gate is
  switched off with `IRIS_VOICEPRINT_SOCKET=off`): the log says `voiceprint: heard no score
  busy room: dropped, not his voice reason=no-wake`. Every other command of such a session
  (transport, volume) is not scored. After the score the music-context rule of
  [Music](music.md#playing-one-of-his-own-playlists) still applies. It never makes the room busy.
- **A drop for the name does not make the room busy.** Another voice that says her name in a
  quiet room is no evidence of a TV, and a ten minute hold would put his own next wakes and
  follow-ups under the 0.12 mark, which a far-away "Good morning." misses (see the numbers
  below).
- **No `name_at` key.** A session from an older listener, a sound-alike wake and a "Friday"
  wake carry no position and are judged as before: only for `busy` and `weak`.

## How a request is judged

- The recording is scored by `iris-voiceprint.service` (`iris-corpus --serve`, see
  [Speech corpus](corpus-and-eval.md#speech-corpus)) over the socket
  `IRIS_VOICEPRINT_SOCKET` (default `$XDG_RUNTIME_DIR/iris-voiceprint.sock`). Below
  `IRIS_VOICEPRINT_MIN` (default 0.12) the request is dropped: nothing runs, nothing is said
  or posted, the music comes back (the pending claim is released), and the recording stays in
  `voice-notes/`. The log says `voiceprint: wake score -0.22 busy room: dropped, not his
  voice reason=busy`; a request that passes logs `his voice` in the same place. The words
  `busy room:` stay in the line for every reason (a log reader may match them); `reason=`
  says which rule asked. Neither carries the words.
- No answer from the scorer lets the request through, for every reason but `no-wake` (above,
  where it drops it): it is not running,
  it took longer than 0.5 s, the recording is too short to embed, the recording is outside
  the scorer's `VOICEPRINT_ROOT` (default `~/.local/share/iris`, where `voice-notes/` is
  unless `IRIS_DATA_DIR` moves it), or there is no recording. The log says `voiceprint: no
  answer (...)` or `no score (...)`. `VoiceprintGate.rejects` is the one place that decides
  this.
- The phone endpoint has no wake and is never judged.

## The numbers

Measured on 2026-11-27: five minutes of TV alone, in 2.5 s pieces, scored at most 0.10; the
TV sessions that woke her scored at most 0.06; his own short commands from the desk scored
0.16 and up. Said from far away his voice can score lower (his "Good morning." from across
the room scored -0.10, in a quiet room, where nothing was judged then), so with the TV on he
may need to be nearer the desk, and since the name rule a request that starts or ends with her
name may need that in a quiet room too (a local command that starts with her name is not
judged).

## Switching it off

`IRIS_VOICEPRINT_SOCKET=off` turns the gate off. The relay's tests set it (see
[The speaker guard](development.md#the-speaker-guard)), so no test reaches a live scorer.
`IRIS_VOICEPRINT_NAME=0` turns off only the name rule (`name-first` and `name-last`); the busy
room and the sound-alike wake are judged as before. Any other value, or none, leaves it on.

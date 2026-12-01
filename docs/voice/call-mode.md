# Call mode

The desk speakerphone is also paired with his phone, so during a phone call the listener
hears the room and the far end through the speaker. Call mode stops two things until the
call is over: Iris answering into the call (a sound-alike wake), and the relay speaking
announcements into it.

- **Start.** "Iris, I'm on a call" (also "I am on a call", "on a call", "I'm on the phone",
  "I am on the phone", "on the phone", "call mode on", "taking a call", "I'm taking a
  call"). Only a wake session starts it, never a follow-up (room talk or a TV right after a
  reply must not). The command is recognised by how it **starts**: whatever follows is
  ignored ("I'm on a call yeah so anyway ...", "I'm on a call with John"), because the far
  end keeps talking while he speaks. An optional "for N minutes" (1 to 180; a larger number
  is clamped) counts only when it directly follows the phrase. "call mom", "call John", "call
  me later" and a bare "call mode" do not start it (a bare "call mode" is the start of "call
  mode off"). Neither call command is ever closed on early. Both programs match it as a
  local intent (`call_start`; the listener's grammar is the `iris-intents` crate, the relay's
  `iris_intents.py`, kept in step by a shared phrase fixture and a parity run). The relay writes `.call` (see
  [The spool directory](data-flow.md#the-spool-directory)) with now plus the spoken length, else
  `IRIS_CALL_MAX_MIN` minutes (default 30), says nothing, posts `Iris: Call mode on until
  14:32.` to the room, stops what is being said, holds what was already queued, and pauses
  Soloist when it is playing (it is not resumed when the call ends). When `.call` cannot be
  written, the failure is posted to the room, never spoken.
- **Listener.** A wake whose command starts with "I'm on a call" is spooled at once, takes
  no more speech, opens no follow window and saves no audio, and call mode counts as on
  from that moment (`CALL assumed on`) until `.call` is seen, or for 10 s if it never
  appears. While `.call` holds a future time it acts on nothing but "call's over": a wake
  with any other command, a follow-up, a lone media command, `.arm` and `.follow` are
  dropped with one log line each (`CALL dropped wake|follow-up|heard`, `CALL ignored
  .arm|.follow`; the transcript is never logged). No ack clip, no duck, no follow window,
  nothing spooled. A bare wake plays no ack but still waits for "call's over" in the usual
  window. A dropped wake that said her name (not a sound-alike) touches `.call-wake`; the
  relay then posts `Iris: Still in call mode until 14:32. Say: Iris, call's over.` to the
  room, at most once per 2 minutes, never spoken. `CALL on until <unix s>` and `CALL off`
  are logged when it sees call mode start and end. It saves no audio at all while call mode
  is on (`SAVE_DIR`, `EMPTY_DIR`, `MISS_DIR`; what the missed-try memory held is forgotten
  when call mode starts): the audio is the other party's voice. Only the `<ms>.wav` of the
  spooled "call's over" session is kept, as any session the relay handled is. A session the
  relay still receives that is not "call's over" is dropped there too, with its recording
  (`call mode: <origin> session dropped`).
- **Relay.** Every way sound reaches the speaker checks call mode: `Voice.say` holds each
  item instead of queuing it (announcements, timers and reminders, the morning brief,
  background-job results, questions, the not-caught line and the rest of a reply that was
  streaming), the speaker holds anything queued before the call began, and the "on it" and
  progress clips are skipped. Nothing is synthesised or played. At most 10 items are held
  (`CALL_HOLD_MAX`); the oldest goes when an eleventh arrives (`call mode: queue full,
  oldest item dropped`). The Matrix room posts that go with these items still go out; they
  are silent on the desk. An open yes/no question does not lapse during the call (a Hermes
  approval is not denied meanwhile) and gets a fresh lapse window when the call ends; the
  reminder "was that a yes or a no" is not spoken over a call command. Held items are in
  memory only: a relay restart loses them (the `.call` file itself survives).
- **End.** "Call's over" (also "the call's over", "call is over", "call over", "call
  ended", "the call ended", "I'm off the call", "off the call", "I'm off the phone", "off the
  phone", "call mode off", "end call mode", each with an optional trailing "now", "thanks",
  "thank you" or "please") from a wake or follow session, or the end time, which the relay
  checks on every pass of its serve loop (so with no new speech). It deletes `.call`, then
  says "While you were on the call:" and the held items, in the order they arrived. With
  nothing held, "call's over" says "Okay." and an expiry says nothing. The
  [voiceprint gate](voiceprint-gate.md) does not judge "call's over" while call mode is on, so
  it gets through whatever the room sounds like. A stale or bad
  `.call` is deleted by the relay; one that is still in the future when the relay starts is
  honoured.

To end it early, say "Iris, call's over" (it is the only thing the listener takes while the
call is on), or delete `SPOOL_DIR/.call`.

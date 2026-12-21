# The local fast path

Not everything needs the brain. `iris_intents.match` (pure, no I/O) recognises a short list
of plain commands, and the relay answers them itself in well under a second, with no
Hermes run. It runs after the yes/no check, so "stop" or "cancel" still answers an open
question first, unless the whole utterance is a music command ("stop the song"): that runs
and the question stays open. Everything it does not recognise goes to Hermes as before (from a `wake`
or `follow` session; a `heard` or `armed` one is dropped instead, see Origin gating below).

When the session's json carries an `"intent"` (the listener matched the command exactly,
see [The spool directory](data-flow.md#the-spool-directory)), the relay runs that one first and does
not wait on the matcher: it builds the `Intent` from the name and arguments (the text is
his words) and dispatches it. The relay still checks it. An intent with an unknown name,
an argument the intent does not use, an argument that is not a string, or a missing
required one (`q` for play by name or by artist, `n` for a volume level, a count and unit
or `half` for a timer) is ignored, as is one the origin rules below refuse for that session
(a `heard` or `armed` session needs a `HEARD_OK` intent and a media word, a bare "play"
needs a `wake` session); the log says `listener intent ignored (<reason>)` and the matcher
decides as it would without the key. When the matcher would not have found the same
intent, the listener's still runs, and the log says `listener intent differs
(listener=<name> relay=<name or none>)` (names only) so drift between the two sets of
patterns shows in the journal. A session without an `"intent"` is matched as above.

Over the music the recogniser often bends "skip the song" ("Ski the song.", "I'm spin the
song, sorry.", "I would have to skip this on."). When no command matched, a short
utterance (at most 8 words) with a skip-like word (`SKIP_SLIPS`: skip and its forms, ski,
skit, skid, skim, skin, spin, scoop, scoops, skoop) followed within two words by "song",
"songs", "track", "tune", "music", "this", "that", "it", "soul" or "sole" ("Scoop the
soul.") is the next track, but only while Soloist has a track playing (`soloist ctl now`).
A `wake` or `follow` session gets it always; a `heard` or `armed` one (it may be the TV) only
when the words that were said hold a media word, so "Ski the song." skips and "skip it",
"spin that" or "skin it" do nothing. The log says `local: a bent skip while music plays`. With
nothing playing such a sentence is matched as usual.

## Spoken-word aliases

`services/iris-voice-relay/aliases.json` is the one table of what the recogniser writes wrong,
and `iris_intents.alias` is the one function that applies it, before the patterns run: in
`match` (a spoken reply that must match no intent goes through the same function) and, for a
lamp follow-up, in `context_match`. Hermes always gets the
transcript as heard. The file is read once at import, installed beside `iris_intents.py`, and a
missing copy means no aliases.

- `replace`: a word or short phrase and what was said, matched as whole words in any case on
  the normalised utterance: "lamb", "lump" and "laps" for "lamp", "party more" for "party
  mode" (and the same for the other party modes), "chilled", "chilly" and "shill" for "chill",
  and the spellings of Spotify, `hrc` and `ardia`. "lamb", "party more" and the Spotify
  spellings were seen in the journal and in v3's output on saved clips; the "h r c" and
  "are dia" entries are splits a recogniser typically makes of a coined name and are not yet
  seen in saved audio. "play lamb of god" stays a search for "lamb of god": a play by name or
  by artist, and a reminder ("remind me in 5 minutes to feed the lamb" stores "feed the lamb"),
  are intents with free text, always taken from the words as heard, and only an aliased
  command that is not one of those wins ("play some music from sponifier" is play
  music from Spotify).
- `bent`: a whole utterance that is one command with its first sound lost. The entry for "pause
  the music" lists up to three lead words ("yeah", "it", "is", ...), the sounds the recogniser
  wrote for "pause" ("or", "all", "for", "are", "what are", "whyd", "paws", "pose", "pours",
  "position", "positions", "was", "pass", "post", "posts", "pauses", "paused", "pulse", "polls",
  "person", "persons", "puzzle", "puzzles"),
  then an optional "the", "this", "these" or "that" and "song", "songs", "music" or "track" with
  an optional "for me", "please" or "now", or "all", "all the song", "all the songs". It
  matches the whole utterance only, and only while Soloist plays: `match` calls its `playing`
  argument (the relay passes `soloist ctl now`) at most once and only for such an utterance. A
  `heard` or `armed` session runs it only when the words that were said hold a media word
  ("Or the songs." pauses, "or all" does not), not the "music" of the command it was rewritten
  to. The log says `local: a bent pause while music plays`. Nothing else in a longer sentence changes
  ("was all good", "pass the salt", "add this to all songs" go on as before).

The listener's own intent matching (`match_intent` of the `iris-intents` crate) does not read the
table: for an aliased phrase it finds no intent, the relay's matcher decides, and the listener only
misses the early close for it.
The bent-skip rule (`skip_slip` in `iris_voice_relay.py`) is not in the table: it is a word
list with a window, not a whole-utterance pattern. The bent pause ("Or the songs.", "Yeah it is
all songs.", "What are the songs for me?", "Why'd the songs for me?", "All this songs for me.")
is only the `bent` entry above; the relay has no second rule for it, so Soloist is asked
whether it plays once per request.

Handled locally, as the whole utterance (a leading "Iris", "Friday", "okay", "can you",
"please" and a trailing "please", "for me" or "Iris" are ignored; a trailing "Friday" is
not, because it is an everyday word):

- the time ("what time is it") and the date ("what day is it");
- the music player: pause, resume, next, previous, what is playing, volume up and down,
  "volume 40", mute and unmute. When Spotify Soloist is the active Spotify Connect device
  (`soloist ctl status` prints `active device: yes`; the binary is `~/.local/bin/soloist`,
  or `SOLOIST_BIN`), the relay drives it with `soloist ctl` (pause, play, next, prev,
  volume, now). Otherwise it falls back to `playerctl`: the first player whose name
  starts with `spotify`, else playerctl's default. `playerctl` must be installed on the
  box for that path; if it is not, Iris says so. "Louder" and "quieter" move the volume
  by 10 points and post the computed target ("Volume set to 60."), clamped to 0-100.
  Soloist's current volume is read from `soloist ctl now`; on the playerctl path the
  target is computed from the volume before the step, because a player can update MPRIS
  after the command returns. Mute sets the volume to 0 and unmute restores the volume
  from before the mute (50 if none). While the listener has ducked Soloist's volume
  (`.duck` exists, see [The spool directory](data-flow.md#the-spool-directory)) these Soloist commands
  work from the volume it was ducked from: "louder" steps from that value, not from the
  ducked level, an absolute level applies as asked, mute remembers that value for unmute,
  and the relay deletes `.duck` once the command worked, so the listener does not restore
  over his choice;
- "play music", "play some songs from Spotify" and "play": played locally only when a
  track is loaded, on Soloist (`soloist ctl now` shows one) or on a `spotify*` player.
  When Soloist has a track loaded but another device is the active one, Soloist takes
  over: `soloist ctl activate` (the track and its position stay), its own volume is set
  back (activating can carry over the other device's) and then `play`. With no
  track loaded anywhere, Soloist becomes the active device and starts the daylist
  (`IRIS_DAYLIST_URI`, see [iris-voice-relay](config/iris-voice-relay.md#iris-voice-relay)) and the room gets
  "Playing your daylist."; only when that cannot start (Soloist down, the setting empty)
  does the request go to Hermes, whose Spotify tools choose something to play. "Resume" is a transport
  command and may use playerctl's default player when it has a track loaded, and Soloist
  takes over for it the same way;
- "play <name>" ("play Bohemian Rhapsody", "play Yellow by Coldplay on Spotify", "play the
  song Love Story"): the relay looks the name up as a track with `iris_spotify_search.py`,
  run with Hermes's Python so Hermes's `spotify` plugin does the search with its own login,
  takes the first of the top five whose title is the name (else the first; Spotify can rank
  another song first for a bare title) and starts it with `soloist ctl play <uri>`, in about a second and a half
  instead of the two model calls a Hermes run needs. When another device is the active
  one, Soloist takes over first (`soloist ctl activate`, its own volume set back). The
  reply ("Playing Love Story by Taylor Swift.") is posted, not spoken. A name that begins
  with a player word or a choice ("play something", "play it again", "play my ...") or
  that asks for an album, artist, podcast or radio goes to Hermes (a playlist is the next
  command), and so does a request when nothing matched, the search failed, Soloist is down or Hermes's Python
  cannot be found (`track search ...` in the journal, never with the name);
- "play songs by <name>" ("play some music by Queen", "play something by Coldplay", "play
  songs from Portugal the Man on Spotify"): the same, with `iris_spotify_search.py
  --artist`, and Soloist plays the artist (Spotify picks the artist's songs). "My ..." and
  anything naming a playlist, album or radio stay Hermes's;
- "play the playlist <name>" (`play_playlist`): one of his own Spotify playlists, by name, with or
  without the word "playlist" in front ("play from the playlist ABC", "play my road trip
  playlist", "switch to the playlist ABC", "put on the ABC playlist"), and the same with a
  misheard verb ("leave from the playlist ABC": one word that is not stop, pause, skip, next,
  not, don't, no or an action on a playlist); the speech model's "play list" is read as one word
  after the, my, a, from, this and that. "next", "previous", "last" and "another" are no
  playlist name ("switch to the next playlist" is not this intent). The name is matched against
  his playlists, which the relay fetches with `iris_spotify_search.py --playlists`, and the playlist starts on Soloist as a context. The
  matching, the cache and the rule for a request without the wake word are in
  [Music](music.md#playing-one-of-his-own-playlists). The reply ("Playing ABC.") is posted, not
  spoken. When no playlist matches confidently, the list cannot be fetched or Soloist cannot
  start it, a wake or follow request goes to Hermes (its `spotify_playlists` tool) and a request
  without the wake word is dropped;
- timers and reminders: "set a timer for 10 minutes", "a 20 second timer", "timer for an
  hour", "remind me in 15 minutes to check the oven", "remind me to call mom in half an
  hour" (digits or number words up to sixty, then ninety; seconds, minutes or hours; at most
  a day, longer ones are Hermes's). "Cancel the timer" cancels the one set last, "how long
  is left" reads the one due next. Setting one is confirmed aloud ("Timer set for 10
  minutes."); when it is due she says "Your 10 minute timer is done." or "Reminder: check
  the oven." right away, ahead of held-back replies, and posts it. Timers live in the
  relay's memory: a relay restart drops them;
- the lamp ([Lamp](lamp.md#lamp)): "lamp on", "lights off", "turn off the lights", "turn the
  lamp" (`lamp_toggle`: the command with its last word lost; the lamp knows its own state),
  "lamp warm", "make the light red", "lamp default", "lamp brighter", "dim the lights", "lamp 40
  percent", "party mode", "start the party", "disco mode", "change the lamp to chill", "lamp to
  music", "stop the party", "music mode on the lamp". Each needs the word lamp (or lamps),
  light or lights, or a party name (party, disco, chill, rainbow, breathe), in a sentence of
  its own, so nothing here touches the music commands: "party" never starts a playlist,
  "stop" alone still stops speech and "stop the music" still pauses. The phrasings with a verb
  and a mode ("change the lamp to chill", "make the lamp disco") and "lamp to music" are the
  relay's alone (`LAMP_EXTRA`): the listener's early-close grammar has no row for them.
  The relay runs `iris-lamp` (`IRIS_LAMP_BIN`) and says nothing when it works, because the
  light is the confirmation; when the command fails, times out or is missing it says "The
  lamp didn't answer." once. Anything freer ("make it look like a sunset") goes to Hermes,
  which has the `iris-lamp` skill. Right after any lamp, music or timer action a short
  follow-up ("chill", "brighter", "louder", "add five minutes", "stop") needs no repeat of
  the subject: see [Follow-ups and focus](#follow-ups-and-focus);
- "good morning" switches the lamp on in its default look (`iris-lamp preset default`, warm)
  and answers "Good morning, sir."
- "thanks" and "goodbye" get a short spoken reply; "good night" also switches the lamp off
  (`iris-lamp off`; if the lamp does not answer, the reply says so), and "stop", "never mind", "cancel", "shut
  up" and "be quiet" cut off what Iris is saying (the same flag as a barge-in) and say nothing. While a
  request is being worked on, or she is saying its reply, these same words cancel it instead, see
  [Stop and hold](stop-hold.md); this local intent is what runs when nothing of hers is in flight.
- [call mode](call-mode.md): "I'm on a call" (`call_start`) and "call's over" (`call_end`).

Matching is anchored and conservative: a request that names an album or an artist, or a
playlist the list does not hold, or that does anything extra ("pause the music and check the alerts", "why is the music so
loud") is left to Hermes. A local reply is posted to the room like a Hermes reply and
added to the history later runs receive. Music and volume commands (the `QUIET` handlers in
the relay: play, pause, resume, next, previous, volume, mute, unmute, and the lamp) are not spoken: the
music changing says it worked, and only a failure is said aloud. Every other local reply is
spoken at once (it does not wait behind a slow Hermes run, but never overlaps another
reply). Hermes is told the same for music it handles itself (a playlist the local path declined,
or a named track it declined): when the action worked it replies exactly "Done.", which is posted
and never spoken. The journal
shows `local <intent> (<ms> ms)`, and `latency: local first_audio=... path=local ...` once she starts
speaking a spoken reply. "Stop", "pause" and "resume" accept a plural player word ("stop the
songs") and "sto" for "stop", which the speech model writes when the p runs into "the". A
test session (`"test": true`) only logs what would have run and never touches the player
(see [Test sessions](development.md#test-sessions)).

Two rules keep ordinary talk and background audio away from the player:

- **Player word.** The bare words "continue", "next", "skip" and "go back" never match
  alone. They count only with a player word: "continue the music", "next song", "skip this
  track", "go back a song". A bare "play" is a command only in a session whose origin is
  `wake` (a wake phrase was in it); in a `follow` session it goes to Hermes, in a `heard`
  or `armed` one it is dropped. Bare "pause" and "stop the music" match in a `wake` or
  `follow` session.
- **Origin gating.** The listener tags each session with its `origin` (see the spool
  table; a missing or unknown `origin` counts as `heard`, the most restricted, except in a
  hand-written test file). A `wake` or `follow` session carries a wake phrase or came right after one,
  so every local intent is open to it. A `heard` or `armed` session has no wake phrase and
  may be a TV, so locally it runs only the music and volume intents (pause, resume, next,
  previous, what is playing, volume up and down, "volume 40", mute and unmute), and only
  when the text also holds a player or volume word (music, song, songs, track, spotify,
  player, playback, volume, louder, quieter, softer, playlist). "Stop the song" and "volume down"
  run; a bare "pause", "next" or "mute", "what is playing", the time, the date, thanks and
  goodbye do not, and neither does a handler that declines (resume with nothing loaded).
  The lamp commands are not in `HEARD_OK` on purpose: a film or a TV host says "turn off the
  lights", so the lamp answers only to a `wake` or `follow` session, whoever is speaking
  (the lamp is on the list of things other people in the room may do, like the music).
  The session is then dropped: nothing is posted, spoken or remembered, and its json and
  recording are deleted. It never goes to Hermes: the relay's run start refuses a request
  with no wake phrase, also for one that was waiting for a free slot, and logs one line
  without the transcript.

Iris must not trigger herself, so no local reply or clip phrase may match an intent
(the volume reply is "Volume set to 40.", never "Volume at 40."; going back says "Going
back."). `test_intents.py` runs every local reply and the phrases in
`services/iris-voice-relay/phrases/` through the matcher and fails if one matches.

To add an intent, add one row to `INTENTS` in `iris_intents.py` (name, patterns, handler)
and a `do_<handler>` method on `Local` in the relay; the method returns the reply,
`None` for silence, or `DECLINE` to hand the request to Hermes. Add the handler to `QUIET`
when its effect is audible and its reply should only be posted. Add phrases that must match
and near misses that must not to `services/iris-voice-relay/tests/test_intents.py`.
The same table is written once more, in Rust, in `libs/iris-intents/src/grammar.rs` (`TABLE`; see
[Early close](data-flow.md#early-close) and [One grammar, two readers](#one-grammar-two-readers)):
add the row there too. A command that is also the start of a different one ("turn the lamp"
begins "turn the lamp off", "play the song" begins "play the song <name>", "play music" begins
"play music by <artist>") is never closed on early in the listener: the grammar finds these by
trying one and two more words after the finished command (`starts_another` in `grammar.rs`), so
a new row needs no list kept by hand. The relay still runs the short command from the finished
session.

## One grammar, two readers

The phrase grammar is written twice, and the two copies are held equal by running them against
each other. The Python module `iris_intents.py` is what the relay runs today and is the
authority. The Rust crate `libs/iris-intents` is the same grammar for the program that will
replace it; the listener already uses its early-close part to decide that a capture holds a
finished command. The crate has the whole of `iris_intents.py`: the normalisation (`normalize`),
every row with every slot, the alias table (applied twice), the learned aliases (the same file,
reloaded when it changes), `while_playing`, the one-edit repair of a look name and the relay-only
lamp phrasings, the origin rules (`allowed`, `heard_command`, which tests the media word on the
words that were said, the checks of the listener's intent), the follow-ups of
[Follow-ups and focus](#follow-ups-and-focus), `duration_seconds` and `call_minutes`. What is not
in it is what the relay does with an intent: the handlers, the focus bookkeeping and the clock.

- **One alias table.** `aliases.json` is the file `libs/iris-intents/data/aliases.json`. The crate
  embeds it; `services/iris-voice-relay/aliases.json` is a link to it, so the Python module reads
  the same file from the source tree, and the installer's `relay` component copies it from there
  to `~/.local/bin/aliases.json`, as before.
- **One set of phrases.** `libs/iris-intents/tests/fixtures/cases.json` holds the phrase tables:
  what `POSITIVE`, `NEGATIVE`, the heard lists and the other tables of `test_intents.py` used to
  hold, with the expected intent name and arguments of every row, the origin and whether music is
  playing; the rewrites the alias table makes (`aliases`); the phrases a `heard` session runs or
  drops (`heard`, with `playing` for a bent phrase and the intent that runs); and the follow-ups
  of a focus (`context`). `test_intents.py` and `cargo test -p iris-intents` read the same file.
  A phrase that must match, or must not, is added there once, with the answer the Python
  module gives.
- **A parity run.** `services/iris-voice-relay/tests/test_intents_parity.py` generates a corpus
  (every fixture row, every pattern expanded over its alternations, the aliases and bent phrases
  between lead and trail words, near misses, all four origins, random recombinations, case,
  punctuation and unicode, the follow-ups in each focus, the bent phrases heard without a wake
  phrase, every alias key written where its replacement belongs and in pairs, reminders with
  alias words in them, the plural lamp word, the listener's intents, a learned file, an alias
  table of its own and one with no rows, and every assigned code point) and sends it to the
  Python module and
  to `iris-intents-match`, the crate's command, which reads one JSON request per line and prints
  one JSON answer per line. Every answer is compared field by field: name, arguments (an unmatched
  group is null) and the text matched. It skips with a message when the command is not built; CI's
  `rust` job builds it and runs the test after `cargo test`. Run it by hand with
  `cargo build -p iris-intents --bin iris-intents-match` and
  `python3 -I services/iris-voice-relay/tests/test_intents_parity.py`.

A change to either grammar that the other does not follow shows up as a difference in the parity
run. When a pattern changes, change both and add the phrase to the fixture. `iris-intents-match`
is also the quick way to ask what a phrase means:
`echo '{"text": "set a timer for 5 minutes", "origin": "wake", "playing": false}' | iris-intents-match`.

## Learned aliases

`aliases.learned.json` is the machine-written twin of `aliases.json`: whole utterances the
weekly `iris-learn` job found to mean a local command. It is checked last, after every
pattern and the curated aliases have failed, and an entry applies only when its `heard`
equals the whole normalised utterance. The relay stats the file on use and reloads it when
its mtime or size changes, so new entries need no restart. A missing file means no entries;
a malformed one is logged once to stderr (`iris_intents: ignoring ...`) and ignored.

The file lives in the data directory (`IRIS_DATA_DIR`, default `~/.local/share/iris`), not
beside `iris_intents.py`: the commands' directory (`~/.local/bin`) is on `PATH` and holds
programs only. An `aliases.learned.json` that an earlier install left in `~/.local/bin` is
read only while the data directory has none, and `iris-learn` carries its entries into the
data directory the first time it adds or forgets one; the old file is never written, and is
ignored once the new one exists, so it can be deleted.

```json
{"about": "text", "learned": [
  {"heard": "scoop the soul", "to": "skip the song", "while_playing": true,
   "count": 2, "added": "2026-11-27"}]}
```

- `heard`: the normalised utterance (`iris_intents.normalize`: lower case, no punctuation, no
  wake or filler words at either end).
- `to`: a command phrase that `iris_intents.match(to, "wake")` resolves to an intent; an entry
  whose `to` matches nothing is skipped.
- `while_playing`: when true the entry applies only while music plays (the relay's probe is
  called at most once, and only when an entry matched), for any origin; when false it applies
  to `wake` and `follow` sessions only.
- `count` and `added` are for people; the relay ignores them.

`iris-learn` (`tools/iris-learn/`, see its README) writes the file; `iris-learn forget
"<heard>"` removes an entry. `install.sh` never writes or overwrites it.

The weekly job is `iris-learn.timer` (Fridays at 22:00 local time, installed and never
enabled by `install.sh`: `systemctl --user enable --now iris-learn.timer`), which runs
`iris-learn weekly --post`: it reads the week's spooled sessions and the relay journal, finds
the sessions where a wake or follow utterance went nowhere (a clarifying question from
Hermes, an `[IGNORE]`, a drop) and was followed within 90 seconds by a local command, adds
the short ones that recur (two or more times) to `aliases.learned.json`, and posts a
plain-text report to the Matrix room through `IRIS_MATRIX_SEND`. Nothing leaves the box.

## Several commands at once

"Turn on the lamp and skip the song." runs both: a wake or follow request that joins two or
three phrases with "and", "then", "also", "plus" or a comma (`split_compound`) runs every part
locally, when each part is a plain command on its own (`Relay.compound_intents`; the log says
`local: 2 commands in one request`). The parts run one after the other, in the order said, in
one thread. The room gets his words and the recording once, then one `Iris:` line with the
replies together; the history gets one exchange (his sentence, the replies together); each
reply that is not quiet is spoken, in order. When one part is not a command on its own ("turn on
the lamp and tell me a joke", "play rock and roll"), the whole sentence goes the usual way.

When a part's handler declines (a bare "play some music" with nothing loaded; the log says
`local <name> declined`), the other parts still run and only the declined part goes to Hermes,
as his words for that request, behind a note in brackets of the commands that already ran
("Part of the same request already ran locally: turn on the lamp."). Hermes is not asked to do
them again, and its run does not post his words a second time. When every part declines, the
whole sentence goes to Hermes as it was said. The declined part runs after the others, whatever
its place in the sentence. A sentence with a joining word is never taken as a bent skip (the bent pause
matches a whole utterance only): that rule once turned "turn on the lamp and skip the song"
into a bare skip. A heard or armed session is never split, and a request that the focus or the
listener already turned into one intent runs that intent.

## Follow-ups and focus

A short follow-up only means something after the last action: "chill" after "change the lamp
to party mode", "louder" after a song change, "add five minutes" after a timer. The relay
keeps a **focus**: the subject of the last action and when it happened (`Focus` in the relay).

| Focus | Set by | Local follow-ups while it is in force |
|---|---|---|
| `lamp` | any lamp command, whoever sent it: the relay's own, or Hermes with the `iris-lamp` skill, or the shell. The lamp daemon rewrites `~/.local/share/iris/lamp-state.json` on every command (`IRIS_LAMP_STATE`), so that file's mtime is "the lamp was last commanded". | a look ("red", "make it warm", "set it to cozy", "go blue"), a party mode ("chill", "disco", "now chill"), "brighter", "a bit dimmer", "dim", "50 percent", "on", "off", "turn it off", "music mode", "normal", "back to normal", "default"; "stop" when the lamp is in a party or music mode |
| `music` | a local music or volume command (play, pause, next, previous, volume, mute, what is playing) | "another one", "next", "skip", "back", "previous", "up", "down", "much louder", "much quieter"; "stop" pauses |
| `timer` | a timer set, extended, cancelled or asked about | "add five minutes", "five more minutes", "another ten minutes", "cancel it", "how long left" |
| `hermes` | a request that went to Hermes (the shared history already carries what was said) | none; it only takes the focus from an older lamp, music or timer action |

One focus at a time: the most recent action wins (the relay's own last action against the
lamp state file's mtime). It lapses `IRIS_CONTEXT_S` seconds after that action (default 120).
Outside it nothing here applies and the sentence is handled as before.

- **Repeat.** "again", "more", "even more", "a bit more" repeat the last directional step of the
  focus's subject: brighter, dimmer, louder, quieter, next, previous. They do nothing when the
  last step belongs to another subject or the lamp was commanded by someone else since.
- **Stop follows the focus.** In the lamp focus "stop" ends a party or music mode (and only
  then: the state file's `mode` is set and the lamp is on); with a static look, with the lamp
  focus gone, or in the timer focus it keeps its old meaning, cutting off speech. In the music
  focus it pauses. The phrases "stop the party", "stop the music" and "stop the lamp music"
  work anywhere, as before, and "stop" never reaches the lamp when the lamp focus has lapsed,
  whatever else is playing. The follow-up rows run before the listener's early intent and the
  global rows, so "cancel it" in the timer focus cancels the timer, while "cancel that" with no
  focus is still the speech stop.
- **Only wake and follow sessions.** A `heard` or `armed` session may be the TV and never runs a
  follow-up, with or without a focus.
- **A garbled follow-up is asked about, not dropped.** In the lamp, music or timer focus a wake
  or follow session of one to three words that matches nothing ("I'm", "See it's it.") is not
  sent to Hermes, which would answer `[IGNORE]`: Iris says one short line, "Which light
  setting?", "Louder or quieter?" or "Sorry, what about the timer?", and the follow window
  opens for the repeat. A text that starts like a question or a request ("what", "tell",
  "play", "set", "yes", ...) still goes to Hermes, and so does anything longer, or anything
  outside a focus.
- **Lamp mishearings.** "Lamps" is a lamp name itself ("turn on the lamps" runs). The words
  the recogniser writes for a lamp command are rows of [the alias table](#spoken-word-aliases),
  like every other misheard word: "lamb", "lump" and "laps" for lamp, "party more" (and "disco
  more", "chill more", "rainbow more", "breathe more") for the mode, and "chilled", "chilly" and
  "shill" for chill ("Change the lamb to party more." runs). While the lamp is the focus the
  follow-up is read through the same table. Two mishearings in one phrase ("chilly more") are
  both repaired, because the table is applied twice. What the matcher does in code is only a
  rule, not a list: a word of five or more letters one edit away from a look or party mode name
  ("sunsat", "lavander", "brightter") is read as that name only when exactly one name fits, and
  only with the word lamp, lamps or light(s) in the text or while the lamp is the focus. Plain
  words one edit from a name ("light", "right", "while", "child") are never turned into one, and
  nothing is loosened for any other command.
- **History.** Every local action, follow-ups and the questions above included, goes into the
  history the next Hermes runs receive (`record_local`). The lamp's handlers return a plain
  statement ("Lamp in chill mode.", "Lamp brighter.", "Lamp party mode off.") that is posted and
  remembered but not spoken, so a later free-form request ("set it back to what it was before
  the party") has something to work from.

The matching lives in the relay (`CONTEXT_ROWS` and `context_match` in `iris_intents.py`, and
`context_match` in `libs/iris-intents/src/context.rs`, held equal by the parity run): it needs the
focus, which the listener does not have, so the listener's early close and its port of `INTENTS`
are unchanged. The repaired lamp phrases are the same lamp rows read on the
repaired text, and the listener's own exact match of an unrepaired phrase still works.

# Music

Iris plays music on a headless Spotify Connect speaker called **Iris**: Spotify Soloist,
Spotify's official headless Connect client, playing to the default sink, the EMEET,
whose echo cancellation keeps the music out of the mic. It runs as the user service
`soloist.service` (`deploy/voice/soloist/soloist.service`). Hermes picks and plays music through
its official `spotify` plugin (the Spotify Web API; playback needs Premium), and the
relay's local fast path pauses, skips, changes volume and starts a track by name through
`soloist ctl`, the command line of the running Soloist daemon (the name is looked up by
`iris_spotify_search.py`, which uses the same plugin and login, see
[The local fast path](fast-path.md#the-local-fast-path)). Soloist has no MPRIS, so `playerctl` cannot
see it; the relay checks `soloist ctl status` for `active device: yes` on each music
command and falls back to the `playerctl` path otherwise; "play" and "resume" with a track
loaded in Soloist make it the active device first (see
[The local fast path](fast-path.md#the-local-fast-path)). The desktop Spotify app is not used for this: the box logs in
automatically, so the GNOME login keyring stays locked and the app waits on its password
prompt.

spotifyd 0.4.2 was dropped: Spotify blocks the audio keys that librespot-based clients
need, so playback fails with "Audio key response timeout" (librespot issue #1649).

Once per machine:

1. Install the binary. `soloist-update` (installed by `deploy/voice/install.sh soloist`) does
   this, or by hand:
   `curl --fail --location -o soloist.tar.gz https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz`,
   `tar -xzf soloist.tar.gz`, `install -m 755 soloist ~/.local/bin/soloist`. A Soloist
   build expires 90 days after its build date and then exits with code 10, so keep it
   current: `soloist-update.timer` re-runs the update daily, and `soloist.service`
   does not restart on exit 10. The updater installs a new build at once but restarts
   the running service only when nothing is playing (it reads `soloist ctl now`); while
   a track plays the restart waits for the next daily run, so an update never cuts a
   song. `tests/soloist-update-test.sh` checks that against stub commands.
2. `deploy/voice/install.sh soloist` installs the units and helpers; it never enables them.
3. Store the API key from the "Soloist API Key" page of the Spotify for Developers
   dashboard in `~/.config/soloist/soloist.env` as `SOLOIST_API_KEY=...`, mode 0600.
   The `soloist-set-key` helper writes it without showing the key, or create the file
   by hand. The unit does not start without that file.
4. `systemctl --user enable --now soloist soloist-update.timer soloist-watchdog.timer`.
5. Pair once: in a Spotify app on the same network, pick the device **Iris**.
6. `hermes plugins install spotify --enable`, then `hermes tools enable spotify
   --platform api_server` (and `matrix`, `cli`).
7. Create a Spotify developer app (Web API, redirect URI
   `http://127.0.0.1:43827/spotify/callback`) and run
   `hermes spotify login --client-id <id>`; approve in the browser on the box.
   `hermes spotify status` shows the login.

Check the daemon with `soloist ctl status` (running, logged in, active device) and
`soloist ctl now` (the track, its state and the volume). The relay uses these `soloist ctl`
commands: `status`, `now`, `play`, `play <uri>`, `pause`, `next`, `prev` and `volume <0-100>`.
Soloist restores its login once, at start, and stays running logged out when that fails,
so `soloist.service` first waits (up to 120 s) for Spotify's name to resolve: without
that wait, a reboot left it logged out and Hermes got "no active playback device". If
`soloist ctl status` shows `logged in: no`, `systemctl --user restart soloist`.

Soloist can also hang while its process stays alive: after a Wi-Fi drop it deadlocked,
`soloist ctl status` stopped answering, Spotify dropped the device **Iris** from the
account's device list, and `Restart=on-failure` never fired. `soloist-watchdog.timer`
runs `soloist-watchdog` (`deploy/voice/soloist/soloist-watchdog.sh`) every 2 minutes. It
asks `soloist ctl status`, killed after `SOLOIST_WATCHDOG_TIMEOUT_S` (10 s); no answer, an
error or `logged in: no` is a failed check, and `SOLOIST_WATCHDOG_FAILS` (2) failed checks
in a row restart `soloist.service`. It checks nothing while the service is not active or
during the first `SOLOIST_WATCHDOG_GRACE_S` (90) seconds after it started. A hung Soloist
ignores SIGTERM, so `soloist.service` sets `TimeoutStopSec=20` to kill it sooner. Read what
it did with `journalctl --user -u soloist-watchdog`; `soloist-watchdog --dry-run` checks
without restarting. `tests/soloist-watchdog-test.sh` checks it against stub commands.

Every run also carries the local time and date (`NOW_NOTE`: "It is now <day date year,
hh:mm zone>", with an instruction to answer questions about the time, the date or the day
from it, without a tool): a sentence at the end of the instructions, or a bracketed note
in the input while the warm session is on. Without it Hermes ran `date` in a terminal for
"what's the time", which cost a tool round trip and the terminal progress clip.

The player's state comes with each new request too: one line, `Music: playing "<title>" by
<artist>.` or `Music: paused.`, and nothing when there is no player or it cannot be read
(`Local.music_line`). A Hermes run gets it as a bracketed paragraph of its input in either
mode (never in the instructions, so their prompt cache holds), and the fast tier gets it in
its bracketed line. The title and artist have brackets and line breaks stripped and are cut
short. The line is read through the same backend choice as a music command (Soloist when it
is the active device, else `playerctl`) with a one-second limit per player command, and it is
reused for a few seconds, so a burst of requests asks the player once. A failure gives no
line and never holds up the request. With the line, "pause songs" heard as "puzzle songs"
is read as a pause, not a search for a playlist of that name.

The relay tells Hermes (`INSTRUCTIONS` in the relay) that a TV may be on, that "Friday" is
another name for her (and that she never starts a reply with the word, so her own voice
cannot wake her), and to play on the Spotify Connect device of the desk speaker unless
he names another device or something is already playing elsewhere. That device is given by its id from `SOLOIST_DEVICE_ID_FILE`
(default `~/.local/share/soloist/.device_id`; the relay only reads the file), or by the
name Iris when the file is missing or unreadable as one plain token. For a named song the
local path declined (or a playlist, album or artist), the instructions give Hermes the
exact `tool_call` path, so it does not search for tools or describe them: one call to `spotify_search` (the query, `types` of `track`, `limit` 1),
then one to `spotify_playback` with `action` `play`, the first track's URI and the
`device_id`. Music therefore takes two model calls. With no id file the instructions tell
it to look the id of the device named Iris up with `spotify_devices` first. It never just
resumes.

## Playing one of his own playlists

"Play from the playlist ABC", "play my road trip playlist" and the other phrasings of
[the local fast path](fast-path.md#the-local-fast-path) start one of his Spotify playlists
without a Hermes run. The relay fetches the list of his playlists by running
`iris_spotify_search.py --playlists` with Hermes's Python (one JSON line, `name` and `uri`
of every playlist of the logged-in user, paged until the total) and keeps it in memory for
`IRIS_PLAYLIST_CACHE_S` seconds. A name that matches nothing fetches the list again, once
a minute at most, so a playlist made a moment ago is found. The match is by score, not by
equality, because the speech model writes a short or odd name by its sound ("chr c" for an
acronym):

- both sides are compared in a plain form (lower case, accents, punctuation and emoji gone,
  the number words zero to twenty as digits);
- the digits of the two must be the same sequence, or the name scores 0: "daily mix three" is
  not "Daily Mix 1", "chill 3" not "Chill 2", "top ten" not "Top 50" and "party 2019" not
  "Party 2025"; a query with no digits does not match a name that has some, and the other way
  round;
- the best of two similarities counts: the spelling and a crude sound key (vowel runs as
  one vowel, doubled letters as one, "ch", "ck" and "c" as "k", "z" as "s", no "w");
- a name that looks like an acronym (two to five letters, all capitals or no vowel) is also
  compared as its letters spoken ("aitch ar see") and spelled ("h r c");
- the query equal to the name scores 1.0 and the query as whole words inside a longer name at
  least 0.9;
- the name said exactly (the plain forms are equal) wins outright, with no lead needed: "chill"
  beside "Chill 2", "workout" beside "Workout Mix", "top five" beside "Top 5" and "Top 50". Two
  playlists with that exact name are one name to the voice, and the first is taken;
- otherwise the best name is taken when it scores at least 0.70 and leads the next one by at
  least 0.05 (0.02 when both hold the query as whole words, so "orbit" is the short name and not
  every longer name with it in);
- a query of one character, and a name of one character ("I", "U"), match exactly only: "eye"
  does not start a playlist called "I".

The words of the request are not names: a misheard verb in front of "from the playlist" is one
word that is not a transport word, a no or an action on a playlist (not stop, pause, skip, next,
not, don't, no, add, remove ...), and "next", "previous", "last", "another" and "the next" name no
playlist, so "switch to the next playlist" is the player's, never a playlist called "next". The
speech model's "play list" is read as one word after the, my, a, from, this and that.

No match, no list (no Hermes login, no network) or a Soloist that cannot start it declines
the command: a wake or follow request then goes to Hermes, which has `spotify_playlists`.

**Without the wake word.** A playlist request is a command that names free text, so a
session without a wake phrase (origin `heard` or `armed`; maybe the TV) runs it only inside
a music context: a wake or follow session ran a music command (play, play by name, artist or
playlist, resume, next, previous) in the last `IRIS_MUSIC_CONTEXT_S` seconds, or Soloist is
playing now. The listener lets such a request through as `heard` when it holds "playlist"
(or "play" "list" after the, my, a, from, this or that, which the speech model writes) and is up to four words
longer than `HEARD_MAX_WORDS`, because the name is free text. Outside the context the relay
drops it, as it drops any other command that is not a music or volume one. Inside it, the
request is first scored by [the voiceprint gate](voiceprint-gate.md#when-a-session-is-judged)
(`reason=no-wake`) and must be his voice, at `IRIS_VOICEPRINT_MIN`; no answer from the scorer
drops it, so a TV line cannot start one of his playlists.

**A known limit.** The listener routes a session `heard` only when it holds a media word, and
the wake-free judge (the relay's check of speech that holds her name anywhere, with no wake
word) never sees that session. If the relay drops it (no
music context, a voice that is not his, no match), nothing else picks it up: the request is
lost, and only a wake word or a follow-up window reaches Hermes with it.

## Ducking the music

When she is woken while Soloist plays, the listener turns the music down so the next words are
heard over less of it, and gives it back once the exchange is over. It happens in the listener
(`DUCK`, on by default; it needs `SPOOL_DIR`) and never in the audio loop: a worker thread runs
`soloist ctl now --json` and `soloist ctl volume`, each killed after 2 s, and a failure is
logged once (`DUCK failed (...)`) and never stops the listener.

- **When.** On a bare wake (`WAKE ... (waiting for command)`), and when a `wake` or `follow`
  session is spooled whose text the relay's matcher would not run locally (it goes to the
  models, so ducking holds while she thinks and replies). The listener asks the matcher
  (`relay_intent`) itself whatever `EARLY` is, so this does not depend on the `intent` key,
  which `EARLY=0` leaves out. A session the matcher would run (a local command such as the time
  or the volume) is not ducked. Neither is anything a weak wake opened (a sound-alike such as
  "here it is" or "eris", in a quiet room or a busy one: the TV, a call or a stray phrase, see
  [Where her name stands](wake.md#where-her-name-stands)), and a bare weak wake ducks nothing
  either. Only her name (and "Friday") turns the music down.
- **Only this box's music.** When the account plays on another device (a laptop in an office),
  `soloist ctl now` reports that device's state and `soloist ctl volume` would turn it down, so
  nothing is ducked unless Soloist itself is the active device.
- **How.** If Soloist is the active Spotify Connect device (`is_active` in `soloist ctl now
  --json`), is playing at more than `DUCK_LEVEL` percent and this listener has not ducked it
  already, the listener writes the volume it has to `SPOOL_DIR/.duck`, checks that
  the file is still there, then runs `soloist ctl volume <DUCK_LEVEL>` and logs
  `DUCK from=<n> to=<level>`. If the call fails (a timeout can come after the daemon applied
  it) the real volume is read: at `DUCK_LEVEL` the duck stands and the record is kept, anywhere
  else the record is deleted and `DUCK failed (<reason>)` is logged.
- **Giving it back.** Twice a second the listener checks that no wake or follow session is
  open, no follow or answer window is open (or covers the start of the open capture), and the
  relay has neither `.speaking` (she talks) nor `.pending` (a request is in flight). A capture
  with no wake phrase outside any window (lyrics, the TV) does not count, or the hold would
  hardly ever start while music plays. After `DUCK_HOLD_S` of that in a row, or after
  `DUCK_MAX_S` whatever is going on, it reads the original from `.duck`, reads the volume again
  and runs `soloist ctl volume <original>`, but only if the volume still is `DUCK_LEVEL`
  (within one point, which covers the player rounding it) and `.duck` still exists: if someone
  changed it meanwhile it is left alone (`UNDUCK skipped (volume changed)`). Then `.duck` is
  deleted, and not before: if the player cannot be reached (`ctl now --json` times out) the
  duck and the record stay, `UNDUCK failed (<reason>)` is logged once and the restore is tried
  again after 1, 2, 4, 8 and 16 s. After 6 failed tries `UNDUCK gave up (<reason>), .duck kept`
  is logged and the duck is let go with the record on disk; the next wake that finds the music
  still at `DUCK_LEVEL` takes it over, and a restart puts it back.
- **Another device playing.** The volume is only set while Soloist on this box is the active
  device. If `ctl now --json` reports another device (`is_active` false) at restore time, at
  start or at the next wake, nothing is set and nothing is logged: the duck and `.duck` stay, and
  the player is asked again every 5 s. Those looks are not failed tries, so they never count
  toward the 6 and never give up. Once the desk plays again at `DUCK_LEVEL` the volume goes
  back; at another volume `UNDUCK skipped (volume changed)` is logged and the record goes. A
  kept record is not taken over by a wake while another device is active, whatever its volume.
  If the desk never plays again the record stays until the relay applies a volume command of
  its own or the next start.
- **The relay's own volume commands.** When the relay applies a volume command ("volume to 40")
  it deletes `.duck`; the listener sees the file gone and forgets the duck without touching the
  volume. A command that lands between the listener writing `.duck` and setting the volume is
  caught by the second look at the file; what is left is the moment from that look to the
  player taking the volume (up to 2 s, normally milliseconds) and the relay's gap between
  applying a command and deleting the file, in which his volume can still be overwritten.
- **Restarts and the end.** A `.duck` left over from an earlier run (the listener restarted
  mid-duck) is handled at start as above, with `DUCK` on or off: the volume goes back if it
  still is `DUCK_LEVEL`, and the file is deleted (a failed try is retried like any restore). When
  the input ends (`EOF`, exit 0) the listener gives the volume back before it exits, waiting at
  most 2 s. A crash, a kill or the stop of the unit (SIGTERM) does not: the unit is
  `Restart=on-failure`, and the next start does it from `.duck`.

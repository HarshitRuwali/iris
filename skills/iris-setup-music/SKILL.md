---
name: iris-setup-music
description: Sets up music by voice on the box: the Spotify Soloist speaker named Iris, its updater and watchdog, and Hermes's Spotify login. Use when the person wants to say "play Bohemian Rhapsody" or "pause" and has a Spotify Premium account.
---
# Music by voice (Soloist and Spotify)

The box plays music on a headless Spotify Connect speaker named **Iris**: Spotify Soloist, run as the user service `soloist.service`, playing to the box's default audio output. When this part is done the person can say "Iris, play Yellow by Coldplay", "pause", "next", "volume 40" or "play some music by Queen", and the song starts on the speaker. The local commands (pause, next, volume, play a named track) drive Soloist directly with `soloist ctl`; the track lookup and anything freer ("play my chill playlist") go through Hermes's `spotify` plugin and the person's Spotify login. This part needs the voice loop (`listen`, `tts` and `relay` components, owned by the other setup skills) to be usable by voice, and the Hermes gateway for the free-form requests. It can be set up before the voice loop; the check at the end then uses `soloist ctl` and the person's Spotify app only.

Follow the ground rules in `skills/iris-setup/RULES.md`.

What the person gets: music on the desk speaker by voice. What it needs: a Spotify **Premium** account (the docs say playback needs Premium), a Spotify for Developers account with access to the Soloist API key page, an x86_64 Linux box (the update script downloads the `x86_64` build only) with PipeWire's PulseAudio service (`pipewire-pulse.service`, the unit orders itself after it), and a speaker set as the box's default audio output (Soloist plays to the default sink). Skip this whole part when the person has no Spotify Premium account or does not want music.

Where Soloist comes from, as the repo states it: `docs/voice/music.md` calls it "Spotify Soloist, Spotify's official headless Connect client". `deploy/voice/soloist/soloist-update.sh` downloads it from `https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz`, and the API key comes from the "Soloist API Key" page of the Spotify for Developers dashboard. **The repo does not say how a person gets access to that page or the download, whether either is open to everyone, or under which terms.** If the download or the page is not available to the person, stop this part and say so; do not look for another build. Soloist builds expire 90 days after their build date (the process then exits with code 10), which is why the updater exists.

## Ask the person

Ask all of these in one round.

1. **Do they have Spotify Premium, and do they want music by voice?** If no: skip this skill and say so in the report.
2. **The Soloist API key** (secret). Why: `soloist.service` passes it to Soloist (`--api-key`). Where they get it: the "Soloist API Key" page of the Spotify for Developers dashboard (https://developer.spotify.com/, signed in with their own account). Stored in `~/.config/soloist/soloist.env` as `SOLOIST_API_KEY=...`, mode 0600. Take it through your harness's private input (a file or secret reference), never in plain chat, never on a command line.
3. **A Spotify developer app for Hermes's login.** Why: Hermes's `spotify` plugin searches and controls playback through the Spotify Web API with the person's own app. They create it in the same dashboard ("Create app", type Web API) with exactly this redirect URI: `http://127.0.0.1:43827/spotify/callback`. What you need back: the app's **Client ID** (not a secret, the login uses PKCE and no client secret; example: a 32 character hex string). Stored by Hermes in its own login store, not by this repo.
4. **A moment at a browser on the box** for the Spotify login approval (step 9), and **a Spotify app on a phone or computer on the same network** to pick the device "Iris" once (step 8). Say when you will need each.
5. **Which speaker**, only when the box's default output is not the speaker Iris replies on (see Check first): Soloist plays to the default output, so the person picks it in their system sound settings.

## Needs root

Nothing. Soloist, its helpers and its units all install under the person's home (`~/.local/bin`, `~/.config/systemd/user`, `~/.config/soloist`). The tools the scripts call (`curl`, `tar`, `getent`, `systemctl`) must exist; check with `command -v curl tar getent systemctl`. If `systemctl --user cat pipewire-pulse.service` fails, PipeWire's PulseAudio service is missing: that is a system package the repo does not name. Look up the package for the person's distribution (on Debian-family systems `apt-cache policy pipewire-pulse`), list the exact install command to the person once, and run it only after their yes.

## Check first

Run these and skip what is done.

```
ls -l ~/.local/bin/soloist ~/.local/bin/soloist-update ~/.local/bin/soloist-set-key ~/.local/bin/soloist-watchdog
```
Any "No such file": the install component (step 1) or the binary (step 3) is missing.

```
~/.local/bin/soloist --version
```
A line like `soloist 2.0.0.4 build ... (20261204) ...` means a binary is installed. The date in the parentheses is the build date; the build expires 90 days later.

```
ls -l ~/.config/soloist/soloist.env
```
A file with mode `-rw-------` means the key is stored (do not print it). Missing: step 4.

```
systemctl --user is-enabled soloist.service soloist-update.timer soloist-watchdog.timer
systemctl --user is-active soloist.service
```
`enabled` three times and `active` mean the units are on. `soloist.service` stays `inactive` with a skipped condition until `~/.config/soloist/soloist.env` exists.

```
~/.local/bin/soloist ctl status
```
Good: `soloist: running`, `logged in: yes`. `logged in: no` means not paired yet (step 8) or the login did not restore (see "When it goes wrong"). "active device: no" is normal while nothing plays there. Only `logged in: yes` is a string the repo relies on (the watchdog looks for it, `deploy/voice/soloist/soloist-watchdog.sh`); the other lines of Soloist's and Hermes's output quoted in this skill come from one installed copy, not from this repo, and may differ in another version.

```
hermes plugins list
hermes spotify status
```
The first should show a `spotify` row with status `enabled` (the table wraps long descriptions, so look at the first column); the second prints `spotify: logged in` when the Hermes login is done, `spotify: logged out` otherwise.

```
wpctl inspect @DEFAULT_AUDIO_SINK@ | grep -E 'node.name|node.description'
grep '^IRIS_SINK=' ~/.config/iris/env
```
The first names the box's default output (PipeWire's `wpctl`), which is where Soloist plays; the second is the speaker Iris's replies play on (`iris-setup-site`). When the two `node.name` values differ, music and replies come out of different speakers: tell the person, and let them pick the default output in their system sound settings (the repo has no setting that points Soloist at another sink). If `wpctl` is missing, ask the person which speaker is selected in the system sound settings.

```
hermes tools list --platform api_server | grep -i spotify
```
`✓ enabled  spotify` means the toolset is already on for the voice runs (`api_server`); no line or `disabled` means step 7.

## Steps

1. **Install the component.** From the checkout (clean `master`, see RULES.md), first the dry run, then the real run:
   ```
   deploy/voice/install.sh --dry-run soloist
   deploy/voice/install.sh soloist
   ```
   Good: the dry run prints `+ install ...` (or `unchanged`) per file and changes nothing; the real run prints one `installed` or `unchanged` line per file for `soloist-set-key`, `soloist-update`, `soloist-watchdog` (in `~/.local/bin`) and the five units `soloist.service`, `soloist-update.service`, `soloist-update.timer`, `soloist-watchdog.service`, `soloist-watchdog.timer` (in `~/.config/systemd/user`), then `systemctl --user daemon-reload` when a unit changed. It never enables or starts a unit. Component source: `deploy/voice/components/soloist.sh`.

2. **Check the relay's track search helper.** The relay's "play <name>" shortcut runs `~/.local/bin/iris_spotify_search.py`, which the `relay` component installs (`iris-setup-voice`). If `ls ~/.local/bin/iris_spotify_search.py` fails, the core is not finished; music still works without it (a named track then goes to Hermes, two model calls instead of one).

3. **Install the Soloist binary.** `soloist-update` downloads the latest x86_64 build, installs it to `~/.local/bin/soloist` when the version differs, and restarts `soloist.service` only when it is active and no track is playing.
   ```
   soloist-update --dry-run
   soloist-update
   ```
   `--dry-run` downloads and compares and changes nothing (it prints `installed: none` the first time, then `latest: soloist ...` and `dry run: would install the latest build and restart soloist once nothing is playing`). The real run prints `installed`, then `soloist.service is not running; nothing to restart` the first time. If `curl` fails (HTTP error or no network), the download or the CDN is not available from this machine; see the note above on where Soloist comes from and stop.
   Then `~/.local/bin/soloist --version` must print a version line.

4. **Store the Soloist API key.** `soloist-set-key` prompts for the key without showing it and writes `~/.config/soloist/soloist.env` (mode 0600, through a temporary file and a rename). It reads the first line of standard input, so feed it from the private file your harness gives you instead of typing it. Add a line break after the file's content: the script runs under `set -e` and its `read` fails at the end of input when the key has no line break after it, which ends the script with exit 1 and no message, nothing saved (`deploy/voice/soloist/soloist-set-key.sh`):
   ```
   { cat /path/to/the/private/key-file; echo; } | soloist-set-key
   ```
   Good: it prints `Saved. Start or restart the speaker: systemctl --user restart soloist`. Check `ls -l ~/.config/soloist/soloist.env` shows `-rw-------`. A first line that is empty prints `No key entered; nothing changed.` and exits 1; an exit 1 with no message means no line break reached it. Delete the private key file your harness made once this succeeds, if the harness does not do it. If the person would rather type the key themselves, tell them to run `soloist-set-key` in a terminal on the box and paste it.

5. **Enable the units.** One command, once:
   ```
   systemctl --user enable --now soloist soloist-update.timer soloist-watchdog.timer
   ```
   Good: `Created symlink` lines and no error. `soloist.service` waits up to 120 s for Spotify's name to resolve before it starts Soloist (so it can take that long after a boot, and `systemctl` returns only when it has started, up to its 180 s start timeout). The update timer runs daily with up to 1 hour of random delay; the watchdog timer starts 5 minutes after boot and then runs 2 minutes after each run. Do not restart the two timers later to "apply" a change; `systemctl --user daemon-reload` is enough.

6. **Check the daemon.**
   ```
   systemctl --user is-active soloist.service
   ~/.local/bin/soloist ctl status
   ```
   Good: `active`, and `soloist: running`, `ws: listening on 127.0.0.1:<port>`. `logged in: no` is expected until the pairing in step 8.

7. **Enable the Spotify toolset in Hermes.** Install the plugin and enable its tools for the three platforms the repo names:
   ```
   hermes plugins install spotify --enable
   hermes tools enable spotify --platform api_server
   hermes tools enable spotify --platform matrix
   hermes tools enable spotify --platform cli
   ```
   Good: no error from each. `hermes plugins install --help` shows `--yes-deps`, which answers the plugin's Python dependency question yourself; add it only if the install stops to ask and nobody can answer. These commands are the ones `docs/voice/music.md` (step 6) and the component's next steps give; `docs/voice/install.md` adds that the toolset is enabled by hand and nothing in the repo sets or checks it. A plugin loads when the gateway starts, so the gateway is restarted once, at the end of this skill (step 12), not here.

8. **Pair the speaker once.** Ask the person to open a Spotify app on a phone or computer on the **same network** as the box, and pick the device **Iris** in the device list. Then:
   ```
   ~/.local/bin/soloist ctl status
   ```
   Good: `logged in: yes`. If **Iris** is not in the device list, see "When it goes wrong". The repo does not describe the pairing beyond "pick the device Iris once" (`docs/voice/music.md`, step 5); Soloist's own `--pair` option ("Authenticate via Connect and exit") exists in `soloist --help` but the repo's unit does not use it.

9. **Log Hermes in to Spotify.** The person's Client ID from "Ask the person" goes in; the person approves in a browser on the box (the redirect is `http://127.0.0.1:43827/spotify/callback`, a loopback address, so the browser must run on the box or reach it through a port forward):
   ```
   hermes spotify login --client-id <the client id>
   ```
   Add `--no-browser` to have the URL printed instead of opening a browser (from `hermes spotify --help`); give the person the URL and wait. `--timeout SECONDS` bounds the wait for the callback. Good: afterwards `hermes spotify status` prints `spotify: logged in` and a `redirect_uri` line equal to `http://127.0.0.1:43827/spotify/callback`.

10. **Check that the track lookup works** (this is the relay's own helper, run with Hermes's own Python; it reads the login but copies no token). Find Hermes's Python the way the relay does, then search:
    ```
    py=$(python3 -I -c '
import glob, json, os
home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
files = sorted(glob.glob(home + "/installs/*/facts.json"), key=os.path.getmtime)
for f in reversed(files):
    venv = json.load(open(f))["packages"]["venv"]["environment"]
    py = os.path.join(venv, "bin", "python")
    if os.access(py, os.X_OK):
        print(py)
        break
')
    "$py" -I ~/.local/bin/iris_spotify_search.py bohemian rhapsody
    ```
    Good: one JSON line with `uri`, `name` and `artist`. `{}` means Spotify found nothing; an error on stderr and exit 1 (`Hermes spotify plugin not importable`, `spotify search failed`) means the plugin or the login is not working (see below). The relay runs the helper the same way (with `-I`) but skips a `facts.json` it cannot read, which this short snippet does not; `HERMES_PYTHON` overrides the lookup in the relay (when it is set but not executable, the relay gives up instead of looking further).

11. **Try it by hand.** Tell the person first, since it makes sound: in the Spotify app, play any song on the device **Iris**. Then `~/.local/bin/soloist ctl now` should print the track, a second line starting `playing | ...` and the volume.

12. **Restart the gateway once, then try by voice.** The `spotify` plugin and toolset load when the gateway starts. Restart it once, when no voice run is in progress (`journalctl --user -u iris-voice-relay -n 5 --no-pager` shows nothing from the last few seconds):
    ```
    systemctl --user restart hermes-gateway
    ```
    Then by voice (needs the listener, speech server and relay running): "Iris, pause", "Iris, play Bohemian Rhapsody", and something only Hermes can do, "Iris, play my liked songs".

## Verify

All of these must hold; report what each printed.

```
~/.local/bin/soloist --version
systemctl --user is-active soloist.service
systemctl --user is-enabled soloist.service soloist-update.timer soloist-watchdog.timer
~/.local/bin/soloist ctl status
soloist-watchdog --dry-run
soloist-update --dry-run
hermes spotify status
```
Done when: the version prints; `soloist.service` is `active`; the three units are `enabled`; `soloist ctl status` shows `logged in: yes`; `soloist-watchdog --dry-run` prints `soloist ok` (right after a start it prints `soloist.service started Ns ago; checking from 90s`, which is also fine; wait and run again); `soloist-update --dry-run` prints `up to date`; `hermes spotify status` prints `spotify: logged in`.

The speaker showing up in Spotify: the repo has no command that lists the account's Spotify devices. The check is the person's own Spotify app showing a device named **Iris** (and being able to play to it, step 11). Spotify drops the device from the list when Soloist hangs (see the watchdog below), so "Iris is missing from the list" is the symptom to look for. Say plainly in the report that this one check rests on the person's confirmation.

By voice, once the voice loop runs: "Iris, what's playing" and "Iris, volume 40" are local commands that need Soloist to be the active device (`soloist ctl status` prints `active device: yes` while it is).

## Tell the person

- What works: the speaker **Iris** is a Spotify Connect device; by voice they can say "play <song>", "play some music by <artist>", "play music" (starts their daylist when nothing is loaded, `IRIS_DAYLIST_URI`), "pause", "resume", "next", "previous", "what's playing", "volume up", "volume 40", "mute". Playlists, albums, podcasts and anything freer go to the Hermes agent, which uses the same login.
- What runs by itself: `soloist-update.timer` checks for a new Soloist build daily and restarts the speaker only when nothing is playing (a build otherwise expires 90 days after its build date); `soloist-watchdog.timer` checks every 2 minutes that Soloist answers and restarts it after 2 failed checks in a row. `journalctl --user -u soloist-watchdog` shows what the watchdog did.
- What they may notice: the music is turned down when Iris is woken and given back after the exchange (the listener's ducking, on by default, described in `docs/voice/music.md`).
- What was skipped or still needs them: anything from the Check first list that was already done; the key file you removed. If the Soloist download or API key page was not available to them, say that this part is not set up and why.

## When it goes wrong

- **`soloist.service` is inactive and `systemctl --user status soloist` shows a skipped condition.** The unit has `ConditionPathExists=%h/.config/soloist/soloist.env`; the key file is missing. Do step 4, then `systemctl --user restart soloist`.
- **`soloist ctl status` shows `logged in: no`.** Not paired yet (step 8), or Soloist started before the network was up: it restores its login once, at start, and then stays running logged out. The unit waits up to 120 s for `apresolve.spotify.com` to resolve, so after a boot give it that long, then `systemctl --user restart soloist`. The watchdog restarts it by itself after 2 failed checks (about 4 minutes) when the service has been up longer than 90 s.
- **`soloist ctl status` hangs or gives no answer.** Soloist can deadlock while its process stays alive (seen after a Wi-Fi drop); Spotify then drops the device **Iris** from the account's device list. The watchdog restarts it. By hand: `systemctl --user restart soloist` (the unit kills a process that ignores SIGTERM after 20 s).
- **Soloist exits with code 10 and does not come back.** The build expired (builds last 90 days) and the unit does not restart on exit 10. Run `soloist-update`, then `systemctl --user restart soloist`. If the update timer was not enabled, enable it (step 5).
- **The device Iris is not in the Spotify app's list.** The phone or computer must be on the same network as the box, `soloist ctl status` must say `running`, and the API key must be right (re-run step 4 with the correct key, then `systemctl --user restart soloist`). `journalctl --user -u soloist -n 50` shows why Soloist refused. The repo does not document Soloist's own error messages.
- **No sound.** Soloist plays to the box's default sink. the `wpctl inspect` command in Check first names it; set the speaker as the default output in the system sound settings. The repo does not document how to point Soloist at another sink (`soloist --help` lists `--audio-device`, and the unit does not use it).
- **"play <name>" goes to Hermes instead of starting at once**, or the journal says `track search ...`. `iris_spotify_search.py` failed: no Hermes login (`hermes spotify status`), no network, the plugin changed, or Hermes's Python cannot be found. Run step 10 by hand to see the error. This is not fatal: Hermes handles the request with two model calls.
- **Hermes says "no active playback device".** Soloist was logged out or not running when Hermes asked; see the `logged in: no` entry. After a restart, the Spotify side can take a moment to list **Iris** again.
- **`soloist-update` fails at the download.** The CDN URL is `https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz`; check the box's network (`curl --fail --location --silent --show-error --head <url>`). On a non-x86_64 machine this part does not work: the repo only fetches the x86_64 build.
- **The desktop Spotify app.** Do not use it for this: the box logs in automatically, so the GNOME login keyring stays locked and the app waits on its password prompt (`docs/voice/music.md`).
- **`spotifyd`.** It was dropped: Spotify blocks the audio keys that librespot-based clients need ("Audio key response timeout"). Do not install it as a substitute.

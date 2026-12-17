---
name: iris-setup-site
description: Owns `~/.config/iris/env`, the file of settings that name this person's own machine and home, which the repo never holds - creates it from the template, gives the one helper every skill uses to set a line, and writes the microphone and speaker, the place for the weather and the fast tier's model server (or turns the tier off), plus the optional work-terms file. Use during Iris setup after iris-setup-matrix and before iris-setup-voice.
---
# Set up the site settings

The repo names no one's place, machines or accounts. Each such value is a setting in a file under `~/.config/iris/` on the machine that runs Iris (`docs/site-settings.md` is the list; `tests/site-details-test.py` fails when a site value is written into a tracked file). This skill owns `~/.config/iris/env` as a file: it creates it from `deploy/voice/iris.env.example`, gives the helper `iris_env_set` that every other skill uses to set one line, and writes the lines that belong to no other part: the microphone and the speaker (`SRC`, `IRIS_SINK`), the place (`IRIS_WEATHER_LATLON`, `IRIS_PLACE`) the fast tier (`IRIS_FAST`, `IRIS_FAST_URL`, `IRIS_FAST_MODEL`, and the lookup model) and the owner channel (`IRIS_OWNER_TARGET`). It also creates the optional `~/.config/iris/work-terms`.

It is the fourth core part: it runs after `iris-setup-machine` (which found the device node names), `iris-setup-hermes` and `iris-setup-matrix`, and before `iris-setup-voice`, which starts the units that read this file. Run again later, it changes single lines and restarts what reads them, once.

Follow the ground rules in `skills/iris-setup/RULES.md`.

Who reads the file (`EnvironmentFile=-%h/.config/iris/env` in the unit, read when the unit starts; the dash means a missing file is not an error): `iris-listen`, `iris-voice-relay`, `iris-corpus`, `iris-lamp`, `iris-relay-shadow` (daemons), and `iris-morning`, `iris-notify`, `iris-presence`, `iris-learn`, `iris-memory`, `iris-memory-summarise` (one-shot units started by timers, which read it on each run). `iris-presence` and `iris-notify` also read the file themselves. A command run by hand does not read it (see step 4 for the way to load it into one command). A line in this file overrides an `Environment=` line of the same name in the unit (systemd gives `EnvironmentFile=` the last word), so write only settings the template or a skill names.

## Ask the person

Collect these in one round, with the other skills' questions.

1. **The microphone and the speaker, only when `iris-setup-machine` found more than one candidate** (step 6 of that skill lists them by description). That skill asks; this one writes the answer. With exactly one source and one sink nothing is asked.
2. **The nearest city or town**, for the weather and the sunset, for example "Berlin". Optional: without it there is no weather report (a weather question goes to Hermes, and the morning brief has no weather sentence, per `docs/voice/morning-brief.md`; the presence part does not switch the lamp at sunset either). Only the place name is sent to the public geocoding service in step 4, nothing else about the person. A town name may exist in several countries: you show the candidates and they pick one.
3. **Do they run a local model server** for the "fast tier" (a small model that answers simple questions in under a second: an LM Studio, llama.cpp or Ollama style server with an OpenAI-compatible chat completions endpoint)? If yes: its address (for example `http://127.0.0.1:8099/v1/chat/completions`) and the model name it serves. Most people do not: the fast tier is then turned off (step 5) and nothing breaks. The fast tier sends no real API key (it sends the bearer token `iris`), so a hosted service that needs a key cannot be used for it.
4. **Only if the person keeps work apart** (the question is asked once, in `iris-setup-matrix`, which makes the work room): which names always mean work, for example an employer's name. Stored in `~/.config/iris/work-terms`.

5. **Where Iris sends things meant for the person** (notices, reports, results of background jobs): "Where should Iris send things meant for you (notices, reports, results of background jobs): your Matrix room (the default, already set up), the Hermes Mobile app, or another channel your Hermes is connected to (Telegram, Discord, Slack, Signal, ntfy and so on)?" Matrix when they do not care. For another channel, also the chat id if they want one other than that platform's home channel.

Nothing here is secret, but the place is personal: the files are created private (mode 0600) and never put in the repo. The T3 files under `~/.config/iris/` (`t3-aliases.json`, `t3-links`, `machines.md`) belong to `iris-setup-t3`; nothing about them is asked here.

## Needs root

Nothing.

## Check first

Run these from the checkout root. None of them prints a value that is not this skill's own.

```bash
ls -ld ~/.config/iris; ls -l ~/.config/iris/ 2>&1          # does env exist, and work-terms?
stat -c '%a %n' ~/.config/iris ~/.config/iris/env 2>&1     # expect 700 and 600
grep -E '^(SRC|IRIS_SINK|IRIS_OWNER_TARGET|IRIS_WEATHER_LATLON|IRIS_PLACE|IRIS_FAST|IRIS_FAST_URL|IRIS_FAST_MODEL|IRIS_LOOKUP_MODEL|IRIS_LOOKUP_PROVIDER)=' ~/.config/iris/env 2>/dev/null
systemctl --user is-active iris-listen iris-voice-relay iris-corpus iris-lamp iris-relay-shadow 2>&1   # which daemons that read the file run now
```

What the answers mean:

- No `~/.config/iris/env`: step 1 creates it. A first setup always starts here.
- A file that exists is the person's own, even when it is only the template: never overwrite it. Lines are changed one at a time with `iris_env_set` (step 2), which keeps a dated copy beside the file before the first change of the day.
- An active line (not starting with `#`) of one of the names above that already holds a value: the person chose it before. `iris_env_set` refuses to change it without `replace`; ask the person before you pass it.
- The template's lines all start with `#`: a setting that is only in the template is not set, and its default applies.
- On a first setup every daemon is `inactive` (or the unit does not exist yet): nothing will be restarted in step 10.

## Steps

### The helper: `iris_env_set`

Every skill that writes a line of `~/.config/iris/env` uses this function, defined exactly as here, and nothing else (no `sed -i`, no `>>`, no hand edit). It:

- sets `KEY="VALUE"` (or `KEY=` for an empty value, which some settings use on purpose), on the active line of that name if there is one, else on the first commented template line of that name (uncommenting it), else at the end;
- prints `set KEY` or `unchanged KEY`, never the file;
- refuses, with exit status 1, to change an active line that holds another value unless the third argument is `replace` (pass it only after the person's yes, or when this skill's own step says so);
- refuses a value with a double quote, a backslash, a dollar sign, a backtick, a line break or a leading or trailing apostrophe (these would read differently in systemd, a shell and the Python readers);
- keeps a copy of the file as `~/.config/iris/env.bak-<YYYYMMDD>` before the first change of each day (mode kept), writes through a temporary file and a rename, and leaves the file mode 0600;
- removes a second active line of the same name when it replaces one (systemd takes the last of two, the relay's readers the first);
- stops when the file does not exist yet: step 1 makes it.

Shell functions do not survive between separate tool calls: paste the definition into every call that uses it. The block is not indented, so the heredoc's closing `PY` stays in column 0.

```bash
iris_env_set() {   # usage: iris_env_set KEY VALUE [replace]
  python3 -I - "$@" <<'PY'
import datetime, os, re, shutil, sys, tempfile
args = sys.argv[1:]
if len(args) not in (2, 3) or (len(args) == 3 and args[2] != "replace"):
    sys.exit("usage: iris_env_set KEY VALUE [replace]")
key, value, replace = args[0], args[1], len(args) == 3
if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
    sys.exit(f"iris_env_set: {key!r} is not a setting name")
if re.search(r"[\"\\$`\r\n]", value) or value[:1] == "'" or value[-1:] == "'":
    sys.exit(f"iris_env_set: the value for {key} holds a double quote, a backslash, a dollar sign, a backtick, a line break or a leading or trailing apostrophe; nothing written")
path = os.path.expanduser("~/.config/iris/env")
if not os.path.isfile(path):
    sys.exit(f"iris_env_set: {path} does not exist; create it first (iris-setup-site, step 1)")
with open(path, encoding="utf-8") as fh:
    lines = fh.read().splitlines()
new = f'{key}="{value}"' if value else f"{key}="
active = [i for i, line in enumerate(lines) if line.startswith(key + "=")]
if active:
    old = lines[active[0]].split("=", 1)[1].strip()
    if len(old) >= 2 and old[0] == old[-1] and old[0] in "\"'":
        old = old[1:-1]
    if old == value and len(active) == 1:
        print("unchanged", key)
        sys.exit(0)
    if old != value and not replace:
        print(f"{key} already holds another value; not changed (it is the person's own: ask, then pass replace)")
        sys.exit(1)
    lines[active[0]] = new
    lines = [line for i, line in enumerate(lines) if i not in active[1:]]
else:
    template = [i for i, line in enumerate(lines) if re.match(r"#\s*" + re.escape(key) + "=", line)]
    if template:
        lines[template[0]] = new
    else:
        lines.append(new)
backup = f"{path}.bak-{datetime.date.today():%Y%m%d}"
if not os.path.exists(backup):
    shutil.copy2(path, backup)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".env.")
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
print("set", key)
PY
}
```

How far this was checked: the function was run against a copy of `deploy/voice/iris.env.example` in a throwaway home directory (missing file, first set, same value again, another value with and without `replace`, an empty value, a refused value, a duplicate line); the result was read back with `set -a; . env` in bash and with `iris-presence`'s own file reader, and both gave the values written. How systemd reads the double-quoted values was not run here; it rests on systemd's documented `EnvironmentFile=` quoting.

### The numbered steps

1. **Create the file, when it is missing.** From the checkout root, and never over an existing file:

   ```bash
   install -d -m 0700 ~/.config/iris
   [ -e ~/.config/iris/env ] || install -m 0600 deploy/voice/iris.env.example ~/.config/iris/env
   stat -c '%a %n' ~/.config/iris ~/.config/iris/env
   ```

   Good: `700` for the directory and `600` for the file. Every line of the template starts with `#`, so the new file sets nothing yet: each setting keeps the default its page states until a step below sets it. (The "Next steps" text that `deploy/voice/install.sh relay` prints uses `install` without the `[ -e ... ] ||` guard and would overwrite an existing file: do not copy it from there.)

2. **The helper.** Define `iris_env_set` (above) in each shell call that writes a line. Other skills point here for it.

3. **The microphone and the speaker.** Write both, always, explicitly, with the `node.name` values `iris-setup-machine` chose in its step 6 (not the descriptions):

   ```bash
   iris_env_set SRC 'alsa_input.usb-Example_Speakerphone-00.mono-fallback'
   iris_env_set IRIS_SINK 'alsa_output.usb-Example_Speakerphone-00.analog-stereo'
   ```

   Use the real node names instead of these placeholders. What they do (read from `deploy/voice/iris-listen.service`, `deploy/voice/iris-corpus.service`, `docs/voice/config/iris-listen.md` and `docs/voice/config/iris-voice-relay.md`):

   - `SRC` is the microphone: the listener runs `pw-record --target "$SRC"` (and the speech collector, `iris-corpus`, the same); without it the default source is recorded.
   - `IRIS_SINK` is the speaker: the relay plays every spoken reply with `pw-play --target "$IRIS_SINK"`, and the listener plays its acknowledgement clip after a bare "Iris" on the same sink (`ACK_SINK` takes the value of `IRIS_SINK` when it is not set itself). Without `IRIS_SINK` replies play on the default sink and **no acknowledgement clip is played at all**, which makes a bare "Iris" seem unheard. That is why both are always written, even when the defaults happen to be the right devices today (a default changes when another device is plugged in).
   - `deploy/voice/record-wake-session.py` reads `SRC` and `IRIS_SINK` from its environment with the same meaning (`iris-setup-voiceprint` passes them from this file).

   Do not set `ACK_SINK` (it follows `IRIS_SINK`), and do not write these names into a systemd drop-in: an older version of the voice setup did that, and `iris-setup-voice` checks for such a leftover. What `pw-record --target` does with a node name that does not exist is not stated in the repo: copy the names exactly from the listing.

4. **The place.** The relay and the morning brief read `IRIS_WEATHER_LATLON` ("latitude,longitude" in decimal degrees, as `services/iris-voice-relay/iris_weather.py` parses it) and `IRIS_PLACE` (the name spoken in the sentence; without it the relay says "his place"). `iris-presence` uses the same coordinates for the sunset: its presence part puts the lamp on at sunset when the owner is home (or arrives after dark), and without a place it does not. To turn a name into coordinates without sending anything else about the person, ask Open-Meteo's geocoding service (the same provider as the weather, no key; this URL answered on 2026-12-05 with a `results` list holding `name`, `latitude`, `longitude`, `country`, `admin1` and `timezone`):

   ```bash
   curl -s -m 15 --get 'https://geocoding-api.open-meteo.com/v1/search' \
     --data-urlencode 'name=Berlin' --data-urlencode 'count=5' --data-urlencode 'language=en' --data-urlencode 'format=json'
   ```

   Only the typed place name, the count and the language leave the machine. Show the person the candidates as "name, region, country" and let them pick. No `results` means no match: ask for a larger nearby town. Then write the pick, rounded to two decimals (about a kilometre, enough for weather and kept coarse on purpose):

   ```bash
   iris_env_set IRIS_WEATHER_LATLON '52.52,13.41'
   iris_env_set IRIS_PLACE 'Berlin'
   ```

   If the person gave no place, set neither (the template lines stay commented). Good: `grep -E '^IRIS_(WEATHER_LATLON|PLACE)=' ~/.config/iris/env` shows the two values. Proof that they parse: `iris-morning --dry-run` prints the brief and writes nothing, but it does not read this file itself, so load the file into that one command:

   ```bash
   ( set -a; . ~/.config/iris/env; set +a; ~/.local/bin/iris-morning --dry-run )
   ```

   `iris-morning` is installed by the `relay` component, so on a first setup this check waits until `iris-setup-voice` has run (that skill's Verify runs it). `weather unavailable: ...` in the output means the network call failed (the report must arrive within 3 seconds), not that the coordinates are wrong.

5. **The fast tier.** Between the local commands and Hermes, a small model answers or routes a request (`docs/voice/fast-tier.md`). By default the relay expects an OpenAI-style streamed chat completions server at `http://127.0.0.1:8099/v1/chat/completions` (`IRIS_FAST_URL`) serving `qwen3.8-27b` (`IRIS_FAST_MODEL`). What the relay does when that server is not there (read from `FastTier` in `services/iris-voice-relay/iris_voice_relay.py` and `docs/voice/fast-tier.md`, not run): on no connection, an HTTP error or no first token within 3 seconds, the request goes to Hermes and the tier stays off for 60 seconds (`fast: off for 60 s: ...`), then tries again on the next request; while the tier is on, a keepalive request goes to the model after `FAST_KEEPALIVE_S` (240) seconds of quiet, and a failure is logged as `fast: keepalive failed: <exception name>`. So an unreachable server costs nothing in function, only failed connects and journal lines. Turning the tier off removes both.

   - **No model server** (the answer to question 3 is no):

     ```bash
     iris_env_set IRIS_FAST 0
     ```

     The relay checks for exactly `0` (`fast_url()`): every request the local commands do not take (time, date, timers, music and volume, lamp) goes straight to Hermes, which is slower than the fast tier (the docs measured about 1.4 s per Hermes model call against under a second for the fast tier) but complete; a weather question also goes to Hermes. `IRIS_FAST_URL`, `IRIS_FAST_MODEL`, `IRIS_ROUTE`, `IRIS_LOOKUP_MODEL` and `IRIS_LOOKUP_PROVIDER` then do not matter.

   - **A model server exists:** first prove it answers the way the relay asks (the keepalive's shape: `stream` false, one token, `reasoning_effort` none, bearer token `iris`; put in the real URL and model):

     ```bash
     curl -s -m 20 -H 'Authorization: Bearer iris' -H 'Content-Type: application/json' \
       -d '{"model":"MODEL","stream":false,"max_tokens":1,"reasoning_effort":"none","messages":[{"role":"user","content":"ping"}]}' \
       'http://127.0.0.1:8099/v1/chat/completions' -w '\n[%{http_code}]\n'
     ```

     Good: `[200]` and a JSON `choices` list. Then write the two settings (even when they equal the defaults, so the choice is visible in the file):

     ```bash
     iris_env_set IRIS_FAST_URL 'http://127.0.0.1:8099/v1/chat/completions'
     iris_env_set IRIS_FAST_MODEL 'the-model-name'
     ```

     Not good: a 404 means the path is wrong (the URL is the full endpoint, not a base URL); a 401 means the server insists on a real key, which the fast tier cannot send; a 400 naming `reasoning_effort` means the server rejects that field (the repo says nothing about this case: report it and turn the tier off). A large model must be loaded to be fast; the first request after a quiet spell can take 3 s, which is why the keepalive exists (`FAST_KEEPALIVE_S`, `0` turns it off).

6. **The lookup model (only with a fast tier).** The fast tier routes "look this up" questions to Hermes on the model named by `IRIS_LOOKUP_MODEL` (default `claude-haiku-5-5`) with `IRIS_LOOKUP_PROVIDER` (default `anthropic`). A person whose Hermes has no Anthropic credential should use Hermes's own default model instead; an empty value means exactly that (`docs/voice/fast-tier.md`: "An empty `IRIS_LOOKUP_MODEL` means no override"). A failed override is retried once on the default model anyway, so skipping this costs one failed call per lookup:

   ```bash
   iris_env_set IRIS_LOOKUP_MODEL ''
   iris_env_set IRIS_LOOKUP_PROVIDER ''
   ```

   Skip this step when the tier is off or the person's Hermes provider is Anthropic (`iris-setup-hermes`, question 1).

7. **The owner channel.** `IRIS_OWNER_TARGET` is where everything meant for the person goes: `iris-notify` notices, presence lines, the weekly `iris-learn` report, the morning brief when away, `iris-mail` digests and to-dos, background-job results, `t3-links-renew` failures, the `hermes-autoupdate` report and the `deploy-check` summary (`docs/voice/matrix-sends.md`, "Other channels"). A sender's own setting (for example `IRIS_MAIL_MATRIX_TARGET`) wins over it. Work posts, the voice notes room's session log, the alerts room, agent rooms, A2A hand-off acknowledgements and spoken approval questions stay where they are whatever this says (approvals Hermes asks in a chat appear in that chat). Matrix is the default, so when the person chose Matrix (or did not care) write nothing: an unset line means exactly the rooms Iris used before (the voice notes room, else the home room, per sender). Otherwise write the one value:

   - **The Hermes Mobile app:** `IRIS_OWNER_TARGET` is `push`. Before it can work the person must, in the app, connect to the Hermes gateway and then open Settings, Notifications, Instances, pick the server and tap Set up notifications. Do not restate the rest: point them to Hermes's own "Hermes Mobile" page in its user guide (it covers the connection and the notification pairing). People who use the app also want `hermes-session-tidy` (component `hermes-session-tidy` of `deploy/hermes`), which hides Iris's machine sessions in Hermes's session lists.
   - **Another channel:** `<platform>` (that platform's home channel in Hermes) or `<platform>:<chat_id>` (one chat), the platform being the lowercase Hermes name (`telegram`, `discord`, `slack`, `signal`, `ntfy`). The platform must already be set up and connected in Hermes (its own messaging docs, under "Messaging Gateway"); a `<platform>` alone needs a home channel set there, else give the explicit `platform:chat_id`.

   ```bash
   iris_env_set IRIS_OWNER_TARGET 'push'
   ```

   (or `'telegram:123456'` and so on). A platform name is lowercase (`[a-z][a-z0-9_]{0,31}`) and a chat id has no spaces; an invalid value is read as `matrix`, so a typo is silent apart from one stderr line from the sender. When a channel send fails for certain, the outbox queues the text for the Matrix home room (`fell back to Matrix: <reason>`); a send still running after its 20 s budget is reported `push unconfirmed:` and is not sent twice. Nothing needs a restart for the one-shot units; step 10 restarts the relay, which reads the line when it starts.

8. **Lines owned by other parts.** Each of these is written by its own skill with `iris_env_set`, never here: `IRIS_LAMP_MAC` (`iris-setup-lamp`), `IRIS_PRESENCE_*` (`iris-setup-presence`), `IRIS_NOTIFY_*` (`iris-setup-notifications`), `IRIS_MEMORY_*` (`iris-setup-memory`), `IRIS_VOICEPRINT_*` (`iris-setup-voiceprint`), `IRIS_PHONE_*` (`iris-setup-phone`). Leave their template lines commented.

9. **Work terms, only when the person keeps work apart** (question 4). `~/.config/iris/work-terms` is plain text, one term per line; blank lines and lines starting with `#` are ignored and whitespace around a term is stripped (`docs/voice/work-room.md`). Each line is a term that always counts as work, and also the label of a T3 environment that is always work (the relay, `iris-notify`, the background helper, the `work-mark` plugin and `t3-digest` all read the same file; `IRIS_SITE_WORK_TERMS` moves it). Terms are matched case-insensitively as whole words or phrases after hyphens and underscores become spaces, and the relay, the notifier, the background helper and `t3-digest` ignore a term shorter than five characters, so a short name needs a longer form. No term is built into the code: with no file the always-work list is empty. Create it private, only when it does not exist:

   ```bash
   [ -e ~/.config/iris/work-terms ] || ( umask 077; printf '%s\n' '# names that always mean work, one per line' 'acme corp' 'billing portal' > ~/.config/iris/work-terms )
   ```

   Use the person's real terms. When the file exists, add lines to it (`printf '%s\n' 'new term' >> ~/.config/iris/work-terms`), never overwrite it; `iris-setup-t3` may add T3 environment labels to the same file. No restart is needed: the relay reads it again when its modification time changes, `work-mark` reads it on every call and `t3-digest` on its next run. It only has an effect together with a work room (`iris-setup-matrix`, step 6) and, for tool-based marking, the `work-mark` plugin (`iris-setup-hermes`, step 8).

10. **Restart what reads the file, once, after all edits.** Daemons read the file only when they start; the timers' one-shot units read it on each run and need nothing. On a first setup none of the daemons runs yet (this skill comes before `iris-setup-voice`), so this step does nothing. On a later run, restart only the daemons that run and read a line you changed, each once:

   ```bash
   systemctl --user is-active --quiet iris-voice-relay && systemctl --user restart iris-voice-relay
   systemctl --user is-active --quiet iris-lamp && systemctl --user restart iris-lamp
   systemctl --user is-active --quiet iris-relay-shadow && systemctl --user restart iris-relay-shadow
   ```

   Only when `SRC` or `IRIS_SINK` changed, also the two that open the microphone, once each, and never twice in a row (some speakerphones hang when a stream is opened and closed quickly):

   ```bash
   systemctl --user is-active --quiet iris-listen && systemctl --user restart iris-listen
   systemctl --user is-active --quiet iris-corpus && systemctl --user restart iris-corpus
   ```

   A changed environment file needs no `daemon-reload` (`EnvironmentFile=` is read at each start), and no timer is ever restarted.

## Verify

```bash
stat -c '%a %n' ~/.config/iris ~/.config/iris/env                     # 700 and 600
grep -c -E '^(SRC|IRIS_SINK)=' ~/.config/iris/env                      # 2
grep -E '^(SRC|IRIS_SINK)=' ~/.config/iris/env | cut -d= -f2- | tr -d '"' | while read -r n; do
  pw-dump | grep -q "\"node.name\": \"$n\"" && echo "node present: $n" || echo "NODE MISSING: $n"
done
grep -E '^IRIS_(WEATHER_LATLON|PLACE|FAST|FAST_URL|FAST_MODEL|LOOKUP_MODEL|LOOKUP_PROVIDER|OWNER_TARGET)=' ~/.config/iris/env
( set -a; . ~/.config/iris/env; set +a; iris-matrix-send --ping -t "${IRIS_OWNER_TARGET:-matrix}"; echo "exit=$?" )   # the owner channel can take a message now
( set -a; . ~/.config/iris/env; set +a; printf 'SRC=%s IRIS_SINK=%s\n' "$SRC" "$IRIS_SINK" )   # the file parses in a shell
```

Done when: the modes are as shown; both device lines are set and both nodes are present in `pw-dump`; the place lines are set (or the person gave no place); either `IRIS_FAST="0"` is set or the model server answered the test call in step 5 and `IRIS_FAST_URL` and `IRIS_FAST_MODEL` are set; the shell line prints the two node names. The owner channel check needs the gateway from `iris-setup-hermes` running. Its outcomes (`docs/voice/matrix-sends.md`, "Other channels"): `ready` and exit 0 means the channel can take a message now; `ready` with `fell back to Matrix: <reason>` on stderr, exit 0, means the chosen channel cannot but Matrix can, so notices will reach the Matrix home room until the reason is fixed (for the app: not connected or notifications not set up in it; for another platform: not connected in Hermes, or no home channel and no chat id), and the person should be told; exit 1 means refused, neither the channel nor Matrix could be reached (gateway down, or the Matrix pieces not set up). A ping sends nothing to the person. With no `IRIS_OWNER_TARGET` line it is the plain Matrix ping. Two checks wait for `iris-setup-voice` on a first setup and are part of its Verify: `iris-morning --dry-run` ending with the weather sentence for the right place, and the relay journal showing no repeated `fast: off` or `fast: keepalive failed` lines when the tier is on. On a later run of this skill, run both here after step 10:

```bash
( set -a; . ~/.config/iris/env; set +a; ~/.local/bin/iris-morning --dry-run )
journalctl --user -u iris-voice-relay --since '-5 min' --no-pager | grep -E 'relay up|fast: (off|keepalive failed)'
```

## Tell the person

- What was set: the microphone and the speaker (by description), the place (name and the rounded coordinates, not secret but say them back), the fast tier on or off and why, the work terms if any, and where the file is (`~/.config/iris/env`, private, with a dated copy beside it from before the change).
- What changes by voice: weather questions use their place; without a fast tier simple questions take a little longer, nothing else is lost.
- Which channel was set for things meant for them (the Matrix room by default, the Hermes Mobile app, or another platform and chat), what the ping said (ready, or fell back to Matrix and why), and that work posts, the voice notes room log, the alerts room and agent rooms stay in Matrix whatever they choose. To change it later: run this skill again (with `replace`), then one restart of `iris-voice-relay`; setting it back to Matrix is `iris_env_set IRIS_OWNER_TARGET matrix replace`.
- What was skipped: the place (no weather), the work terms, and the lines that belong to other parts.
- How to change something later: run this skill again; it changes single lines and asks before replacing one they set. A model server added later means `IRIS_FAST_URL` and `IRIS_FAST_MODEL` set and `IRIS_FAST` set to `1` (with `replace`), then one restart of `iris-voice-relay`.

## When it goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| `iris_env_set: ... does not exist` | The file was not created | Step 1 |
| `... already holds another value; not changed` | The person set that line before | Ask; then the same call with `replace` |
| `iris_env_set: the value for ... holds ...` | A character that the readers would treat differently | Use a form without it (a place name without the apostrophe at its start or end, for example) |
| No acknowledgement clip after a bare "Iris" | `IRIS_SINK` unset, or the listener has not been restarted since it was set | Step 3, then step 10 |
| Replies play on the wrong device | `IRIS_SINK` names another sink, or is unset and the default sink changed | Step 3 with the right node name and `replace`, then step 10 |
| The listener records the wrong microphone or none (`MIC SILENT`, or `pw-record` errors in `journalctl --user -u iris-listen`) | `SRC` names another node or one that is gone | List the nodes again (`iris-setup-machine`, step 6), step 3 with `replace`, step 10 |
| A change in the file has no effect | The daemon was not restarted (a value in this file wins over `Environment=` lines of the unit and its drop-ins, so a drop-in is not the cause), or the line is commented out, or the name is misspelt | Step 10; `grep -c '^NAME=' ~/.config/iris/env` must print `1` |
| Weather is for the wrong place | The wrong town was picked | Step 4 with `replace` |
| Weather questions go to Hermes and the morning brief has no weather | `IRIS_WEATHER_LATLON` unset or unreadable (it needs two numbers separated by a comma) | Step 4 |
| `weather unavailable: ...` in the journal | The Open-Meteo fetch failed or took over 3 seconds | Check the network; nothing to change in the file |
| `fast: off for 60 s: ...` and `fast: keepalive failed: ...` repeat | The fast tier's server is unreachable or answers an error | Fix the server, or `iris_env_set IRIS_FAST 0 replace` and restart `iris-voice-relay` once |
| `iris-morning --dry-run` ignores the file | It does not read `~/.config/iris/env` itself; only its unit does | Load the file in the subshell as shown |
| Work posts go to the personal room | A term is under five characters, the label does not match the T3 environment label, or no work room exists | Step 9; `iris-setup-matrix` step 6 |
| Lookups ("what's the news") fail the first time | `IRIS_LOOKUP_MODEL` names a model the person's Hermes has no credential for | Step 6 |

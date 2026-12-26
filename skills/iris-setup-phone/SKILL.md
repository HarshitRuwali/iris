---
name: iris-setup-phone
description: Sets up the phone and watch endpoint of the voice relay, a push-to-talk HTTP endpoint on loopback that a client app reaches through `tailscale serve`, with one token per device. Use when the person wants to talk to Iris from a phone or watch instead of the desk microphone, or as one optional part of setting the whole project up.
---
# Set up the phone and watch endpoint

A client on the person's phone (or a watch through it) can send Iris one request over the tailnet, a recording (16 kHz, mono, 16-bit WAV, at most 60 s) or a typed text, and get the answer back as text and as Iris's voice. The endpoint is part of the voice relay: `iris_voice_relay.py` starts a small HTTP server from `iris_phone.py` itself, on `127.0.0.1:8651` only; there is no separate unit. The same file is the `iris-phone` command that manages device tokens. When this is done a device with a token can call `GET /v1/ping` and `POST /v1/ask` through `https://<this machine's tailnet name>/iris`. It is optional. It needs the voice relay installed and running (`iris-setup-voice`), the desk listener's unit installed (the endpoint's speech to text reads its settings from that unit), `iris-tts` for the spoken reply, and the machine on a tailnet that the phone is on too.

Follow the ground rules in `skills/iris-setup/RULES.md`.

In commands below, `<checkout>` is the directory of this repository's checkout (the one that holds `deploy/voice/install.sh`); `<name>`-style words in angle brackets are values to fill in.

The phone app is in this repo, in `apps/iris-phone` (an iPhone and Apple Watch app, built with Xcode on a Mac; `apps/iris-phone/README.md` has the build steps and `Config/Local.xcconfig.example` the signing values). It cannot be built or installed from this machine, so the person's part on the phone is to build it on their Mac, or to put the endpoint address and their token into another client they use. Do not invent steps beyond that README. A client that records on its own (not started by a press) must not send `?press=1`: a yes or no is accepted as the answer to a "Yes or no?" question only from a press (`docs/voice/phone.md`, "Approvals and questions").

## Ask the person

1. Whether they want phone access, and that it is reachable only from their own devices on their tailnet.
2. A name for each device, 1 to 32 letters, digits, dot, dash or underscore (example `my-phone`). It appears in the logs and in the room as `You (phone, <name>): ...`.
3. Whether they have a client app or tool that can use the API, and how they want the token delivered to it. The token is a secret: it is shown once, only its hash is kept. Deliver it privately (see step 3): never paste it into the chat or the report.
4. Their yes to the one command that can need root (see "Needs root") if `tailscale serve` is refused.

## Needs root

Normally nothing. Publishing the endpoint with `tailscale serve` may be refused for permission; if so, list this to the person and run it only after their yes:
```bash
sudo tailscale serve --bg --set-path /iris http://127.0.0.1:8651
```
(The repo does not say whether sudo is needed; it depends on how Tailscale was set up on the machine. The same applies to `iris-setup-dashboard`.) Tailscale's HTTPS certificates must be enabled for the tailnet, which is a setting in the person's Tailscale admin console that this repo does not document (unverified).

## Check first

```bash
cd <checkout>
deploy/voice/install.sh --check relay; echo "exit $?"
ls -l ~/.local/bin/iris-phone ~/.local/bin/iris_phone.py
iris-phone list
ss -ltn 'sport = :8651'
grep -n '^IRIS_PHONE' ~/.config/iris/env
tailscale serve status
```
- `--check relay` says `same` for `iris_phone.py` and `iris-phone`: the code is installed and current. `missing` or `differs` means run `deploy/voice/install.sh relay` (`iris-setup-voice` owns that; without `--restart`, it restarts nothing).
- `iris-phone list` prints the device names already allowed (names only, no tokens). A name that is the person's own device means step 3 is done for it; do not make a second token for the same name (it is refused with `<name> already has a token`).
- `ss` shows a listener on `127.0.0.1:8651` when the relay's endpoint is running. Nothing listening means the relay has not been restarted since `iris_phone.py` was installed, or `IRIS_PHONE_PORT` is `0`.
- The `grep` shows any `IRIS_PHONE_*` line in the settings file (no output means the defaults).
- `tailscale serve status` shows `|-- /iris proxy http://127.0.0.1:8651` when step 5 is done. Leave the other paths alone.
- The relay's journal tells the endpoint's state: `journalctl --user -u iris-voice-relay.service -n 100 --no-pager | grep -i phone`. `phone endpoint on 127.0.0.1:8651` is good; `phone endpoint off` means `IRIS_PHONE_PORT` is `0` or empty (`phone endpoint off (IRIS_PHONE_PORT is not a port number)` when it is not a number); `phone endpoint cannot listen on ...` is a busy port; `phone endpoint failed to start: ...` names another failure; `phone: no recogniser settings, speech to text is off (text requests work)` means no listener unit was found or its `ExecStart=` did not match (see "When it goes wrong"); `phone: transcriber did not start, retrying on the first request: ...` means the recogniser was configured but failed to load.

## Steps

1. The code is installed with the relay by `iris-setup-voice` (the `relay` component copies `iris_phone.py` beside the relay as `~/.local/bin/iris_phone.py`, which the relay loads, and installs the `iris-phone` command as `~/.local/bin/iris-phone`). If `--check relay` was `same`, skip this step. Otherwise update it, without restarting anything:
   ```bash
   cd <checkout>
   deploy/voice/install.sh --dry-run relay
   deploy/voice/install.sh relay
   ```

2. Settings (optional; defaults are right for most people). These are read when the relay starts, from `~/.config/iris/env` (the relay's unit loads it with `EnvironmentFile=-%h/.config/iris/env`). Set a line only if the person needs it, with the helper `iris_env_set` from `iris-setup-site` (section "The helper"). `iris-phone` run from a shell does not read that file: if `IRIS_PHONE_TOKENS` is set there, pass the same path to every `iris-phone` call with `--tokens <path>`, or the tokens land in the default file the relay does not read.
   | Setting | Default | Meaning |
   |---|---|---|
   | `IRIS_PHONE_PORT` | `8651` | The port; `0` or empty turns the endpoint off (and no recogniser is started). There is no setting for the address: it listens on `127.0.0.1` only. If the port is changed, the `tailscale serve` target in step 5 must use the same port. |
   | `IRIS_PHONE_TOKENS` | `~/.config/iris/phone-tokens` | The file of device token hashes, mode 0600, one `<sha256> <name>` per line. |
   | `IRIS_PHONE_PARAKEET` | the Parakeet directory the desk listener runs | The model directory the endpoint's recogniser loads. Normally not set: it is read from the installed `iris-listen.service`, together with `HOTWORDS_FILE`, `BPE_VOCAB` and `HOTWORDS_SCORE`. |
   | `IRIS_LISTEN_BIN` | `~/.local/bin/iris-listen` | The listener binary used for `--transcribe`. |
   | `IRIS_PHONE_IDLE_S` | unset | Seconds without a recording after which the recogniser is unloaded (`600` is a good value); unset or `0` keeps it loaded. |
   The recogniser is a second copy of the speech model next to the desk listener's: it costs about 1 GB while it is loaded and runs at `nice 10`. On a small machine, tell the person, and offer `IRIS_PHONE_IDLE_S`: the first recording after a pause then waits a few seconds for it to load.

3. Make a token for each device, without ever showing it in the conversation. `iris-phone add <name>` prints the token once on standard output (and a reminder on standard error); only its SHA-256 is stored. Capture it in a private file in the runtime directory (a per-user tmpfs, mode 0700), not on a command line:
   ```bash
   umask 077
   d="$(mktemp -d "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/iris-phone.XXXXXX")"
   iris-phone add <name> > "$d/token" 2>/dev/null
   iris-phone list
   ls -l "$d/token"
   ```
   Good result: `iris-phone list` shows the name, and the file is `-rw-------` and 44 bytes (the token and a newline). The token file `~/.config/iris/phone-tokens` is created mode 0600, and its directory 0700 if it did not exist. A refused name exits 1 with `a name is 1 to 32 of letters, digits, dot, dash and underscore`.
   Hand the token over exactly once, privately: use your harness's private channel if it has one; otherwise tell the person the path of that file and let them read it themselves, and put it in their client. Do not print it, do not put it in the report. When the person confirms they have it and the checks of step 6 are done, delete the file and its directory:
   ```bash
   rm -rf "$d"
   ```
   If the token is lost, revoke the device and make a new token: it cannot be recovered from the file. Keep `$d` for step 6 only; the check there reads the file without printing it. Shell variables do not survive between separate tool calls: `echo "$d"` prints the folder's path (not a secret), and later calls set `d` to it again.

4. Restart the relay so it starts the endpoint and the recogniser. This restarts the voice loop's relay, not the listener: do it once, after the other changes (a new token alone needs no restart: the file is reread when it changes; the restart is needed only if the endpoint is not yet running):
   ```bash
   systemctl --user restart iris-voice-relay.service
   sleep 5
   journalctl --user -u iris-voice-relay.service -n 40 --no-pager | grep -i phone
   ss -ltn 'sport = :8651'
   ```
   Good result: `phone endpoint on 127.0.0.1:8651` in the journal, `127.0.0.1:8651` in `ss`, and (with a token present) `phone: transcriber ready` after a few seconds. `install.sh --restart relay` is not a substitute: it restarts the relay only when a relay file changed in that run, and a relay started before the first token exists loads the recogniser only on the first recording.

5. Publish the endpoint inside the tailnet at the path `/iris`, adding only that path:
   ```bash
   tailscale serve --bg --set-path /iris http://127.0.0.1:8651
   tailscale serve status
   ```
   Good result: `|-- /iris proxy http://127.0.0.1:8651` under an address marked `(tailnet only)`. If it is refused for permission, see "Needs root". Never use `tailscale funnel` or any other way to put it on the internet, never put it on a non-loopback address, and never run `tailscale serve reset` (it clears every path, the dashboard's and T3 Code's included).

6. Check with a local request, using the token without printing it. `curl` can read a header from a file, so the token is never on a command line:
   ```bash
   printf 'Authorization: Bearer %s\n' "$(cat "$d/token")" > "$d/header"
   curl -sS -m 10 -H @"$d/header" http://127.0.0.1:8651/v1/ping
   curl -sS -m 10 -w '\n%{http_code}\n' http://127.0.0.1:8651/v1/ping
   curl -sS -m 10 -H @"$d/header" https://<this machine's tailnet name>/iris/v1/ping
   ```
   (Set `d` to the folder of step 3 first, before it is deleted; if the file is gone, make a second token with another name, check, revoke that name with `iris-phone revoke <name>`.) Good results: the first prints `{"ok": true, "device": "<name>"}`; the second, with no token, prints `{"error": "unauthorized"}` and `401` (the code's answer to a missing or wrong token, `services/iris-voice-relay/iris_phone.py`); the third is the same ping through the tailnet and proves `tailscale serve` (the machine's tailnet name is the first line of `tailscale serve status`; it may need the machine to reach its own tailnet address). A `401` on the first means a wrong or revoked token.
   Optionally, one real request. This goes through the relay's whole order (local commands, the fast tier, Hermes) and posts the exchange to the voice notes room as `You (phone, <name>): ...`, and it joins the desk's conversation history, so tell the person first:
   ```bash
   curl -sS -m 130 -H @"$d/header" -H 'Content-Type: application/json' -d '{"text": "what time is it", "audio": false}' http://127.0.0.1:8651/v1/ask
   ```
   Good result: JSON with `transcript`, `reply`, `spoken`, `path` (`local`, `fast`, `hermes` or `none`), `audio` (`null` here) and `ms`. A recording is sent as a WAV body with `Content-Type: audio/wav` (16 kHz, mono, 16-bit, up to 60 s); `?audio=0` leaves the spoken reply out. Then delete `$d` (`rm -rf "$d"`) once the person has their token.

## Verify

```bash
cd <checkout>
deploy/voice/install.sh --check relay; echo "exit $?"
iris-phone list
ss -ltn 'sport = :8651'
ls -l ~/.config/iris/phone-tokens
curl -sS -m 10 -w '\n%{http_code}\n' http://127.0.0.1:8651/v1/ping
tailscale serve status
python3 -I tests/phone-endpoint-test.py
```
- `--check relay` exits 0; the person's device name is in `iris-phone list`; `ss` shows `127.0.0.1:8651` and nothing wider; the token file is `-rw-------`.
- The `curl` with no token returns `401` with `{"error": "unauthorized"}`.
- `tailscale serve status` lists `/iris` and `(tailnet only)`, with no Funnel marker.
- `tests/phone-endpoint-test.py` reads only files of this checkout and starts nothing; it must print `ok: ...`.
- The authenticated ping returned `{"ok": true, "device": "<name>"}` in step 6.
- Nothing printed a token: confirm the token file `$d/token` is gone or kept only until the person has it.
Done means: endpoint listening on loopback, ping works with the token and fails (401) without, `/iris` published tailnet-only, and the token handed over privately and its file deleted. Whether the person's own client works cannot be tested from the machine: say so.

## Tell the person

- The endpoint address for the client: `https://<this machine's tailnet name>/iris` (the client calls `/v1/ping` and `/v1/ask` under it), the device name, and that the token is theirs alone, shown once; if lost, it is revoked (`iris-phone revoke <name>`, effective at once, no restart) and replaced.
- That the app is in `apps/iris-phone` and has to be built on a Mac with Xcode (its README has the steps); or, with another client, to configure it with the address and the token.
- What the phone path does and does not do (from `docs/voice/phone.md`): the answer comes back as text and as her voice; the exchange is posted to the voice notes room (or the work room if it is work); a timer set from the phone rings at the desk; music, volume and lamp commands act on the desk; an approval request on a phone run is denied (a critical action has to be asked again at the desk); a reply ending "Yes or no?" can be answered by the next plain yes or no from the same device within two minutes; the voiceprint gate and call mode do not apply (the token is the proof of who asks); there is no push notification, a late answer goes to the room; at most three requests at once.
- Privacy: recordings are held in memory and never written to disk; no transcript, reply, audio or token is logged.
- How to turn it off: `IRIS_PHONE_PORT=0` in the settings file (set with the helper of `iris-setup-site`) plus one relay restart, and remove the path with the `tailscale serve` command used above with `off` appended (the form `docs/voice/dashboard.md` describes for the dashboard; not run here).

## When it goes wrong

- `iris-phone: <name> already has a token`: the name is taken; choose another or `iris-phone revoke <name>` first.
- `iris-phone: a name is 1 to 32 of letters, digits, dot, dash and underscore`: rename.
- `401` with the right token: the token was mistyped, the device was revoked, or the relay reads another file (`IRIS_PHONE_TOKENS` differs between your `iris-phone` call and the relay's environment). Every method and path answers 401 first.
- `phone endpoint cannot listen on 127.0.0.1:8651: ...` in the relay journal: the port is taken. Set `IRIS_PHONE_PORT` to a free port, restart the relay once, and publish that port with `tailscale serve`. The desk relay runs on without the endpoint.
- Nothing listens on 8651: `iris_phone.py` is not installed beside the relay, or the relay was not restarted after it was installed, or `IRIS_PHONE_PORT` is `0`.
- `503` `speech to text unavailable` for a recording while text works: the recogniser is not running. Check `journalctl --user -u iris-voice-relay.service | grep -i phone`. `phone: no recogniser settings, speech to text is off (text requests work)` means the relay found no listener unit, or its `ExecStart=` did not match (it reads `~/.config/systemd/user/iris-listen.service` and its drop-ins; `IRIS_LISTEN_UNIT` names another file, `IRIS_PHONE_PARAKEET` names the model directory directly). The settings are read only when the relay starts: fix the cause, then restart the relay once. Only `phone: transcriber did not start, retrying on the first request: ...` (configured, but it failed to load) is retried on the next recording.
- `503` `busy`: three requests are already in progress.
- `415`: wrong `Content-Type`, or the audio is not a 16 kHz mono 16-bit WAV, or over 61 s. `413`: the body is over 1,985,536 bytes. `411`: no `Content-Length`. `408`: the upload stalled for 30 s or took over 60 s. `400`: a JSON body that is not an object with `text` of 1 to 2000 characters, or `audio` that is not true or false.
- A Hermes answer takes longer than 120 s: the reply is "Still working on it; the answer will go to the voice notes room." and arrives in its room later.
- `tailscale serve` refused: see "Needs root". A Funnel marker or public address in `tailscale serve status`: remove the path at once and tell the person; the endpoint is for the tailnet only.
- The tailnet ping fails but the local one works: `/iris` is not published, or the client is not on the tailnet; the endpoint is reachable only while the machine and the client are both on it. The calls work with or without the `/iris` prefix on the loopback address, so the local ping proves the endpoint and the tailnet one proves the proxy.

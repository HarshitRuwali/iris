---
name: iris-setup-matrix
description: Sets up the Matrix side of Iris, the written record of voice sessions and a required part of the core - Iris's own account in Hermes, the encrypted "Iris voice notes" room the voice relay needs to start, the optional "Iris · Work" room with the work-mark plugin, the allowed-room settings and a test post. Use after iris-setup-hermes and before iris-setup-site and iris-setup-voice.
---
# Set up Matrix for Iris

Matrix is where Iris writes down every voice session (the recording, the words, her reply), where background job results land, and where Hermes talks in text. Iris has her own Matrix account (called `@iris` here); the person has theirs. When this skill is done, Hermes's gateway is connected to Matrix as Iris's account with encryption on, an encrypted private room "Iris voice notes" exists with the person invited, its id is in `~/.local/share/iris/voice-notes-room` where the relay reads it, a test line has been posted through `iris-matrix-send`, and (optionally) a separate work room exists. It is the third core part: it needs `iris-setup-hermes` done first (Hermes installed, the `matrix-outbox` plugin installed and enabled, the gateway service installed), and `iris-setup-voice` checks for the room file this skill writes.

**There is no mode without Matrix.** The relay reads `~/.local/share/iris/voice-notes-room` when it starts (`main()` in `services/iris-voice-relay/iris_voice_relay.py` calls `room_id()`) and exits when the file is missing (`docs/voice/operations.md` lists "No such file ... voice-notes-room" as a start failure). The repo documents no way to run the voice loop without a voice notes room, so a person who cannot give a Matrix account for Iris cannot finish the core: stop here and say so. (An empty file would let the relay start, but its posts would then go to the gateway's home room or fail; that is not a mode the repo supports, so do not offer it.)

Follow the ground rules in `skills/iris-setup/RULES.md`.

Upstream sources read for this skill on 2026-12-05 (no Hermes version is printed on the page): https://hermes-agent.nousresearch.com/docs/user-guide/messaging/matrix. Flags of this repo's scripts were checked in their argument parsers (`--help`). The Hermes setting `MATRIX_HOME_ROOM` (step 5) was read in Hermes's own Matrix adapter (`plugins/platforms/matrix/gateway_env.py` of a Hermes `v0.23.6` install), not in this repo.

## Ask the person

Collect all of these in one round.

1. **A homeserver address**, for example `https://matrix.example.org` (with `https://`, no trailing slash). Why: Hermes and the room scripts talk to it. Either their own server or a hosted one. This skill does not create a homeserver or register accounts: registration is the homeserver's own process, so the person (or their server admin) creates the account for Iris there if it does not exist.
2. **Iris's Matrix user id**, for example `@iris:example.org`, and **its password** (secret). Why: step 2 logs in once to get an access token for a fixed device. Stored: the password is used once and not kept; the token goes into `~/.hermes/.env` (mode 0600). If the person would rather hand over an access token they made themselves, take that instead (secret); step 2 says why a token copied from a normal Element session is less safe for encrypted rooms.
3. **The person's own Matrix user id**, for example `@you:example.org`. Why: it becomes `MATRIX_ALLOWED_USERS` (the only account Hermes answers) and is invited to the rooms. Stored in `~/.hermes/.env`.
4. **Optional: do they keep work apart from personal life** (a work T3 environment, a work mail account) and want a separate "Iris · Work" room? Default: no. Why: anything that counts as work is then posted to that room and never to the personal room. This is the one place the setup asks it; `iris-setup-site` (work terms) and `iris-setup-hermes` (`work-mark`) follow the same answer.

Secrets go through the harness's private input into a file you name, mode 0600, never into chat, argv or the repo. In the snippets below `$SECRET_FILE` is that file; delete it when the step is done.

Code blocks inside the numbered steps are indented by three spaces for the list: remove that indent when you run them (a heredoc's end marker must start in column 0).

## Needs root

- Encrypted rooms need the `libolm` C library on this machine (upstream, 2026-12-05): Debian or Ubuntu `sudo apt install libolm-dev` (Fedora `sudo dnf install libolm-devel`). Upstream also says `python-olm` ships wheels only for Linux on Python 3.11 and 3.12; when Hermes's own Python is newer, the build also needs `cmake` and a C++ compiler (`sudo apt install cmake g++` on Debian or Ubuntu; `g++` is already there after `iris-setup-machine`). List these only when step 1 fails for that reason, and run them only after the person's yes.
- Nothing else. Creating rooms, editing `~/.hermes/.env` and restarting the user service are all done as the person's own user.

## Check first

```bash
hermes plugins list --plain | grep matrix-outbox          # "enabled  user ..." is required
systemctl --user is-active hermes-gateway                  # active?
for k in MATRIX_HOMESERVER MATRIX_ACCESS_TOKEN MATRIX_USER_ID MATRIX_ALLOWED_USERS MATRIX_E2EE_MODE MATRIX_ALLOWED_ROOMS MATRIX_FREE_RESPONSE_ROOMS MATRIX_HOME_ROOM; do
  printf '%s lines: ' "$k"; grep -c "^${k}=" ~/.hermes/.env 2>/dev/null || true
done                                                       # counts only; never print the file
ls -l ~/.local/share/iris/voice-notes-room ~/.local/share/iris/work-room 2>&1   # room id files
command -v iris-matrix-send && { iris-matrix-send --ping; echo "exit $?"; }      # 0 = the gateway could send right now
```

What the answers mean:

- `matrix-outbox` not listed or `not enabled`: stop and finish `iris-setup-hermes` steps 7 and 8 first.
- A count of `1` for a `MATRIX_*` name: Hermes already has that setting; keep it. Do not overwrite the person's existing Matrix account.
- `voice-notes-room` exists: the room was made before. Read its id with `cat` (a room id is not a secret) and skip step 4. Never run the creation script with `--force` unless the person asked for a new room.
- `iris-matrix-send --ping` exit codes (`docs/voice/matrix-sends.md`): `0` ready, `1` not ready (the reason is printed: gateway runner, loop or Matrix adapter missing), `2` usage error, `3` no socket (gateway down or the plugin not loaded). Before this skill has run, `1` is expected. If `--ping` itself is rejected as an unknown option, the installed binary is older than this checkout: run `deploy/voice/install.sh hermes-plugins` (see `iris-setup-hermes` step 7).

## Steps

The gateway is restarted once, in step 7, after every setting and both rooms are in place: the room scripts talk to the homeserver directly with the token and do not need the gateway.

1. **Encryption support in Hermes.** The voice notes room is end-to-end encrypted, and Hermes's Matrix adapter drops encrypted events silently while `MATRIX_E2EE_MODE` is unset (which means `off`), as `deploy/fleet/README.md` states. Upstream's page says E2EE needs the `matrix-e2ee` extra and `libolm`. Install the extra (a no-op when it is already there):

   ```bash
   hermes pm install --extra matrix-e2ee
   ```

   (`hermes pm install --help` lists `--extra NAME`; `matrix-e2ee` is an extra of Hermes's own `pyproject.toml`.) If it fails while building `python-olm`, list the packages in "Needs root", run them after the person's yes, and run it again. Good: the command ends without an error. Not good: any `olm` build error means the root packages are still missing.

2. **Log in as Iris and keep the token.** Iris's device must stay the same device: the repo's docs call it `HERMES` (`docs/voice/matrix-sends.md`), the gateway keeps its encryption keys in `~/.hermes/platforms/matrix/store/`, and the adapter refuses encryption when the local keys do not match those the server holds for the device (`deploy/fleet/README.md`). So log in once through the Matrix client API with the fixed `device_id` `HERMES` and keep that device. (Upstream's page also suggests copying a token out of an Element session: that token belongs to Element's device, not to Hermes's, and whether that works with encryption was not verified; avoid it.)

   **Not a documented procedure of this repo.** The repo names the device `HERMES` but gives no login command. The snippet below uses the standard Matrix `/_matrix/client/v3/login` call. It was run against a local stub server that answers like a homeserver (wrong password refused with the error code, right password writes the token line with mode 0600, a second run refuses because a token is already there); it was not run against a real homeserver. The password is read from `$SECRET_FILE` inside one Python process: it never appears on a command line, in a shell variable or in the output, and the token is appended to `~/.hermes/.env` without being printed. It sends the same `User-Agent` as the repo's room scripts (`iris-voice/0.1`, which a comment in `deploy/voice/create-voice-notes-room.py` says a Cloudflare proxy needed).

   ```bash
   HS='https://matrix.example.org'; IRIS_ID='@iris:example.org'; SECRET_FILE='/path/to/private/file'
   python3 -I - "$HS" "$IRIS_ID" "$SECRET_FILE" <<'PY'
   import json, os, sys, urllib.error, urllib.request
   hs, user, secret_file = sys.argv[1].rstrip("/"), sys.argv[2], sys.argv[3]
   env = os.path.expanduser("~/.hermes/.env")
   if os.path.exists(env) and any(l.startswith("MATRIX_ACCESS_TOKEN=") for l in open(env, encoding="utf-8")):
       sys.exit("MATRIX_ACCESS_TOKEN is already in ~/.hermes/.env; nothing done (a new login makes a new device: ask first)")
   with open(secret_file, encoding="utf-8") as fh:
       password = fh.read().rstrip("\n")
   body = json.dumps({"type": "m.login.password",
                      "identifier": {"type": "m.id.user", "user": user},
                      "password": password, "device_id": "HERMES",
                      "initial_device_display_name": "Hermes (Iris)"}).encode()
   req = urllib.request.Request(hs + "/_matrix/client/v3/login", data=body, method="POST",
                                headers={"Content-Type": "application/json", "User-Agent": "iris-voice/0.1"})
   try:
       with urllib.request.urlopen(req, timeout=30) as resp:
           answer = json.load(resp)
   except urllib.error.HTTPError as e:
       try:
           code = json.load(e).get("errcode", "")
       except ValueError:
           code = ""
       sys.exit(f"login failed: HTTP {e.code} {code}")
   token = answer.get("access_token")
   if not token:
       sys.exit("login failed: no access_token in the answer")
   old = os.umask(0o077)
   with open(env, "a", encoding="utf-8") as fh:
       fh.write("MATRIX_ACCESS_TOKEN=" + token + "\n")
   os.umask(old)
   os.chmod(env, 0o600)
   print("token written; device", answer.get("device_id"))
   PY
   rm -f "$SECRET_FILE"
   ```

   Good: it prints `token written; device HERMES`, and `grep -c '^MATRIX_ACCESS_TOKEN=' ~/.hermes/.env` prints `1`. Check the token against the server (it is passed through curl's config on standard input, not argv):

   ```bash
   key="$(grep '^MATRIX_ACCESS_TOKEN=' ~/.hermes/.env | head -n1 | cut -d= -f2- | tr -d "\"'")"
   printf 'header = "Authorization: Bearer %s"\n' "$key" | curl -s -m 15 -K - "$HS/_matrix/client/v3/account/whoami"; echo; unset key
   ```

   It prints `{"user_id":"@iris:example.org","device_id":"HERMES",...}` (a user id and a device id are not secrets). Not good: `login failed: HTTP 403 M_FORBIDDEN` means a wrong password; `M_UNKNOWN_TOKEN` from `whoami` a bad token; `login failed: no access_token` or another error code (the homeserver wants another login type, single sign-on for example, or rate-limits): stop and tell the person; the repo has no other login route.

   If the person gave a ready-made token instead of the password, append it the same way, from its private file, without printing it:

   ```bash
   python3 -I - "$SECRET_FILE" <<'PY'
   import os, sys
   env = os.path.expanduser("~/.hermes/.env")
   if os.path.exists(env) and any(l.startswith("MATRIX_ACCESS_TOKEN=") for l in open(env, encoding="utf-8")):
       sys.exit("MATRIX_ACCESS_TOKEN is already in ~/.hermes/.env; nothing done")
   token = open(sys.argv[1], encoding="utf-8").read().strip()
   old = os.umask(0o077)
   with open(env, "a", encoding="utf-8") as fh:
       fh.write("MATRIX_ACCESS_TOKEN=" + token + "\n")
   os.umask(old)
   os.chmod(env, 0o600)
   print("token written")
   PY
   rm -f "$SECRET_FILE"
   ```

   Then run the `whoami` check: its `device_id` is the device the token belongs to.

3. **Give Hermes the rest of its Matrix settings.** Add each line only when its count in "Check first" was `0` (these are Hermes's names, from upstream's Matrix page; `MATRIX_HOMESERVER`, `MATRIX_USER_ID` and `MATRIX_ALLOWED_USERS` are also the three the room scripts read, as their docstrings state). None of these values is secret:

   ```bash
   umask 077
   grep -q '^MATRIX_HOMESERVER=' ~/.hermes/.env || printf 'MATRIX_HOMESERVER=%s\n' 'https://matrix.example.org' >> ~/.hermes/.env
   grep -q '^MATRIX_USER_ID=' ~/.hermes/.env || printf 'MATRIX_USER_ID=%s\n' '@iris:example.org' >> ~/.hermes/.env
   grep -q '^MATRIX_ALLOWED_USERS=' ~/.hermes/.env || printf 'MATRIX_ALLOWED_USERS=%s\n' '@you:example.org' >> ~/.hermes/.env
   grep -q '^MATRIX_E2EE_MODE=' ~/.hermes/.env || printf 'MATRIX_E2EE_MODE=%s\n' optional >> ~/.hermes/.env
   chmod 600 ~/.hermes/.env
   ```

   Use the person's real address and ids. `optional` is what this repo's docs say Iris runs (`deploy/fleet/README.md`); `required` is the other accepted value. Upstream notes that Hermes can also log in at startup with `MATRIX_USER_ID` plus `MATRIX_PASSWORD`, but the room scripts below read `MATRIX_ACCESS_TOKEN` only (`missing from ...: MATRIX_ACCESS_TOKEN` otherwise), and a stored password is a secret kept for no reason: use the token. Do not restart the gateway yet.

4. **Create the voice notes room.** `deploy/voice/create-voice-notes-room.py` is a dry run unless given `--apply`. Options (`--help`): `--apply`, `--invite INVITE`, `--force`. It reads `MATRIX_HOMESERVER`, `MATRIX_ACCESS_TOKEN` and `MATRIX_USER_ID` from `~/.hermes/.env` (or `HERMES_ENV_FILE`) inside its own process and never prints the token; it invites `--invite` or else the first `MATRIX_ALLOWED_USERS` entry. Dry run first and read it:

   ```bash
   deploy/voice/create-voice-notes-room.py
   ```

   Good: it prints `DRY RUN (nothing sent). Would create the room as @iris:...`, a `POST .../createRoom`, `Authorization: Bearer <redacted>`, and a JSON body naming "Iris voice notes", `private_chat`, the invitee and the `m.room.encryption` state event (`m.megolm.v1.aes-sha2`). Not good: `missing from ...: MATRIX_...` means step 2 or 3 is incomplete; `no user to invite` means `MATRIX_ALLOWED_USERS` is empty.
   Then create it (a change on the person's homeserver, covered by their yes to the Matrix part; say what you are about to do):

   ```bash
   deploy/voice/create-voice-notes-room.py --apply
   ```

   It prints `Created Iris voice notes: !<id>:<server>` and saves the id to `~/.local/share/iris/voice-notes-room` (the directory is `$IRIS_DATA_DIR` when set). It refuses with `... already exists; pass --force to create another room` when the file is there: that is correct, leave it. It also prints a line saying to accept the invite in the invited user's Matrix client: tell the person to do that now (the room is invite-only; until they accept, they see nothing). Its other printed next step (add the id to the two room settings, then restart the gateway) is steps 5 and 7 below: the restart happens once, in step 7.

5. **Tell Hermes to admit the room, and make it the home room.** The room's id must be in both `MATRIX_ALLOWED_ROOMS` and `MATRIX_FREE_RESPONSE_ROOMS` (comma separated) in `~/.hermes/.env`, so the person can talk to Hermes in it without mentioning it (`docs/voice/install.md`). Upstream says use the internal room id (`!...`), not an alias. This keeps any ids already there, backs the file up first, keeps the mode, and prints only the variable names and how many ids each holds:

   ```bash
   cp -p ~/.hermes/.env ~/.hermes/.env.before-iris
   python3 -I - "$(cat ~/.local/share/iris/voice-notes-room)" <<'PY'
   import os, sys
   room = sys.argv[1].strip()
   path = os.path.expanduser("~/.hermes/.env")
   lines = open(path).read().splitlines()
   for name in ("MATRIX_ALLOWED_ROOMS", "MATRIX_FREE_RESPONSE_ROOMS"):
       for i, line in enumerate(lines):
           if line.startswith(name + "="):
               ids = [x.strip() for x in line.split("=", 1)[1].strip().strip("\"'").split(",") if x.strip()]
               if room not in ids:
                   ids.append(room)
               lines[i] = name + "=" + ",".join(ids)
               break
       else:
           ids = [room]
           lines.append(name + "=" + room)
       print(name, "holds", len(ids), "room id(s)")
   mode = os.stat(path).st_mode & 0o777
   with open(path, "w") as f:
       f.write("\n".join(lines) + "\n")
   os.chmod(path, mode)
   PY
   ```

   Good: it prints one line per variable. `~/.hermes/.env.before-iris` holds the token too (mode kept by `cp -p`): delete it after the test in step 7 passes.

   The home room. The target `matrix` is the gateway's Matrix home room, not a named room. Programs that tell the owner (`iris-deploy-check` summary line, the mail job, the nightly update report, `t3-links-renew` failures, presence, notifications, the morning brief when away, the weekly learning report) now post to the owner channel, `IRIS_OWNER_TARGET` (set during setup in `iris-setup-site`), which is `matrix` by default (presence and notifications use the voice notes room when its file exists, else the home room); with the Hermes Mobile app (`push`) or another platform chosen there, they reach the home room only as the fallback when that channel cannot send (`docs/voice/matrix-sends.md`). Without a home room the outbox answers `no Matrix home room is configured` (`hermes/plugins/matrix-outbox/__init__.py`) and those posts fail. The repo does not set a home room or say which room it should be. **Not a documented procedure of this repo:** Hermes reads `MATRIX_HOME_ROOM` from `~/.hermes/.env` (seen in its Matrix adapter; its setup wizard and the `/sethome` command in a Matrix room write the same setting). For a person with one Iris room, the voice notes room is the natural home room. When the count in "Check first" was `0`:

   ```bash
   grep -q '^MATRIX_HOME_ROOM=' ~/.hermes/.env || printf 'MATRIX_HOME_ROOM=%s\n' "$(cat ~/.local/share/iris/voice-notes-room)" >> ~/.hermes/.env
   ```

   A home room the person already set is kept. This was read, not run: the proof is the deploy check in `iris-setup-voice`, whose summary line goes to the home room.

6. **Optional: the work room and `work-mark`** (only when the person said yes to question 4). `docs/voice/work-room.md` and `deploy/hermes/make-work-room.py` explain it: anything that counts as work (a header line `=> work` in Hermes's reply, a work term in the words, or a work tool used by the run) is posted to a second private encrypted room "Iris · Work", never to the voice notes room. Options (`--help`): `--dry-run` (the default), `--apply`, `--adopt`, `--invite INVITE`, `--force`. It needs the same three `MATRIX_*` settings, so even its dry run needs steps 2 and 3. Dry run, then create:

   ```bash
   deploy/hermes/make-work-room.py
   deploy/hermes/make-work-room.py --apply
   ```

   It writes the id to `~/.local/share/iris/work-room` (mode 0600), refuses to replace an existing id file without `--force`, and refuses an id equal to the voice notes room's. Tell the person to accept the invite. Alternative, if they prefer to make the room in Element: they create an encrypted room named exactly `Iris · Work`, invite Iris, and once the gateway runs with Matrix (after step 7) Iris joins; then run `deploy/hermes/make-work-room.py --adopt --apply` (it needs exactly one joined room of that name, encrypted, with nobody but Iris and the invited user in it). Do not add this room to `MATRIX_ALLOWED_ROOMS` or `MATRIX_FREE_RESPONSE_ROOMS`: Iris only posts there. The relay reads the file on each post, so it needs no restart.

   Enable the `work-mark` plugin (it marks a run that used a work tool, so the relay posts it to the work room; `iris-setup-hermes` step 8 describes it), before the restart in step 7:

   ```bash
   hermes plugins enable work-mark --no-allow-tool-override
   ```

   The terms that always mean work are a site file: `iris-setup-site` step 8 writes `~/.config/iris/work-terms`.

7. **Restart the gateway once, then send a test line.** Every `.env` line and the plugin above load when the gateway starts. This is this skill's only restart. Before it, recommend (do not force) one more setting, so a message sent to Iris while the gateway restarts, for example in the nightly update, is answered afterwards instead of skipped (the log line is `initial sync skipped N message(s) older than startup`). In `~/.hermes/config.yaml`, under `platforms.matrix.extra`, set `catch_up_window_seconds: 900`. It is off by default (0), is clamped to 0 to 86400, and replays at most the newest 20 messages per room and 100 in all from after Hermes's saved sync checkpoint (`docs/voice/matrix-sends.md` has the limits). Edit the YAML with the person's yes, keep the rest of the file as it is, and do it before the restart below so it loads with it.

   ```bash
   systemctl --user restart hermes-gateway
   sleep 10; iris-matrix-send --ping; echo "exit $?"
   ```

   Good: `exit 0`. If it prints a reason with exit `1`, wait ten seconds and try once more (the adapter connects after the start), then read "When it goes wrong". Then post to the voice notes room. `iris-matrix-send` is the only way Iris programs post (`docs/voice/matrix-sends.md`). Its options (`iris-matrix-send --help`, from `services/iris-matrix-send/src/help.rs`): `-q`, `-t/--to TARGET` (`push` for the Hermes Mobile app, text only, falling back to the home room; `matrix` for the gateway's home room, or `matrix:<room>[:<thread-event-id>]`), `--socket SOCKET`, `--timeout TIMEOUT` (default 120 seconds), `--text-only`, `--ping`; the message is the argument or, with none or `-`, standard input. A target is a room id, never a room name or `#alias`:

   ```bash
   iris-matrix-send --text-only -t "matrix:$(cat ~/.local/share/iris/voice-notes-room)" "Iris setup test: if you can read this, posting works."
   echo "exit $?"
   ```

   Good: `exit 0` and the line appears in the room in the person's client within seconds (ask them to look; it is encrypted, so only a client with the room's keys shows it). Exit `1` is a refusal or failure (the message is printed), `2` usage, `3` no socket. Exit `0` with `queued: the homeserver is unreachable; the gateway will retry` on stderr and no `sent` is not a failure: the homeserver was unreachable, the gateway holds the post and sends it when it can (`docs/voice/matrix-sends.md`).
   Why not `hermes send`: the running gateway holds one encrypted device; a separate `hermes send` process builds its own adapter on the same keys, advances ratchets the gateway also holds, and the person's phone then shows "Waiting for this message". `matrix-outbox` sends from inside the gateway instead. Never use `hermes send -t matrix` for any test or script here.
   When the line arrived: `rm -f ~/.hermes/.env.before-iris`.

8. **The relay, only on a re-run.** On a first setup the relay is not installed yet: `iris-setup-voice` starts it after this skill. On a later run where this skill made a new voice notes room, the running relay still holds the old id (it reads the file once, at start): restart it once, `systemctl --user restart iris-voice-relay`. Do not touch `iris-listen`.

## Verify

```bash
systemctl --user is-active hermes-gateway                    # active
iris-matrix-send --ping; echo "exit $?"                      # exit 0
test -s ~/.local/share/iris/voice-notes-room && echo "voice notes room id file present"
for k in MATRIX_ALLOWED_ROOMS MATRIX_FREE_RESPONSE_ROOMS; do
  grep "^${k}=" ~/.hermes/.env | grep -c -F "$(cat ~/.local/share/iris/voice-notes-room)"   # 1 each
done
grep -c '^MATRIX_HOME_ROOM=' ~/.hermes/.env                  # 1
iris-matrix-send --text-only -t "matrix:$(cat ~/.local/share/iris/voice-notes-room)" "verify" ; echo "exit $?"   # exit 0
```

(The greps print only counts.) Done when: the gateway is `active`, `--ping` exits 0, the id file is non-empty, both room variables contain the id, a home room is set, the person saw the test line, and, for the work room, `test -s ~/.local/share/iris/work-room` succeeds, the work room id is in neither room variable, and `hermes plugins list --plain | grep work-mark` shows `enabled`. After `iris-setup-voice`, the relay journal (`journalctl --user -u iris-voice-relay -n 30 --no-pager`) must not show `matrix post failed` after a real voice session.

## What is lost if Matrix stops working later

Read from `services/iris-voice-relay/iris_voice_relay.py` and `docs/voice/`, not run. With the room file in place but the gateway or its Matrix connection down, the relay keeps running: the wake word, speech recognition, local commands, the fast tier, Hermes answers and spoken replies work; each post fails with `matrix post failed (exit N)` in the relay journal and the next one proceeds. Lost meanwhile: the written record of each session, background job results (posted to Matrix; nothing is spoken unless `IRIS_BG_RESULT=speak` is set in `~/.hermes/.env`, per `docs/voice/background-jobs.md`), the work room, notices while the person is away (`docs/voice/notifications.md`), the long-reply notice "the rest is in the voice notes room", and talking to Hermes in text.

## Tell the person

- What works now: Iris's account is connected through Hermes; "Iris voice notes" exists, encrypted, and each voice session will be written there once the voice loop runs; the test line was posted.
- What to try: write in the room; Hermes answers without a mention (the room is in `MATRIX_FREE_RESPONSE_ROOMS`).
- What they must do: accept the invitation(s) in their own Matrix client; on a new device, verify it so older messages decrypt (their client's own flow).
- What was skipped: the work room (and why).
- That the password was used once and not stored; the token lives in `~/.hermes/.env`, private. The home room setting is not a step this repo documents (step 5).

## When it goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| `iris-matrix-send` exits 3 ("no socket") | Gateway down, `matrix-outbox` not enabled, or the gateway not restarted after enabling it | `iris-setup-hermes` steps 8 and 10 |
| `iris-matrix-send --ping` exits 1 with a reason | The gateway is up but its Matrix adapter is not connected (a restart or reconnect in progress, a bad token or homeserver address, or encryption support missing) | Wait ten seconds and retry; `journalctl --user -u hermes-gateway -n 50 --no-pager` (do not paste tokens); check steps 1 to 3 |
| A post to target `matrix` fails with `no Matrix home room is configured` | No `MATRIX_HOME_ROOM` | Step 5, then one gateway restart |
| Posts arrive as "Waiting for this message" on the phone | A one-shot `hermes send` (or another process) used Iris's device, or the device changed after the keys were made | Never use `hermes send`; keep the device `HERMES`; if the keys are already out of step, ask the person before resetting the crypto store `~/.hermes/platforms/matrix/store/` (that is destructive) |
| `missing from ~/.hermes/.env: MATRIX_...` from a room script | A required setting is absent (the scripts need `MATRIX_HOMESERVER`, `MATRIX_ACCESS_TOKEN`, `MATRIX_USER_ID`) | Steps 2 and 3. A password-only setup does not satisfy them |
| `no user to invite: pass --invite or set MATRIX_ALLOWED_USERS` | Empty `MATRIX_ALLOWED_USERS` | Step 3, or `--invite @you:example.org` |
| `homeserver answered HTTP 403: ... 1010` (or a 403 from a proxy in front of the server) | A proxy rejects the client; the scripts set their own user agent (`USER_AGENT` in the script) for that reason | Ask the person whether their server sits behind such a proxy; the repo has no other fix |
| `... already exists; pass --force to create another room` | A room id file exists | Leave it; use the id in it. `--force` only when the person asks for a new room |
| `homeserver answered HTTP 401` or `M_UNKNOWN_TOKEN` | Token invalid or the device was logged out | Step 2 again after removing the old `MATRIX_ACCESS_TOKEN` line with the person's yes (a new login replaces the device: tell the person encryption keys are tied to it) |
| The person cannot see the room | Invite not accepted | They accept it in their client |
| Hermes does not answer in the voice notes room | The id is not in `MATRIX_FREE_RESPONSE_ROOMS` or `MATRIX_ALLOWED_ROOMS`, the sender is not in `MATRIX_ALLOWED_USERS`, or the gateway was not restarted | Step 5, then step 7's restart |
| Hermes sees no messages in encrypted rooms and logs nothing | `MATRIX_E2EE_MODE` unset or `off` drops encrypted events silently (`deploy/fleet/README.md`) | Step 3 |
| The relay exits with "No such file ... voice-notes-room" | Step 4 not done | Step 4 |
| Work posts vanish | No work room file: the relay logs `work post dropped: no work room` and posts the session nowhere (never to the voice notes room), per `docs/voice/work-room.md` | Step 6 |
| `make-work-room.py --adopt` says N rooms are called "Iris · Work" | Zero or more than one joined room has that name | Make exactly one, invite Iris, wait for the join |

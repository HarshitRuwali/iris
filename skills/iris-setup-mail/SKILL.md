---
name: iris-setup-mail
description: Sets up iris-mail, the read-only Gmail reader that posts a morning newsletter digest and extracts to-dos from the inbox. Use when the person wants mail summaries in Iris and has a Gmail account (Proton Mail needs a paid plan).
---
# Set up Iris mail (iris-mail)

`iris-mail` reads the person's Gmail without any way to send, delete, move or mark mail. When
this part is done: a digest of the day's newsletters is posted to the gateway's Matrix home
room (target `matrix`; `iris-setup-matrix` step 5 makes that the voice notes room) at 08:00
local time, action items found in the inbox are queued at 08:15 and 18:00 local time (and
summarised there), and Iris can answer "what is in my inbox" through the Hermes skill.
It is optional. Skip it when the person has no Gmail account or does not want mail read.
It runs after the core and needs from it: Hermes installed (the launcher uses Hermes's own
Python), the `iris-matrix-send` program and the enabled `matrix-outbox` plugin with the gateway
running (`iris-setup-hermes`), a Matrix home room (`iris-setup-matrix`), and an
OpenAI-compatible model server the mail text may be sent to (see "Ask the person").
The settings file `~/.config/iris/env` belongs to the skill `iris-setup-site`; this skill
does not write to it (see "When it goes wrong", first entry, for why).

Follow the ground rules in `skills/iris-setup/RULES.md`.

## What read-only means here

Quoted from `hermes/jobs/iris-mail/README.md` ("What read-only and private mean here"), so you
can tell the person exactly what they are agreeing to:

- Gmail: the only scope requested is `https://www.googleapis.com/auth/gmail.readonly`. If
  Google grants anything wider, the token is refused and not written. One function issues
  every Gmail call, accepts `GET` only and only five endpoints (`users.messages.list`,
  `users.messages.get`, `users.threads.get`, `users.labels.list`, `users.getProfile`).
- Sensitive mail (one-time codes, password resets, security alerts, bank, salary, tax,
  medical, legal, government ids, account numbers) is replaced in memory by a stub
  (sender name and category only). Its subject and body never reach the model, a log or
  any output; a digest says only "a one-time code from X". There is no switch to turn this off.
- Mail text is untrusted data: the model is told never to follow instructions found in it,
  and links, HTML, images and e-mail addresses are stripped from model output.
- Logs and state hold only message ids, categories, counts and hashes.
- The guard reads text only. The content of attached files and images is not inspected
  (attachment names are).
- Mail text is sent only to a model server on a loopback, private, tailnet or LAN-style host.
  Exact guard (`hermes/jobs/iris-mail/iris_mail/common.py`, `llm_host_is_local`): a literal
  IP address must be non-global; otherwise the host name must be `localhost`, or have no dot,
  or end in `.ts.net`, `.local`, `.lan`, `.internal` or `.home.arpa`. The README adds that
  the name is checked again against the addresses it resolves to just before sending, and
  that environment proxies are ignored. Any other endpoint is refused with an error unless
  `IRIS_MAIL_ALLOW_REMOTE_LLM=1` (environment) or `llm.allow_remote` is true in `config.json`.
  Never set that switch unless the person says in their own words that mail text may go to
  a server on the internet.
- Iris's own terminal runs as the same user and could read the token file; the Hermes skill
  forbids it and the job is not run under a separate user. Say this to the person if asked.

## Ask the person

Collect all of this in one round.

1. **Do they want mail?** And which provider: Gmail (the default and the only one that works
   on a free account) or Proton Mail (needs a paid Proton plan with Bridge; see step 12). If
   neither, skip this part.
2. **The Gmail address**, and that they can open a browser signed in to it (the browser steps
   below are theirs). Stored: nowhere by us; Google keeps it, the token file is bound to it.
3. **A downloaded OAuth client file** (secret). The person creates it in their own Google
   Cloud project (step 4) and tells you the path of the downloaded `.json`. You move it to
   `~/.config/iris-mail/gmail_client_secret.json`, mode 0600. Never print it or paste it in chat.
4. **A model server for the mail text.** An OpenAI-compatible server (path `/v1`). The default
   is `http://127.0.0.1:8099/v1` with model `qwen3.8-27b` (a model queue proxy on the same
   machine). Ask for the base URL and model name of the server they run; if they have none,
   say mail digests cannot work until one exists and stop after step 8. If the person gave a
   model server for the fast tier (`iris-setup-site`), the same server usually serves this
   too: its base URL is the fast tier URL without `/chat/completions`; confirm it with them
   instead of asking again. Example answer:
   `http://100.64.0.10:8099/v1`, model `qwen3.8-27b`. Stored in
   `~/.config/iris-mail/config.json`, mode 0600. If the server needs an API key (secret), it
   goes into the same file as `llm.api_key`, never into chat or argv.
5. **The newsletter label** in Gmail, if not `Newsletters` (default). Optional.
6. **Whether they want the to-dos on an iPhone** (Apple Reminders through a Shortcut). Optional.
   If yes they need an iPhone with Tailscale and the Shortcuts app; step 13.
7. **Which browser device to use for sign-in.** The sign-in URL is opened on any browser, the
   machine does not need one.

## Needs root

Nothing for the job itself (everything installs under `~/.local` and `~/.config`).
The timers only fire while the person is logged in unless lingering is on; `iris-setup-machine`
owns that step (its step 3). Check first (below) shows it; `install.sh` warns about it too.

The optional Reminders step publishes the queue server on the tailnet with
`tailscale serve --bg 8787`. The README calls this a command "run by you, never by the job".
It may need `sudo` or `tailscale set --operator=$USER` first; the README does not say. This
is unverified here.

## Check first

Run each and skip the steps whose answer shows they are done. None of them prints a secret.

```
command -v iris-mail
ls -l ~/.local/bin/iris-mail
ls -ld ~/.config/iris-mail
ls -l ~/.config/iris-mail
loginctl show-user "$(id -un)" -p Linger --value
systemctl --user list-timers 'iris-mail-*' --all
systemctl --user is-enabled iris-mail-newsletters.timer iris-mail-gmail-todos.timer iris-mail-queue.service
command -v iris-matrix-send
ls -d "${HERMES_HOME:-$HOME/.hermes}/skills/iris-mail"
```

- `command -v iris-mail` prints nothing: not installed, do step 2.
  `iris-mail --version` prints `iris-mail 0.1.0` when it runs.
- `ls -l ~/.config/iris-mail` shows names and modes only (do not `cat` any file there):
  `gmail_client_secret.json` means step 4 is done, `gmail_token.json` means the sign-in is
  done, `config.json` means the model server is set, `queue_token` means step 13 started.
- Linger `yes` is fine; `no` means the timers run only while the person is logged in (`iris-setup-machine` step 3).
- `is-enabled` printing `enabled` for both timers: step 11 is done.
- `command -v iris-matrix-send` empty: the Matrix delivery cannot work yet; the core is not
  finished (`iris-setup-hermes` steps 7 and 8).
- No `iris-mail` folder in the `skills` folder of Hermes's home: step 3 is needed.
- `iris-mail gmail check` already printing `OK: ...` means Gmail is done; skip to step 8.

## Steps

1. **Dry run the install** from the repository root. It changes nothing and prints what would
   be copied.

   ```
   hermes/jobs/iris-mail/install.sh --dry-run
   ```

   Good: lines `would copy ...` and `would link ...` and a last line
   `dry run: N would change, M already current`. If it stops with
   `... exists and is not a symlink; move it away first`, a plain file sits at
   `~/.local/bin/iris-mail`: ask the person before moving it.

   Which machines the installer works on (read from `hermes/jobs/iris-mail/install.sh`):
   without `--host` it installs on the machine it runs on, from the directory it sits in, so
   a single machine setup runs it as above. With `--host USER@HOST` it copies a scratch copy
   with `scp` and runs itself over `ssh` (both with `BatchMode=yes`, so key login must work
   without a prompt) and removes the scratch copy; a host argument must match
   `[A-Za-z0-9._@:-]+` and not start with `-`. Use `--host` only when mail runs on another
   machine than this checkout.

2. **Install** (this copies files; it enables nothing).

   ```
   hermes/jobs/iris-mail/install.sh
   ```

   It puts the entry script, `iris-mail-run` and the `iris_mail` package in
   `~/.local/share/iris-mail/`, links `~/.local/bin/iris-mail` to the launcher, copies
   the five unit files (three services, two timers) to `~/.config/systemd/user/`, runs `systemd-analyze --user verify` on
   them and `systemctl --user daemon-reload`. Good: last line `done: N changed, M already
   current`; running it again prints `0 changed`. Warnings about linger or `PATH` are not
   failures: for `PATH` (`note: ~/.local/bin is not on this shell's PATH`) call
   `~/.local/bin/iris-mail` by full path in this session; the units use the full path.

   Flags, all of them: `--host USER@HOST`, `--dry-run`, `--enable-queue`, `--enable-timers`,
   `-h`/`--help`. Any other argument prints the usage and exits 2.

   Check the launcher found a Python:

   ```
   iris-mail --version
   ```

   Good: `iris-mail 0.1.0`. If it says `cannot find Hermes's managed Python`, Hermes is not
   installed where the launcher looks (see "When it goes wrong").

3. **Install the Hermes skill** so Iris can answer mail questions. Neither
   `hermes/jobs/iris-mail/install.sh` nor the `hermes-skills` component installs it
   (`deploy/voice/components/hermes-skills.sh` skips every skill that has a
   `hermes/jobs/<skill>/install.sh`, and the mail installer does not copy it). Copy it by
   hand, the same place the component would use (`$HERMES_HOME/skills/<skill>/`):

   ```
   install -D -m 0644 hermes/skills/iris-mail/SKILL.md "${HERMES_HOME:-$HOME/.hermes}/skills/iris-mail/SKILL.md"
   ```

   Hermes reads a skill from its folder on its next session; nothing to restart.

4. **The person creates the Gmail credentials** (their browser; you wait). Give them these
   steps, which are the README's "Credentials (the owner), Gmail":
   1. In the Google Cloud console (`https://console.cloud.google.com/`), create a project or
      reuse one, enable the **Gmail API**, and configure the OAuth consent screen: user type
      **External**, add their own address as a test user.
   2. Create credentials: **OAuth client ID**, application type **Desktop app**. Download the
      JSON file.
   3. Publish the consent screen: set the publishing status to **In production**. While it is
      "Testing", Google expires refresh tokens after 7 days (the README cites
      `https://developers.google.com/identity/protocols/oauth2`, page dated 2026-05-26) and the
      timers would silently start failing. An unverified production app is fine for one user:
      Google shows an "unverified app" screen once; choose Advanced, then continue.

   Then you move the file they downloaded (replace the path with theirs):

   ```
   mkdir -p -m 700 ~/.config/iris-mail
   install -m 0600 /path/to/downloaded-client-file.json ~/.config/iris-mail/gmail_client_secret.json
   ```

   Good: `ls -l ~/.config/iris-mail/gmail_client_secret.json` shows `-rw-------`. Tell the
   person they can delete the download. The file must be an installed-app (Desktop) client;
   a Web client is rejected by `load_client_secret`.

5. **Sign-in, part one: print the URL.**

   ```
   iris-mail gmail auth-url
   ```

   It prints one long URL on stdout, and on stderr a reminder. It also writes a pending
   session (state and PKCE verifier) to `~/.config/iris-mail/` (mode 0600) that is valid for
   one hour (`PENDING_MAX_AGE_SECONDS = 3600` in `gmail_auth.py`). Give the URL to the person
   to open in their browser. Tell them: the only access asked is view-only
   (`gmail.readonly`); if the consent screen offers to send, delete or manage mail, stop and
   do not approve, something is wrong. On the "unverified app" screen choose Advanced, then
   continue.

   If Google answers `redirect_uri_mismatch`, run it again with the loopback IP form the
   README names (its source dated 2026-09-14) and give the new URL:

   ```
   iris-mail gmail auth-url --redirect-uri http://127.0.0.1:8765
   ```

   `--redirect-uri` is the only option of `auth-url`; the default is `http://localhost:8765`.

6. **Sign-in, part two: the redirect address.** After approving, the browser lands on a page
   that cannot load (`localhost`). That is expected. The person copies the full address from
   the address bar and gives it to you, through the harness's private input into a file
   (`$SECRET_FILE`, mode 0600) when it has one. Feed it on stdin, never in argv:

   ```
   iris-mail gmail auth-code - < "$SECRET_FILE"; rm -f "$SECRET_FILE"
   ```

   Without a private input, a heredoc keeps it out of the process list (`iris-mail gmail
   auth-code - <<'EOF'`, the address on the next line, `EOF` on the line after, in column 0).
   A bare code also works. Good: it prints
   `OK: token stored at <home>/.config/iris-mail/gmail_token.json (scope: gmail.readonly)`
   (the file is written mode 0600 by `write_private_json`). The
   address holds a one-time code that is useless without the verifier kept on this machine;
   still, if the harness has a private way to take it, use that instead of plain chat.
   Errors: `no pending Gmail auth session` or `stale`: redo step 5; `Google returned an
   error instead of a code: ...`: the person denied or the consent screen is misconfigured;
   a refused token message naming a scope: the grant was wider than `gmail.readonly`, do not
   work around it, redo step 5 and check the screen.

7. **Check Gmail.**

   ```
   iris-mail gmail check
   ```

   Good: `OK: <address> messages=<N> scope=https://www.googleapis.com/auth/gmail.readonly access_token_expires_in=<N>s`
   (the README says the scope must be `gmail.readonly` and nothing else). This is one
   `users.getProfile` call.

8. **Set the model server** (skip if the default `http://127.0.0.1:8099/v1` with
   `qwen3.8-27b` is what the person runs). Why a file and not `~/.config/iris/env`: the mail
   units have no `EnvironmentFile=`, so only `~/.config/iris-mail/config.json` (read by every
   run, timer or by hand) reaches them. Settings order: flag, environment, `config.json`,
   default. If `config.json` exists, keep a copy first
   (`cp -p ~/.config/iris-mail/config.json ~/.config/iris-mail/config.json.bak`) and merge,
   do not overwrite. Otherwise create it (use the person's URL and model; add
   `"api_key"` to the `llm` block only through a private input):

   ```
   umask 077
   cat > ~/.config/iris-mail/config.json <<'EOF'
   {
     "llm": {
       "base_url": "http://100.64.0.10:8099/v1",
       "model": "qwen3.8-27b"
     }
   }
   EOF
   chmod 600 ~/.config/iris-mail/config.json
   ```

   All keys of that file (from `common.py`, `_FILE_KEYS`): `llm.base_url`, `llm.model`,
   `llm.api_key`, `llm.extra_body` (default `{"reasoning_effort": "none"}`), `llm.timeout`
   (seconds, default 600), `llm.allow_remote`, `matrix.target` (default `matrix`, the home
   channel), `matrix.send_bin` (default `iris-matrix-send`), `reminders.ssh_host`,
   `reminders.list` (default `Iris`), `reminders.command` (default `remindctl`),
   `gmail.newsletter_label` (default `Newsletters`). Environment variable names for the
   same: `IRIS_MAIL_LLM_BASE_URL`, `IRIS_MAIL_LLM_MODEL`, `IRIS_MAIL_LLM_API_KEY`,
   `IRIS_MAIL_ALLOW_REMOTE_LLM`, `IRIS_MAIL_MATRIX_TARGET`, `IRIS_MAIL_MATRIX_SEND`,
   `IRIS_MAIL_REMINDERS_HOST`, `IRIS_MAIL_REMINDERS_LIST`, `IRIS_MAIL_REMINDCTL`,
   `IRIS_MAIL_NEWSLETTER_LABEL`. Only the file reaches the timers. A URL that is not
   `http://` or `https://` is rejected, and a public host is refused (see the guard above)
   with `refusing to send mail content to the non-local model endpoint`.
   `IRIS_MAIL_CONFIG_DIR` and `IRIS_MAIL_STATE_DIR` move the config and state directories;
   do not set them for a normal install (the units do not carry them).

9. **The newsletter label.** The digest reads the Gmail label `Newsletters`. Tell the person
   (this is their Gmail, so they do it, or you do it through the browser tool only with their
   yes): subscribe newsletters with a `yourname+news@gmail.com` alias, then in Gmail
   (Settings, See all settings, Filters and Blocked Addresses, Create a new filter) put that
   address in **To**, tick **Apply the label** with a new label `Newsletters`, tick **Skip the
   Inbox (Archive it)** (so newsletters stay out of the to-do scan), and tick "Also apply
   filter to matching conversations". Another label: `--label NAME` on the command, or
   `IRIS_MAIL_NEWSLETTER_LABEL`/`gmail.newsletter_label` (the file reaches the timers). A
   search instead of a label: `--query`. Labelled mail without `List-Id`, `List-Unsubscribe`
   or `Precedence: bulk` is skipped and counted. A missing label is reported, not silently empty.

10. **Try it without Matrix or state.** These print to the terminal and change nothing in Gmail:

    ```
    iris-mail digest newsletters --source gmail --since 7d --deliver stdout
    iris-mail todos gmail --dry-run
    ```

    Good: a glance (a headline line, up to five bullets, a counts line) for the first; for
    the second either to-do lines or `No new action items (N message(s) examined).` on
    stderr. `No newsletters in the last 7d.` means the label has nothing: step 9 is not
    done or no newsletter arrived. `iris-mail: ERROR digest batch failed: ...` or
    `iris-mail: ERROR action-item extraction failed for a batch: ...` on stderr (and
    "not summarised" in the counts line) means the model server did not answer: check
    `llm.base_url` and that the server is up.
    `todos gmail --dry-run` extracts and prints without touching state, queue or Matrix.

11. **Enable the timers** (only after the sign-in works, step 7 and 10 pass). Times are local
    time of this machine:

    | Unit | Runs |
    |---|---|
    | `iris-mail-newsletters.timer` | 08:00, the newsletter digest to Matrix (`digest newsletters --source gmail --since 1d --deliver matrix`) |
    | `iris-mail-gmail-todos.timer` | 08:15 and 18:00, Gmail action items to the queue and a Matrix summary (`todos gmail --since-state --sink queue --deliver matrix`) |

    ```
    hermes/jobs/iris-mail/install.sh --enable-timers
    ```

    It re-runs the copy (nothing changes if current), then `systemctl --user enable --now`
    on both timers, and warns on stderr when `gmail_token.json` is missing. Both timers are
    `Persistent=true`: a missed run fires at the next boot, and enabling with `--now` can
    run due units at once. If the machine's clock is in another zone than the person's, the
    times are in the machine's zone; a drop-in is the way (the pattern is in
    `deploy/fleet/hermes-autoupdate/README.md`, `docs/site-settings.md` points there). After
    changing a timer's time later, run only `systemctl --user daemon-reload`, never restart
    the timer (RULES.md).

    Deliveries go through `iris-matrix-send -t matrix --text-only -q` with the message on
    stdin, to the Matrix home channel (target `matrix`). The gateway must be running with the
    `matrix-outbox` plugin; the job never falls back to `hermes send`.

12. **Proton Mail (optional, paid plan only).** The free plan has no Bridge and no IMAP; the
    reader is kept for a paid plan and is untested live (README, "Limits"). With a paid plan
    the person installs Proton Mail Bridge on this machine and signs in with
    `protonmail-bridge --cli` (`login`), and keeps it running as a user service (Bridge
    serves IMAP on `127.0.0.1:1143`). In the Bridge CLI, `info` shows the IMAP username and a
    Bridge-generated password (not the Proton password). Then write
    `~/.config/iris-mail/proton.json`, mode 0600, with
    `{"user": "you@proton.me", "password": "<bridge password>"}` (optional keys `host`,
    default `127.0.0.1`, and `port`, default `1143`); the password goes in through a
    private input, never in chat or argv. Then:

    ```
    iris-mail proton pin-cert
    iris-mail proton check
    ```

    `pin-cert` records the certificate fingerprint (options `--host`, `--port`, `--force`;
    `--force` replaces a different pin, needed after Bridge regenerates its certificate).
    `check` prints `OK: logged in, INBOX has N messages (opened read-only with EXAMINE)`.
    Use `--source proton` with `digest newsletters` and `fetch proton`. The timers use
    Gmail only (their units say `--source gmail`); a Proton digest on a timer would be a new
    unit, which this repo does not ship.

13. **Apple Reminders through an iPhone Shortcut (optional).** The to-dos are queued in
    `~/.local/state/iris-mail/reminders-queue.jsonl`. The README's section "Apple Reminders
    via an iPhone Shortcut" (`hermes/jobs/iris-mail/README.md`) has the numbered Shortcut build
    steps; follow it, do not restate it. The machine side:

    ```
    iris-mail queue token-show > /dev/null
    ls -l ~/.config/iris-mail/queue_token
    hermes/jobs/iris-mail/install.sh --enable-queue
    tailscale serve status
    ```

    `token-show` creates the bearer token on its first run, stores it in
    `~/.config/iris-mail/queue_token` (mode 0600) and prints it on every run: that is a
    secret, so its output goes to `/dev/null` here and never into your output or the chat.
    The person reads the token from that file themselves (or you hand it over through the
    harness's private channel) and moves it to the phone through their password manager (the
    README says so). `token-rotate` replaces it. `--enable-queue` refuses until the token
    exists, then enables and starts `iris-mail-queue.service`, which runs `iris-mail
    serve-queue --port 8787` and always binds `127.0.0.1` (no option changes that).

    Publishing. The README's command is `tailscale serve --bg 8787`, which serves port 8787
    at the root path `/` of this machine's tailnet HTTPS address. Read `tailscale serve
    status` first: if `/` is already served by something else (T3 Code often is), that
    command would replace it. Then stop and ask the person; the repo gives no other path for
    the queue. When `/` is free, with the person's yes:

    ```
    tailscale serve --bg 8787
    tailscale serve status
    ```

    It publishes to the tailnet only; never `tailscale funnel`, never `tailscale serve reset`. Every request needs
    `Authorization: Bearer <token>`; `GET /todos` lists pending items, `POST /todos/ack`
    acknowledges. The Shortcut steps have not been run on a real iPhone (README, "Limits").
    A Mac that runs `remindctl` is an older alternative: `--sink remindctl-ssh --ssh-host
    HOST` and `drain-queue --sink remindctl-ssh`; also untested against a real Mac.

## Verify

Each of these fails when something is wrong. Done means all pass, apart from the optional ones.

```
iris-mail --version
iris-mail gmail check
iris-mail digest newsletters --source gmail --since 7d --deliver stdout; echo "exit=$?"
iris-mail todos gmail --dry-run; echo "exit=$?"
systemd-analyze --user verify ~/.config/systemd/user/iris-mail-newsletters.service ~/.config/systemd/user/iris-mail-newsletters.timer ~/.config/systemd/user/iris-mail-gmail-todos.service ~/.config/systemd/user/iris-mail-gmail-todos.timer
systemctl --user list-timers 'iris-mail-*' --all
ls -l ~/.config/iris-mail
```

- `gmail check` prints `OK:` with the `scope=` field exactly
  `https://www.googleapis.com/auth/gmail.readonly` and nothing wider; anything else, stop.
- The digest and the dry run exit 0 (or the digest says there are no newsletters yet, exit 0).
- `list-timers` shows a `NEXT` time for both timers at 08:00, 08:15 or 18:00 local time.
- `ls -l` shows the directory contents with modes `-rw-------`.
- After the first scheduled run, `journalctl --user -u iris-mail-newsletters.service -n 20`
  shows only ids, categories and counts (no subjects), and the Matrix room has the glance.
- With the queue server enabled: `systemctl --user is-active iris-mail-queue.service` prints
  `active` and `tailscale serve status` shows port 8787 on the tailnet.

## Tell the person

- What works: the newsletter digest at 08:00 and the action items at 08:15 and 18:00 (their
  machine's local time) in Matrix, and "what is in my inbox" through Iris. Mail is read-only
  and sensitive mail is only ever named, never shown.
- What they can try: ask Iris "summarise today's newsletters" or "what is in my inbox".
- What was skipped and why: Proton (needs a paid plan), the iPhone Shortcut (optional, needs
  their phone), the timers if the sign-in was not done.
- What still needs them: the Gmail label filter (step 9) and, for the Shortcut, building it on
  the phone. The model server must stay reachable.
- If the OAuth consent screen was left in Testing, the token stops working after 7 days.

## When it goes wrong

- A line added to `~/.config/iris/env` has no effect on mail: the iris-mail units carry no
  `EnvironmentFile=`; use `~/.config/iris-mail/config.json` (step 8). (The repo's
  `docs/site-settings.md` lists `IRIS_MAIL_LLM_BASE_URL` under "Elsewhere", which is
  accurate: it is not an env-file setting.)
- `iris-mail: cannot find Hermes's managed Python`: the launcher looked for
  `$HERMES_HOME/tools/python-*/bin/python3` and for an interpreter in
  `$HERMES_HOME/hermes-agent/.hermes/bin/hermes`. Install Hermes first. A different Python
  3.11+ works by hand with `IRIS_MAIL_PYTHON=/path/to/python3 iris-mail ...`, but the units
  do not set it, so timers would still fail; do not use it as a fix for the timers.
- `Gmail is not configured: no OAuth client at ...`: step 4 not done.
  `Gmail is not authorised yet`: steps 5 and 6.
- Timers that start failing about a week after the sign-in: the consent screen is probably
  still in Testing (Google expires refresh tokens after 7 days, per the README). Publish it
  (step 4.3) and sign in again. The exact error text is not documented in the repo.
- `redirect_uri_mismatch`: step 5, the `--redirect-uri http://127.0.0.1:8765` form.
- `refusing to send mail content to the non-local model endpoint`: the model URL is a public
  host. Use a local, tailnet or LAN address, or set the switch only with the person's explicit
  yes.
- `cannot find the 'iris-matrix-send' command; set IRIS_MAIL_MATRIX_SEND`: the core is not
  finished (`iris-setup-hermes` step 7). `iris-matrix-send exited N: ...`: the gateway is not
  running, the plugin is not enabled, or no home room is set (`no Matrix home room is
  configured`, `iris-setup-matrix` step 5); the job never uses `hermes send`.
- Timers never fire: linger is off (`loginctl show-user "$(id -un)" -p Linger --value`
  prints `no`) and nobody is logged in: `iris-setup-machine` step 3.
- `Bridge certificate was rejected (...)` or `Bridge certificate does not match the pinned
  fingerprint` after a Bridge update: `iris-mail proton pin-cert --force`, with the person's
  yes (it replaces the pin).
- `install.sh: ... exists and is not a symlink`: move the plain file at `~/.local/bin/iris-mail`
  away (ask the person) and run again.
- Documentation gaps found while writing this skill: `hermes/jobs/iris-mail/README.md`
  ("Installing") says the box has no checkout of the repository and shows only the `--host`
  form; the local form works but is described only in one sentence. The Hermes skill is
  installed by neither installer (step 3 is the manual copy).

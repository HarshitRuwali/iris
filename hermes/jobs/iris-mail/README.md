# iris-mail

Read-only mail access for Iris (the desk assistant, a Hermes Agent on the box).

- **Newsletters:** read the day's newsletters (from a Gmail label by default), keep what is
  worth attention, drop the filler, post a glance to Matrix.
- **Gmail to-dos:** read new inbox mail, extract real action items (bills, deadlines,
  replies owed, appointments, deliveries) and queue them. An iPhone Shortcut pulls the
  queue into Apple Reminders.
- **On demand:** Iris answers "what is in my inbox" and "summarise today's newsletters"
  through the skill in `hermes/skills/iris-mail/SKILL.md`.
- **Calendar and important mail:** Iris reads the calendar ("what is on today", "find the
  dentist appointment so I can set a reminder"), creates events when asked (never edits or
  deletes one), and summarises mail from real people over the last few days. Two Google
  accounts are supported, `personal` and `work`, each with its own sign-in.
- **Proton Mail:** the IMAP reader is kept for a paid plan. The free plan has no Bridge, so
  it needs a paid Proton plan (Bridge) and is unused for now.

Standard library only. It runs under Hermes's own interpreter and installs nothing.

## What "read-only" and "private" mean here

| Where | Guard |
| --- | --- |
| Google OAuth | Each account's token may hold exactly these scopes: `https://www.googleapis.com/auth/gmail.readonly` (required) and `https://www.googleapis.com/auth/calendar.events` (optional). The request uses `include_granted_scopes=false`. If Google grants anything wider, or no Gmail scope, the token is refused and never written. The scopes are re-checked on every load and refresh. `calendar.events` lets a token read, create, change and delete events on the account's calendars, and nothing about calendar settings or sharing; iris-mail's own code only reads and creates (next two rows). |
| Gmail API | One function (`gmail_request` in `iris_mail/gmail_api.py`) issues every call. It accepts `GET` only, on five endpoints: `users.messages.list`, `users.messages.get`, `users.threads.get`, `users.labels.list`, `users.getProfile`. Anything else raises before a socket is opened. |
| Calendar API | One function (`calendar_request` in `iris_mail/calendar_api.py`) issues every call, on four endpoints: `calendarList.list`, `events.list`, `events.get` (all `GET`) and `events.insert` (`POST`). Anything else (update, patch, delete, move, import, quickAdd, ACL, settings) raises before a socket is opened. `events.insert` is further limited to the `primary` calendar, no query parameters, and a body of `id`, `summary`, `description`, `start`, `end` and `reminders` only, so no attendee is ever invited. It is never retried. |
| Proton IMAP | `EXAMINE` (via `select(..., readonly=True)`) and `FETCH ... BODY.PEEK[...]` only. A subclass of `imaplib.IMAP4` refuses every other command at the wire (`STORE`, `COPY`, `MOVE`, `EXPUNGE`, `APPEND`, `DELETE`, `SELECT`, ...), and the mailbox wrapper validates fetch specs so a bare `BODY[]` or `RFC822` (which would set `\Seen`) is rejected. The Bridge certificate is pinned. |
| Sensitive mail | A deterministic guard runs in memory right after fetch, for every source and every command, and replaces sensitive messages with a stub. See below. There is no switch to turn it off. |
| Calendar text | Untrusted data, like mail. Titles and locations lose links, domains, e-mail addresses, phone numbers, `MEDIA:` tags and control characters and are clipped; an event whose text is itself a secret (a one-time code, an ID or card number) keeps its time and loses its title. Other topics stay readable, so "Doctor appointment" can be found and reminded about. Descriptions and attendee lists are never fetched into output. |
| Mail content | Untrusted data. Prompts tell the model never to follow instructions found in mail, each message sits between delimiters containing a per-run random token, model output is stripped of links, HTML and images, and extracted to-dos are validated strictly. |
| Model | Local by default (`qwen3.8-27b` on a model server on this machine). Mail content is only sent to a loopback, private, tailnet or LAN-style host (checked by name, including numeric forms, and again against the addresses the name resolves to just before sending); environment proxies are ignored; any other endpoint is refused unless you set `IRIS_MAIL_ALLOW_REMOTE_LLM=1`. No other code path sends mail content anywhere except the Matrix message you asked for. |
| Logs and state | Only message ids, categories, counts and hashes. No subject, body or snippet is logged at any level, and unexpected errors print the exception type, never its text. |

## Sensitive-mail guard

The owner's rule: sensitive information is not read or logged; just say something is there.
`classify_sensitive` (in `iris_mail/mailparse.py`, rules in `iris_mail/sensitive.py`) judges
each message from everything iris-mail could later output: sender, subject, attachment names,
the To, Cc, List-Id and Message-ID headers, the plain body, the HTML source (so link targets
count), the text converted from HTML, the provider snippet, and Gmail label names. Line breaks,
tabs and non-breaking spaces count as single spaces, so a code on its own line or in its own
table cell is still next to its label. A message too large to scan completely (over 2 million
characters of text) is treated as sensitive, never scanned in part. A sensitive message is
replaced by a stub, and nothing else survives:

```
{"id": "...", "from_name": "HDFC Bank", "category": "otp", "sensitive": true}
```

No subject, snippet or body, so the original never reaches the model, a log, a state file or
any output. Output mentions it only as "a one-time code from HDFC Bank", "a bank statement
from ..." or in the counts line ("2 sensitive (1 OTP, 1 statement)").

| Category | Examples caught |
| --- | --- |
| `otp` | one-time and verification codes, 2FA and sign-in codes, a 4 to 8 digit code near a code word |
| `password_reset` | password resets, magic and sign-in links (also in HTML link targets) |
| `security_alert` | new sign-in, suspicious activity, account locked |
| `bank_transaction` | debit and credit alerts, UPI/IMPS/NEFT references, balances |
| `bank_statement` | statements, minimum amount due, statement period |
| `salary_slip`, `tax_document` | payslips, Form 16, income tax notices and returns, GST |
| `medical`, `legal` | lab results, prescriptions, legal notices, court summons |
| `government_id` | PAN, Aadhaar in 4-4-4 form, SSN-like numbers, passport numbers |
| `financial_account` | Luhn-valid card numbers, IBANs (mod 97), IFSC codes, account numbers, mail from bank and payment senders |
| `unclassified` | the check itself failed; treated as sensitive (fails closed) |

The rules are one ordered table in `iris_mail/sensitive.py`; the first match decides the
category. They are deliberately broad: a false positive costs one line saying "a bank
statement from X", a false negative leaks content. Utility bills and ordinary delivery mail
stay readable.

Model text is also cleaned in code: no links, bare domains (any `label.label`, so some file
names and `Node.js` go too), e-mail addresses, phone numbers (any run of 8 or more digits),
`MEDIA:<path>` tags (the Matrix gateway would upload the named file) or em dashes survive into
a digest or a to-do, a "high" priority needs a due date within two
weeks (or overdue), and each to-do's notes start with the sender taken from the mail header,
not from the model.

To-dos: a sensitive stub never reaches the model. Categories that imply an action
(`bank_statement`, `tax_document`, `legal`) become a content-free item such as "Review
statement from HDFC Bank", with no amounts or numbers. OTPs, resets, alerts and the rest
never become to-dos.

Limits: the guard reads text. Content inside attached files or images is not inspected
(attachment names are). Regexes cannot catch everything (code words are matched in English,
Spanish, German, French and Hindi); add a rule to the table when you find a gap, and add the
message shape to `NEAR_MISSES` in `hermes/jobs/iris-mail/tests/test_sensitive.py`. The guard
protects what iris-mail outputs. Iris's own terminal runs as the same user and could read
`~/.config/iris-mail/google_token_<account>.json` and call Google directly; the skill forbids it, and
running the jobs under a separate user would enforce it.

## Output shape (CEO glance)

Every human-facing output is a glance: one headline line, at most five one-line bullets,
most important first, then one line of counts. No preamble and no closing.

```
Newsletters: 3 worth reading, 9 skipped
- The Systems Dispatch: Postgres 19 is out; version 14 reaches end of life on 12 November 2026.
- Market Brief: RBI held the repo rate at 5.50 percent.
Also: 2 without newsletter headers skipped, 2 sensitive (1 OTP, 1 statement)
```

The format is in the model's system prompt and is also enforced in code: bullets are parsed
from the reply (anything else is dropped), capped at five, ordered by the importance the
model gives them, and each line is trimmed. Headline and counts are computed in code.
Details only on request: `digest newsletters --detail` lists every newsletter's bullets,
and `fetch` returns full records for Iris (`--format glance` gives the no-model glance).

## Layout

```
hermes/jobs/iris-mail/
  install.sh                copies everything below to a host (see "Installing")
  iris-mail-run             launcher: finds Hermes's Python, runs in isolated mode
  iris-mail                 entry script
  iris_mail/                the package (sensitive.py is the guard, glance.py the output shape)
  systemd/                  user units and timers (installed, not enabled)
  tests/                    unittest suite, fixtures in tests/fixtures
hermes/skills/iris-mail/SKILL.md   what Iris is told about it
```

## Installing

The box has no checkout of this repo (git there is the owner's to set up), so iris-mail is
installed by copying, the way the hermes-autoupdate installer does it. From a
checkout on devbox:

```
hermes/jobs/iris-mail/install.sh --host owner@deskbox --dry-run
hermes/jobs/iris-mail/install.sh --host owner@deskbox
```

`owner@deskbox` is an example: use the user and host (or tailnet address) of your own box.

`--host` copies a scratch copy over with `scp`, runs the installer there over `ssh` and
removes the scratch copy. Without `--host` it installs on the machine it runs on, from the
directory it sits in, for example on the box from a copied directory.

It puts the entry script, the launcher and the `iris_mail` package in
`~/.local/share/iris-mail/`, symlinks `~/.local/bin/iris-mail` to the launcher (the box's
`~/.local/bin` is on the Hermes gateway's PATH, so Iris and the units call plain
`iris-mail`), copies the units to `~/.config/systemd/user/`, checks them with
`systemd-analyze --user verify` and runs `systemctl --user daemon-reload`.

- **Nothing is enabled unless asked.** `--enable-queue` enables and starts
  `iris-mail-queue.service` (it refuses until the queue token exists), `--enable-timers`
  enables and starts the two timers (it warns until the Gmail token exists). Enabling is
  idempotent and the installer never disables anything.
- **It is safe to run again.** A file is rewritten only when its content or mode differs,
  modules this version no longer ships are removed, and a second run reports
  `0 changed`. `--dry-run` shows what would change and changes nothing.
- A file that is not a symlink where `~/.local/bin/iris-mail` should be is never
  overwritten.
- User linger must be on (`loginctl enable-linger`) or the timers only fire while the user
  is logged in; the installer warns when it is off.

## Running it

After installing, `iris-mail` is a command:

```
iris-mail --help
```

The launcher (`iris-mail-run`) resolves Hermes's managed Python **at run time**, because
Hermes owns that directory and its auto-update can replace the Python version, so no unit
and no document pins an interpreter path. It takes the first of: `IRIS_MAIL_PYTHON` if
set (development and tests), the newest `$HERMES_HOME/tools/python-*/bin/python3` by version
(`HERMES_HOME` defaults to `~/.hermes`), or the interpreter named at the top of
`$HERMES_HOME/hermes-agent/.hermes/bin/hermes`. With none of these it stops with a message
saying where it looked. It then runs the entry script in isolated mode (`python3 -I`).

Each command has `--help`.

## Credentials (the owner)

Credentials live in `~/.config/iris-mail/` (mode 0700, files 0600). Nothing secret is
ever passed in argv, printed, or logged. The commands below tighten loose modes.

### Google: Gmail and Calendar (first run: the personal account)

One OAuth client (a Desktop app) signs in every account. Each account gets its own token
file, `~/.config/iris-mail/google_token_<account>.json`, holding Gmail read access and
calendar event access (see the guard table for the exact scopes). The browser that does the
consent runs on the same machine as iris-mail, so nothing has to be copied between devices.

An older install's `gmail_token.json` is renamed to `google_token_personal.json` the first
time iris-mail reads the personal token (mode 0600 kept; if both files exist the new one wins
and the old one is left alone).

1. In [Google Cloud console](https://console.cloud.google.com/), create a project (or reuse
   one) and enable both the **Gmail API** and the **Google Calendar API**.
2. Configure the OAuth consent screen: user type **External**, your own address as a test
   user.
3. Publish the consent screen: set its publishing status to **In production**. While it is
   "Testing", Google expires refresh tokens after 7 days
   ([source](https://developers.google.com/identity/protocols/oauth2), page dated 2026-05-26), and
   the timers and Iris's reads would silently start failing. An unverified production app
   is fine for one user: Google shows an "unverified app" screen once, choose Advanced,
   then continue.
4. Create credentials: **OAuth client ID**, application type **Desktop app**. Download the
   JSON. Because the browser is on this box it lands in `~/Downloads`. Move it into place
   (this expects exactly one `client_secret_*.json` in the folder) and remove the download:

   ```
   install -d -m 700 ~/.config/iris-mail
   install -m 600 ~/Downloads/client_secret_*.json ~/.config/iris-mail/gmail_client_secret.json
   rm ~/Downloads/client_secret_*.json
   ```

   `google_client_secret.json` is accepted as the file name too.
5. Sign the personal account in: `iris-mail google auth --account personal --listen`. It prints
   the consent URL and, when a display session and `xdg-open` exist, opens it in the default
   browser (`--no-open` prints only). It then waits up to 10 minutes on `127.0.0.1:8765` for
   Google's redirect (another port: `--port N`), checks the random `state` and completes
   the PKCE exchange, stores the token, shows "Signed in. You can close this tab." and exits.
   The consent screen asks for view-only Gmail and for viewing and editing events on your
   calendars. If it offers to send, delete or manage mail, or to manage calendar settings or
   sharing, stop: something is wrong. A mail-only sign-in is possible with `--gmail-only`;
   calendar commands then say that calendar is not granted. `--login-hint you@example.com`
   pre-selects the Google account.
6. `iris-mail google check --account personal` prints the Gmail address, message total and
   granted scopes, then a `calendar: OK` line. `calendars_read=1` is expected: the
   `calendar.events` scope does not allow listing calendars (`calendarList.list`), so only the
   primary calendar is read and written.

If the browser is on another machine, use the paste flow instead: `iris-mail gmail auth-url`
prints the URL, open it anywhere, and the browser lands on a page that cannot load
(`localhost`). Copy the full address from the address bar and feed it to the box without
putting it in argv: `iris-mail gmail auth-code -`, paste, press Enter, then Ctrl-D. A bare
code also works. If Google answers `redirect_uri_mismatch`, retry with
`iris-mail gmail auth-url --redirect-uri http://127.0.0.1:8765`
(Google's native-app guide, updated 2026-09-14, lists the loopback IP form first).

### Google: the work account (later, optional)

Skip this until the personal account works and a work room exists. Work content is
labelled `work` in every output and is only ever spoken: it is never posted to the personal
Matrix room (the skill says so; the scheduled digest and to-do jobs read the personal
account only).

1. Make sure you are signed in to the work Google account in the browser, then run
   `iris-mail google auth --account work --listen --login-hint you@work.example` and
   approve, as for the personal account. Check with `iris-mail google check --account work`.
2. A Google Workspace administrator can block third-party apps that are not
   allowlisted. The consent page then reads **Access blocked** and names your organisation's
   administrator, usually with `Error 400: admin_policy_enforced`. Nothing is stored. Either
   ask the administrator to allow the OAuth client, or, if you have rights in the work
   organisation, create the OAuth client inside its own Cloud project (the same two APIs,
   consent screen user type **Internal**, application type **Desktop app**) and save its
   JSON as `~/.config/iris-mail/google_client_secret_work.json`
   (`install -m 600` as above). An account's own client file is used for that account only;
   the personal account keeps the shared one.

### Newsletters in Gmail (the default source)

The digest reads a Gmail label (default `Newsletters`). The likely setup is to move the
newsletter subscriptions to Gmail, or to a Gmail `+news` alias:

1. Subscribe the newsletters with `yourname+news@gmail.com` instead of your plain address
   (mail to a `+` alias lands in the same inbox with the alias in the `To:` header).
2. In Gmail: Settings, See all settings, Filters and Blocked Addresses, Create a new filter.
   Put `yourname+news@gmail.com` in **To**, then Create filter, tick **Apply the label** and
   make a new label called `Newsletters`, and tick **Skip the Inbox (Archive it)** so
   newsletters stay out of the inbox and out of the to-do scan. Tick "Also apply filter to
   matching conversations" to label what is already there.
3. Check it: `iris-mail digest newsletters --source gmail --since 7d --deliver stdout`.

Use another label with `--label` (or `IRIS_MAIL_NEWSLETTER_LABEL`, or `gmail.newsletter_label`
in `config.json`), or a Gmail search with `--query`. Detection still applies as a filter:
labelled mail without `List-Id`, `List-Unsubscribe` or `Precedence: bulk` is skipped and
counted. If the label does not exist the command says so instead of returning nothing.

### Proton Mail (needs a paid plan: Bridge)

The free plan has no Bridge and no IMAP. The reader is kept, tested against a fake Bridge,
and unused until the account is upgraded. With a paid plan:

1. Install Proton Mail Bridge on the box, sign in with `protonmail-bridge --cli` (`login`),
   and keep it running as a user service. Bridge is what exposes IMAP on `127.0.0.1:1143`.
2. In the Bridge CLI run `info`. It shows the IMAP username and a Bridge-generated password;
   this is not your Proton password.
3. Write `~/.config/iris-mail/proton.json` (mode 0600):
   `{"user": "you@proton.me", "password": "<bridge password>"}`. Optional keys: `host`
   (default `127.0.0.1`) and `port` (default `1143`).
4. `iris-mail proton pin-cert` once. It prints the fingerprint it recorded. To check it
   against Bridge itself, export Bridge's certificate and compare with
   `openssl x509 -in cert.pem -noout -fingerprint -sha256`.
5. `iris-mail proton check` logs in, opens INBOX read-only and prints the message count.
   Then use `--source proton` with `digest newsletters` and `fetch proton`.

If Bridge regenerates its certificate (reinstall, update), connections fail with a
message pointing at `iris-mail proton pin-cert --force`.

### Apple Reminders via an iPhone Shortcut

The queue (`~/.local/state/iris-mail/reminders-queue.jsonl`) is the default sink. An iPhone
Shortcut pulls it once a day. The box serves it over HTTP on `127.0.0.1` only, and
`tailscale serve` publishes that to your tailnet and nothing else.

1. Create the bearer token: `iris-mail queue token-show`. It prints the token on the
   terminal and stores it (mode 0600) in `~/.config/iris-mail/queue_token`; that printed
   line is the only place it appears. Move it to the phone through a password manager, not
   through chat. `iris-mail queue token-rotate` replaces it (a running server accepts the
   new one at once).
2. Install and start the server unit (installed but not enabled by default): run
   `install.sh --enable-queue` (it refuses until step 1 has created the token), or
   `systemctl --user enable --now iris-mail-queue.service` on the box. It runs
   `iris-mail serve-queue --port 8787`, which always binds `127.0.0.1`; there is no option to
   change that.
3. Publish it to the tailnet only (run by you, never by the job):
   `tailscale serve --bg 8787`. Then `https://deskbox.example.ts.net/todos` answers on
   the tailnet. Check with `tailscale serve status`. Never use `tailscale funnel` for this.
4. Build the Shortcut (steps below). Tailscale on the iPhone must be connected, or the
   request fails and the queue simply stays pending until the next run.

Endpoints (every request, any method or path, needs `Authorization: Bearer <token>`;
otherwise the answer is a plain 401 that reveals nothing about the routes):

| Request | Answer |
| --- | --- |
| `GET /todos` | `{"items": [{"id", "title", "notes", "due", "priority"}], "count": N}`, oldest first, pending items only |
| `POST /todos/ack` | body is a JSON list of ids or `{"ids": [...]}`; answers `{"acked", "already_acked", "unknown"}`. Acked items move to `~/.local/state/iris-mail/reminders-delivered.jsonl`; unacked items stay pending. Acking twice is harmless. |

Build the Shortcut in the Shortcuts app. Make it as a normal shortcut first so you can test
it with the play button, then call it from the automation.

1. Shortcuts, **Shortcuts** tab, **+**. Name it `Iris Reminders`.
2. Add **Get Contents of URL**. URL: `https://deskbox.example.ts.net/todos`. Show
   More: Method **GET**, Headers, **Add new header**: key `Authorization`, text
   `Bearer ` followed by the token.
3. Add **Get Dictionary Value**: Get **Value** for key `items` in **Contents of URL**.
4. Add **Repeat with Each** over **Dictionary Value**. Inside it, add four **Get Dictionary
   Value** actions on **Repeat Item**, for the keys `title`, `notes`, `due` and `id`.
5. Still inside the loop add **If** (the `due` value **has any value**). In the If branch add
   **Get Dates from Input** on the `due` value, then **Add New Reminder** with the `title` as
   the reminder, **List** set to `Iris`, Show More: **Notes** the `notes` value and **Due
   Date** the date from **Get Dates from Input**. In the **Otherwise** branch add the same
   **Add New Reminder** without a due date. End If.
6. Still inside the loop add **Add to Variable**: the `id` value, variable name `Done`.
7. After **End Repeat** add **If** (**Done** has any value). Inside it add **Combine Text**
   on **Done** with a **Custom** separator of `","` (quote, comma, quote), then a **Text**
   action containing `{"ids":["` then the combined text then `"]}`.
8. Still inside that If add **Get Contents of URL**: URL
   `https://deskbox.example.ts.net/todos/ack`, Method **POST**, the same
   `Authorization` header plus header `Content-Type` with `application/json`, Request Body
   **File**, and choose the **Text** from the previous step. End If.
9. Test it with the play button. Items appear in the **Iris** list in Reminders. Run it
   again: nothing is added, because the ids were acked.
10. Automation tab, **+**, **Create Personal Automation**, **Time of Day**, 08:30, Daily.
    Add the action **Run Shortcut** and pick `Iris Reminders`. On the confirmation screen
    choose **Run Immediately** (not Ask Before Running) and turn off Notify When Run if you
    like.

If the ack request fails after reminders were added (for example the tailnet dropped), the
next run adds them again. That is the cost of a pull that acknowledges afterwards.

### Reminders over ssh (optional, instead of the Shortcut)

The older sink pushes to a Mac that runs `remindctl`: `--sink remindctl-ssh --ssh-host <host>`.
Make `ssh <host>` work without a prompt from the box (key auth, and connect once by hand so
the host key is known). Non-interactive ssh sessions on macOS often lack Homebrew on PATH;
if `remindctl` is not found, set `reminders.command` to its full path.

## Commands

```
iris-mail google auth --account personal --listen
iris-mail google auth --account work --listen --login-hint you@work.example
iris-mail google check --account all
iris-mail gmail auth-url
iris-mail gmail auth-code -
iris-mail gmail check
iris-mail gmail important --days 3 --account all
iris-mail gmail important --days 3 --account personal --format glance
iris-mail calendar today --account all
iris-mail calendar upcoming --hours 24 --account all --json
iris-mail calendar find "dentist" --days 14 --account all --json
iris-mail calendar add --title "Dentist" --start 2026-12-04T17:00 --minutes 60 --reminder-minutes 15 --dry-run
iris-mail calendar add --title "Dentist" --start 2026-12-04T17:00 --minutes 60 --reminder-minutes 15
iris-mail proton pin-cert
iris-mail proton check
iris-mail fetch gmail --query "in:inbox newer_than:1d" --max 20
iris-mail fetch gmail --query "in:inbox newer_than:1d" --max 20 --account work
iris-mail fetch gmail --query "in:inbox newer_than:1d" --format glance
iris-mail fetch proton --folder INBOX --since 1d --max 20 --newsletters-only
iris-mail digest newsletters --since 1d --deliver stdout
iris-mail digest newsletters --source gmail --label Newsletters --since 1d --detail
iris-mail digest newsletters --source proton --since 1d --deliver stdout
iris-mail todos gmail --since-state --sink queue --deliver stdout
iris-mail todos gmail --dry-run
iris-mail drain-queue --sink remindctl-ssh --ssh-host mac
iris-mail queue token-show
iris-mail queue token-rotate
iris-mail serve-queue --port 8787
```

Every Gmail and calendar command takes `--account NAME` (default `personal`). The names are
lowercase words; `all` (on the read commands that say so in `--help`) merges every signed-in
account, with each record carrying its `account`. `fetch gmail` reads one account. `todos`
and `digest` read the personal account only, on purpose: their output goes to the personal
Matrix room and to Apple Reminders.

`fetch` prints one JSON object per line: `id`, `threadId`, `from`, `to`, `date`, `subject`,
`snippet`, `labels`, `body` (plain text, HTML converted, truncated), `list_id`,
`has_list_unsubscribe`, `precedence`, `is_newsletter`, `attachments`, and `internal_date_ms`.
Sensitive messages come back as the stub described above, with `internal_date_ms` only.
A message is a newsletter when it has `List-Id` or `List-Unsubscribe`, or `Precedence: bulk`.
`--since` takes `6h`, `1d`, `2w` or `all`.

`gmail important` is "the mail that matters": it scans the inbox for the last `--days` (1 to 90,
default 3), up to `--max` messages per account, and keeps messages whose sender is a person.
The sensitive-mail guard has already replaced sensitive messages by stubs. The rest are
dropped when any of these says it is automated: `List-Id` or `List-Unsubscribe`,
`Precedence: bulk`, `list` or `junk`, `Auto-Submitted` other than `no`, a Gmail Promotions,
Social, Updates or Forums label (also excluded in the Gmail search), a role or machine
sender address (`no-reply`, `notifications`, `support`, `billing`, `info` and similar), a
bulk-mail service domain or a bulk subdomain (`email.`, `news.` and similar), or a sender
name such as "Acme Team". The rules are in `iris_mail/important.py` and unit-tested. Sensitive
stubs from machines (codes, alerts, statements) are counted and left out; a stub in any other
category (medical, legal and so on) stays as a stub. Output is JSON lines like `fetch` (with
`account`), then one `{"summary": ...}` line per account with the counts, and
`{"account", "error"}` for an account that failed (exit status 1, the others still answer).
`--format glance` prints the headline, at most five bullets and a counts line instead.

`calendar today`, `calendar upcoming --hours N` and `calendar find "text" --days N` print a
glance (headline, at most five bullets, an `Also:` line) or, with `--json`, one JSON object:
`accounts`, the `from` and `to` of the window, `events`, `notes` (an account signed in without
calendar access) and `errors`. Times are in Asia/Kolkata and events are merged across accounts
by start, each labelled `[personal]` or `[work]`. `find` is for resolving "the dentist
appointment" to start times: every word must appear in an event's title or place (Google's own
search also looks at descriptions and attendees; those matches are dropped), and the window runs
forward from now. Cancelled events and ones you declined are skipped, and the same event on two
calendars of one account appears once. Asked for one account that has no calendar access the
command fails with a plain message; under `all` that account is a note and the others answer.

`calendar add` creates one event on the account's primary calendar. `--start` and `--end` are
ISO times in Asia/Kolkata unless they carry an offset (`Z` or `+01:00`); give `--end` or
`--minutes`. `--reminder-minutes N` adds a popup reminder N minutes before (0 for at the start;
without it the calendar's own default applies). An event that starts more than a minute in the
past, or lasts longer than 24 hours, is refused unless `--force`. `--dry-run` prints the exact
event it would send and needs no sign-in. Without it the event is created and the command prints
its id and link. The event id is derived from the account, title and times, so running the same
command twice cannot create two events: the second is refused as already existing. There is
no command to edit or delete an event, and the code cannot issue one.

`digest newsletters` summarises per newsletter, a few bullets each, skipping promos and
footers, and prints the glance (or the per-newsletter detail with `--detail`).
`--source gmail` (default) reads the label or `--query`, `--source proton` needs a paid
Proton plan (Bridge), and `--source eml --eml-dir DIR` reads `.eml` files from a directory,
which is how it is tested offline. It posts nothing to Matrix when there are no newsletters.

`todos gmail` runs the default query
`in:inbox newer_than:2d -category:promotions -category:social -category:forums`
(override with `--query`). With `--since-state` it only looks at mail newer than the last
successful run and skips message ids it has already processed. Sinks:

| `--sink` | Effect |
| --- | --- |
| `queue` (default) | Append to `~/.local/state/iris-mail/reminders-queue.jsonl`; the Shortcut pulls from it (`serve-queue`). |
| `remindctl-ssh` | Queue first, then for each entry run `ssh <host> remindctl add --title T --list Iris [--due YYYY-MM-DD]`. Failures stay queued and are retried on the next run or with `drain-queue`. Delivered entries move to the delivered file. |
| `none` | Record items in state and report them, store nowhere. |

`--dry-run` extracts and prints without touching state, queue or Matrix.

Queue entries are JSON lines with `id`, `title`, `due`, `notes`, `source_id`, `priority`
(`high`, `medium`, `low`), `created_at`, `attempts`, `last_error`. The pull endpoint exposes
only `id`, `title`, `notes`, `due` and `priority`.

## Model and budget

Settings resolve in this order: flag, environment variable, `config.json`, default.

| Setting | Flag | Environment | `config.json` | Default |
| --- | --- | --- | --- | --- |
| Base URL | `--llm-base-url` | `IRIS_MAIL_LLM_BASE_URL` | `llm.base_url` | `http://127.0.0.1:8099/v1` |
| Model | `--llm-model` | `IRIS_MAIL_LLM_MODEL` | `llm.model` | `qwen3.8-27b` |
| API key | | `IRIS_MAIL_LLM_API_KEY` | `llm.api_key` | none (the proxy does not check one) |
| Extra request body | | | `llm.extra_body` | `{"reasoning_effort": "none"}` |
| Request timeout (s) | | | `llm.timeout` | `600` |
| Allow a non-local model endpoint | | `IRIS_MAIL_ALLOW_REMOTE_LLM` | `llm.allow_remote` | off |
| Newsletter label | `--label` | `IRIS_MAIL_NEWSLETTER_LABEL` | `gmail.newsletter_label` | `Newsletters` |
| Matrix target | | `IRIS_MAIL_MATRIX_TARGET` | `matrix.target` | `matrix` (home channel) |
| `iris-matrix-send` command | | `IRIS_MAIL_MATRIX_SEND` | `matrix.send_bin` | `iris-matrix-send` |
| Reminders ssh host | `--ssh-host` | `IRIS_MAIL_REMINDERS_HOST` | `reminders.ssh_host` | none |
| Reminders list | `--reminders-list` | `IRIS_MAIL_REMINDERS_LIST` | `reminders.list` | `Iris` |
| `remindctl` command | | `IRIS_MAIL_REMINDCTL` | `reminders.command` | `remindctl` |

The model has about 32k tokens of context per slot. Each newsletter is cut to 8,000
characters, calls are batched to about 20,000 characters of mail, replies are capped by
`max_tokens`, and thinking is off through `extra_body`. Other file locations can be moved
with `IRIS_MAIL_CONFIG_DIR` and `IRIS_MAIL_STATE_DIR`.

Delivery to Matrix is `iris-matrix-send -t matrix --text-only -q` with the message on stdin
(`--text-only`: a `MEDIA:<path>` line in mail or model text is posted as text and uploads
nothing). The message starts with the headline; nothing precedes it. The client hands the message to the running
Hermes gateway (the `matrix-outbox` plugin), which posts it with its own encrypted session.
The gateway must be running with the plugin enabled; the job never falls back to
`hermes send`, which would corrupt the gateway's encryption device.

## Scheduling

`install.sh` puts the units in `~/.config/systemd/user/` and enables none of them (see
"Installing"). Once the credentials above work, as the box user or through the installer:

```
hermes/jobs/iris-mail/install.sh --host owner@deskbox --enable-timers
hermes/jobs/iris-mail/install.sh --host owner@deskbox --enable-queue
```

The units run `%h/.local/bin/iris-mail`, the symlink to the launcher, and never an
interpreter path.

| Unit | Runs |
| --- | --- |
| `iris-mail-newsletters.timer` | 08:00 local time, the Gmail newsletter digest to Matrix |
| `iris-mail-gmail-todos.timer` | 08:15 and 18:00 local time, Gmail action items to the queue and a Matrix summary |
| `iris-mail-queue.service` | the queue pull server on `127.0.0.1:8787`, enabled with `--enable-queue` as in the Shortcut section |

Both timers are `Persistent=true`, so a missed run fires at the next boot. Logs:
`journalctl --user -u iris-mail-newsletters.service`.

## Tests

```
cd hermes/jobs/iris-mail
python -m unittest discover -s tests -t .
```

Fixtures only, no network: fake Gmail, OAuth, OpenAI-compatible and IMAP (with STARTTLS)
servers on localhost, and stubbed `hermes`, `ssh` and `remindctl` commands. The IMAP tests
mint throwaway certificates with the `openssl` command and are skipped without it. The
privacy tests plant sentinel strings in sensitive fixtures and search every output, model
request, state file and log record for them. CI runs the suite in the `iris-mail` job; the
repo-wide hooks are described in the top-level README.
`hermes/jobs/iris-mail/tests/test_docs.py` fails when this file, the units or the skill name
a command, flag or setting that the code does not have.

## Limits and open points

- The Shortcut steps were written from the Shortcuts app's action names and have not been
  run on a real iPhone; action labels vary a little between iOS versions.
- `remindctl-ssh` has not been run against a real Mac; it is tested against stubbed `ssh` and
  `remindctl`.
- Proton Bridge, Gmail, Calendar and the Matrix send were not exercised live; tests use fakes.
  Google's consent screens, the Workspace "Access blocked" page and the real
  `events.insert` reply were not seen; the code follows Google's published API reference.
- Work content is labelled and kept out of the scheduled jobs, but the voice relay posts each
  spoken reply to the voice notes room, so a work answer given out loud also appears there.
  A separate work room has to exist before work content is fully kept off personal rooms.
- Listing calendars needs a scope the allowed set does not include, so only each account's
  primary calendar is read and written; shared and secondary calendars are not seen.
- Dates in extracted to-dos must fall between 90 days ago and two years ahead, else the
  item is dropped as malformed. Items missing `priority` or with an unknown `source_id` are
  dropped too (the summary counts them).
- Only the newest 500 messages in a Proton window are scanned for newsletters.

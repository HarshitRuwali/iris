# iris-google

Gmail, Google Calendar and Google Tasks for Iris, through Google's hosted MCP servers. It reads
mail, calendar events and tasks, creates calendar events and tasks, and ticks or unticks a
task; it does nothing else. It is the replacement for
the REST calls of `hermes/jobs/iris-mail` (Python), which Google stops allowing for AI agents
from 2027-02-01. This crate does not change that job; it is the access layer a Rust job, or the
mail job through the command, can use instead. Hermes calls it through the skill
[`hermes/skills/iris-google`](../../hermes/skills/iris-google/SKILL.md), which answers calendar
questions, creates an event after the owner confirms it, and adds a task to every "remind me"
reminder; Gmail reads stay with the mail job's sensitive-mail guard. The OAuth flow, the MCP client, the tool
allowlist and the scope rules are in the library, [libs/iris-google](../../libs/iris-google/README.md);
this is the command line around it.

Output is one JSON object per line on stdout, and every one has `"account"` and `"type"`; the
one exception is `gmail raw` without `--out`, which writes the message itself. Diagnostics go
to stderr. A token, an authorization code and the client secret are never printed, logged or
put in an error.

## Two accounts, two tokens

Accounts are named (`personal`, later `work`). Each has its own Cloud project, OAuth client and
tokens, and every record says which account it came from, so work data is never mixed into
personal output.

Each account has two tokens, from two separate sign-ins:

| Token | File | Scopes | Used by |
|---|---|---|---|
| read | `read.json` | `gmail.readonly`, `calendar.events.readonly`, `calendar.calendarlist.readonly`, `tasks.readonly` | every read command |
| write | `write.json` | `calendar.events`, `tasks` | `calendar create`, `tasks add`, `tasks done`, `tasks undone` |

A token that was not granted the Tasks scopes (an older sign-in, or the scope unticked on the
consent screen) holds fewer scopes and stays valid: Gmail and Calendar keep working, and a
Tasks command fails with exit 3 and names the scope it lacks. Sign in again (step 6, and step
8 for the write token) to grant it.

The read commands never load the write token. Files live in `~/.config/iris-google/<account>/`
(directory mode 0700, files 0600; `IRIS_GOOGLE_DIR` moves the whole tree). `IRIS_GOOGLE_LOCALTIME`
and `IRIS_GOOGLE_ZONEINFO` point the time zone lookup of `tasks add` at another link and
zone directory (tests use them).

## Setup, once per account

The steps follow Google's pages (see Sources). Do them while signed in to the Google account
the data belongs to.

1. Pick the account and its Cloud project. A work account whose organisation blocks project
   creation needs an existing project, or the Project Creator role.
2. Create the OAuth client. The quick way is "Personal mode onboarding" in the Google Cloud
   console: choose the **Desktop app** variant (the page's button preselects Web application,
   which is for Claude and Antigravity), choose or create a personal-mode project, name the
   client, and leave **Use this client for an AI-powered agent** ticked. Without that box,
   requests fail with a generic `invalid token` error. Personal mode makes a client that works
   only for that Google account and needs no app verification or consent-screen setup.
3. Enable the services. The quick setup turns them on. For the custom setup (and for a work
   account), enable these five in the project:
   `gcloud services enable gmail.googleapis.com gmailmcp.googleapis.com calendar-json.googleapis.com calendarmcp.googleapis.com tasksmcp.googleapis.com --project=PROJECT_ID`
   (the Gmail API, the Gmail MCP API, the Google Calendar API, the Calendar MCP API and the
   Tasks MCP API; Google's guide says the Tasks MCP server needs no separate Tasks API, read
   2026-12-10). The
   custom setup also needs the Google Auth Platform branding and audience filled in, and, for
   an External app, the account added as a test user.
4. Scopes. In the custom setup, add them under Data Access: `gmail.readonly`,
   `calendar.events.readonly`, `calendar.calendarlist.readonly`, `tasks.readonly`, and, only
   if events or tasks will be created or ticked, `calendar.events` and `tasks`. Do not add
   anything else; a token that carries another scope is
   refused (see What is refused).
5. Put the client where the command looks for it: `~/.config/iris-google/<account>/client_secret.json`,
   mode 0600 (`chmod 600`). It is the JSON the console downloads for the client, with an
   `installed` section holding `client_id` and `client_secret`. A file that group or others can
   read is refused, and so is a Web application client's JSON.
6. Sign the read token in. Google does not allow the device flow for Gmail or Calendar scopes
   and the copy-and-paste flow is gone, so the redirect goes to `127.0.0.1` on the machine
   where this command runs. If the browser is on another machine, forward the port first, then
   run the command and open the URL it prints:
   `ssh -L 8765:127.0.0.1:8765 <the machine that runs iris-google>` and
   `iris-google auth --account personal --listen 8765`.
   With no way to forward a port, use `iris-google auth --account personal --paste`: open the
   URL, approve, copy the whole address of the page the browser lands on (it says it cannot
   connect; that is expected) and paste it on stdin.
7. Check it: `iris-google check --account personal` prints the granted scopes of each token,
   then calls `list_labels`, `list_calendars` and `list_task_lists`, and prints their counts only. A Tasks failure, or a read token without `tasks.readonly`, is a warning (`"warning":
   true` on its `check` record and a line on stderr) and leaves the exit status alone, so Gmail
   and Calendar are never reported as unavailable because of it. With only a write token,
   `check` says the read token is missing and exits 3.
8. Only if events or tasks should be created or ticked: sign the write token in with a
   separate, explicit `iris-google auth --account personal --write --listen 8765`. It asks for
   `calendar.events` and `tasks` and nothing else.

Setup that is repeated per account: a second account (`work`) repeats steps 1 to 8 with its
own project, client and files.

## Commands

| Command | Token | Prints |
|---|---|---|
| `auth --account NAME [--write] (--listen PORT \| --paste)` | | an `auth_url` record, then `signed_in` |
| `check --account NAME` | read | `token` per token present, `check` per server |
| `tools --account NAME` | read (or write) | `tool` per tool, then `tools` per server |
| `gmail search --account NAME --query Q [--max N]` | read | `thread` per thread, then `search` |
| `gmail raw --account NAME --id ID [--out FILE]` | read | the MIME bytes on stdout, or a `raw` record with `--out` |
| `gmail labels --account NAME` | read | `label` per label, then `labels` |
| `calendar events --account NAME --from T --to T [--calendar ID]` | read | `event` per event, then `events` |
| `calendar create --account NAME --title T --start T --end T [--description D] [--calendar ID] [--dry-run]` | write | `event_created` or `event_exists`; `dry_run` with `--dry-run` |
| `tasks lists --account NAME` | read | `task_list` per list, then `task_lists` |
| `tasks list --account NAME [--list ID] [--due-by DATE] [--show-completed]` | read | `task` per task, then `tasks` |
| `tasks add --account NAME --title T --due T [--notes N] [--list ID] [--timezone IANA] [--dry-run]` | write | `task_created` or `task_exists`; `dry_run` with `--dry-run` |
| `tasks done --account NAME --id ID` | write | `task_done` |
| `tasks undone --account NAME --id ID` | write | `task_undone` |

`iris-google --help` has the flags and the exit status. Times are RFC 3339 with an offset, like
`2026-12-05T10:00:00+05:30`.

- `gmail search` follows the server's page tokens until `--max` threads (default 20). The
  closing `search` record has `omitted_by_server`: what the server filtered out (spam,
  confidential-mode, encrypted, suspicious or prompt-injection content, an administrator's
  data policy), so a filtered result is never mistaken for an empty mailbox.
- `gmail raw` writes exactly the message Gmail holds. With `--out` the file is created with
  mode 0600 before anything is written to it.
- `calendar create` always sends `notificationLevel=NONE` (the server's default is `ALL`, which
  emails every attendee) and sends no attendees. `--dry-run` prints the request it would send
  and calls nothing; it reads no file either, so it works before any sign-in.
- `tasks add` makes a reminder (its `dry_run`, `task_created` and `task_exists` records carry
  `due_utc`, the instant in UTC, so the moment is stated whatever the zone): a task with a date and time, which Google Calendar shows with
  a checkbox. `--due` is RFC 3339 with an offset. The task's zone is `--timezone` when given,
  else this machine's zone (the target of `/etc/localtime`, for example `Asia/Kolkata`), so
  the day a Tasks app shows is the owner's day. The date and time go out as written in `--due`
  with that zone, and the offset in `--due` must be the zone's offset at that instant, read
  from the zone files under `/usr/share/zoneinfo`: `Z` with `Asia/Kolkata` is refused (exit 2),
  because it would create 13:00 Kolkata, not 13:00 UTC. A zone the machine has no file for, or
  one whose daylight saving rule for that date is not read, is refused when `--timezone` names
  it (give the time in UTC with `--timezone UTC` instead); when it is only the machine's
  default, or the machine has no zone, the instant is sent in UTC (date, time and `timeZone`
  UTC), which is exact. No deadline, recurrence or attachment is ever set. `--dry-run` prints
  the request and calls nothing; it needs no account, only the zone files.
- `tasks list` shows open tasks of every list unless `--list` names one; `--show-completed` adds ticked
  ones. `--due-by DATE` (`YYYY-MM-DD`) keeps tasks scheduled on or before that day, inclusive:
  `--due-by 2026-12-12` includes a task at 23:59 on the 12th, each in the zone it was saved
  with (the system zone for tasks this command made). Task ids come from `tasks list`; they are not the REST API's ids. `tasks list` reads at
  most 20 pages of 100 and says `more_than_returned: true` on its closing `tasks` record when
  it stopped with a next page left. `tasks lists` asks for 100 lists and says
  `more_than_returned` when the server has more, since the tool has no page token for lists.
- `tools` lists each server's tools next to the allowlist and marks the ones this command
  refuses to call, whatever the server offers.

### Creating an event: the duplicate check and its limits

The REST API let the client choose the event id, so inserting twice was harmless. The hosted
`create_event` has no such argument. So `calendar create` first runs `search_events` for the
title and, when it finds an event with exactly that title and the same start instant, prints
`event_exists` and creates nothing. The limits:

- `search_events` is a semantic search over the primary calendar only, with no time range. It
  may not return an exact match when many events resemble the title, and only its first few
  pages are read. A missed match creates a duplicate.
- Because it sees only the primary calendar, `--calendar` with any other calendar is refused
  (exit 4) rather than created unchecked.
- Two runs at the same moment can both find nothing and both create, and a search index that
  has not caught up with an event made a moment ago has the same effect.
- An event whose title was edited, or that was deleted, is not a match.

### Adding a task: the duplicate check and its limits

`create_task` takes no client-chosen id. So `tasks add` first runs `list_tasks` for the open
tasks of the list (the default list unless `--list`) scheduled on the day or days around the
new one, and when one has exactly the title and the same moment prints `task_exists` and
creates nothing. The limits:

- Only the first few pages of that window are read.
- A task the server reports in another zone than the one sent (say the account's own) is
  compared by instant, with that zone's offset read from the zone files; when this machine has
  no file for it, only the same date and time of day as sent is a match.
- Two runs at the same moment can both find nothing and both create.
- A ticked or deleted task, or one whose title was edited, is not a match.

## Exit status

| Code | Meaning |
|---|---|
| 0 | done |
| 1 | failed: the network, a timeout, the server's answer, a tool error |
| 2 | usage: a bad command line or argument |
| 3 | not set up: a file or a scope is missing; sign in or copy the client file |
| 4 | refused by a safety rule: a scope outside the allowlist, a tool off the allowlist, a file open to group or others, a URL that is not Google's, a redirect from another sign-in |
| 5 | an approval or policy stands in the way: the server asked for an approval, a user declined, an administrator blocked it |
| 6 | Google answered with an HTTP or OAuth error; the status and error class are on stderr |

## What is refused, and why

- **A token with a scope outside its allowlist.** A read token may carry only the four read
  scopes, a write token only `calendar.events` and `tasks`. The check runs on every sign-in, every load
  and every refresh; a refused token is not written. Reason: the scopes Google grants can be
  wider than what was asked for, and a read path must never hold a token that can write.
- **A tool off the allowlist.** A read token may call `search_threads`, `get_thread`,
  `get_message`, `list_labels`, `list_calendars`, `list_events`, `get_event`,
  `search_events`, `list_task_lists`, `list_tasks` and `get_task`; a write token only
  `create_event`, `create_task`, `complete_task`, `uncomplete_task` and the two searches
  `search_events` and `list_tasks`. Any other name is refused before a byte is sent, even
  though the servers list it. The Gmail server still lists its write tools on `/mcp/v1self`
  (trash, labels, filters, drafts), the Calendar server lists `update_event`, `delete_event`
  and `respond_to_event`, and the Tasks server lists `update_task` and `undelete_task` (and,
  on `/mcp/v1`, `delete_task`). Tasks are never edited or deleted: nothing here needs it, and a
  deleted task is gone from the owner's lists. `tools` shows them.
- **An approval.** The client declares no elicitation capability and never answers one. A
  call that needs a human's approval ends with exit 5; it is not replayed.
- **A credential file open to others.** Group or world access to `client_secret.json` or a
  token file is refused (`chmod 600`).
- **A URL that is not Google's.** Only `https` to a Google host (`googleapis.com`,
  `google.com`) and `http` to `127.0.0.1` are used, for the token endpoint and both servers.
  The `IRIS_GOOGLE_*` overrides (see `--help`) go through the same check. Redirects are never
  followed, so a bearer token cannot be sent on to another host.
- **A redirect from another sign-in.** The `state` must match; nothing is sent to Google
  otherwise.

## Google's terms for stored data

The Workspace AI Tools Addendum (<https://workspace.google.com/terms/ai-tools>, page last
modified 2026-11-24 as read on 2026-12-02) binds what a tool built on this command may keep.
Fragments of it, as read:

- "Google Technical Information" is data "obtained or derived from access to or interaction
  with the GWS Access Point(s)", with the examples "(including vector embeddings, memory
  indexes, user profiles, organizational graphs, and findings)"; it "does not include any user
  data".
- Additional Terms, 2(b): "Store any Google Technical Information for more than 30 days".
- 2(c): "Process any Google Technical Information for any purpose other than to fulfill active,
  user-authorized tasks".
- 2(d): "Retain any user data obtained via GWS Access Tools or any Google Technical Information"
  "after you have disconnected the GWS Access Tool or revoked its access".
- 2(f): "Use any user data or Google Technical Information for model training, fine-tuning,
  evaluation dataset building," "or model distillation".
- 2(a): do not "Store any user data obtained via GWS Access Tools, including via a Google MCP,"
  "in a manner prohibited by the GWS API Policies" or "otherwise process user data for any
  purpose other than to fulfill active, user-authorized tasks".

What that means here. This command keeps nothing: it writes no mail or event data to disk
except the MIME file that `gmail raw --out` is told to write, which belongs to the caller. A
program that builds on it must itself:

- keep any derived data (embeddings, memory indexes, summaries that act as profiles) for at
  most 30 days;
- never use Gmail or Calendar data in a training, fine-tuning, distillation or evaluation set
  (the corpus and the speech evaluation sets of this repository must never include any);
- delete what it holds when the account is disconnected (`iris-google` itself holds only the
  tokens, which are removed by deleting the account directory after revoking the app at
  <https://myaccount.google.com/permissions>).

## Not verified

No authenticated call to Google was made while building this, and no real token or client file
was read or created. Everything below is therefore unconfirmed:

- Whether consumer `@gmail.com` accounts are served by the hosted MCP servers. Google's pages
  say nothing either way; if they are not, `check` reports the exact HTTP status and error
  class the server answers with.
- Whether `/mcp/v1self` is the right Tasks endpoint for this use. Google's guide names only
  `/mcp/v1` for Tasks and says `/mcp/v1self` is the fallback for hosts without form
  elicitation, which it withholds only from People and Classroom; an unauthenticated
  tools/list on 2026-12-10 answered on `/mcp/v1self` with eight tools, without
  `delete_task`. That is the default, for the same reason as Gmail's: no approval prompt can
  be answered here. Override with `IRIS_GOOGLE_TASKS_URL`.
- How a Tasks app shows a task whose zone is UTC and whose time falls on another date at the
  owner's place (for example 01:00 local is the previous day in UTC). The machine's zone, or
  `--timezone`, sends the local wall clock instead, which is why it is the default. No real
  account was used to look.
- Whether `create_task` needs a human approval for a client with no elicitation capability;
  if it does, `tasks add` ends with exit 5 and nothing is created.
- Whether the Calendar server has a `/mcp/v1self` endpoint. Google documents only `/mcp/v1`
  for Calendar, so that is the default; the Gmail default is `/mcp/v1self`. Override with
  `IRIS_GOOGLE_CALENDAR_URL`.
- That a Desktop client made in personal mode accepts a loopback redirect for these scopes.
  Google's installed-application page documents it for Desktop clients, and its device-flow
  page lists no Gmail or Calendar scope as allowed; the MCP pages mention neither.
- Whether `list_events` and `create_event` accept times with an offset or `Z`. The tool schemas
  prefer local times without one and allow an offset "if the user themselves stated one".
- The encoding of the `raw` field of `get_message`: the schema says "raw MIME message content"
  and no more. The decoder accepts both base64 alphabets, padded or not.
- The shape of real answers. They are taken from the recorded tool schemas (see
  [the fixtures](../../libs/iris-google/tests/fixtures/README.md)), not from a real reply.
- Whether `create_event` needs a human approval for a client that declares no elicitation
  capability. Google's pages say sensitive actions such as modifying shared events do, and
  list no tool as exempt. If it does, `calendar create` ends with exit 5 and nothing is
  created; the Calendar server has no documented variant for such clients.
- Whether the stateless servers accept `notifications/initialized`; it is sent and any failure
  is ignored.
- The exact labels of the Cloud console pages beyond the ones quoted from Google's guides, and
  whether the console offers "Download JSON" for a personal-mode client; if not, write
  `{"installed": {"client_id": "...", "client_secret": "..."}}` by hand.
- That the quotes of the addendum above are complete: they were read through a page fetcher
  that returns fragments. Re-read the page before relying on them.

## Sources

Read on 2026-12-02:

- <https://developers.google.com/workspace/guides/configure-mcp-servers>: endpoints, transport
  (Streamable HTTP), the AI-agent client option, personal mode, scopes, `/mcp/v1self`.
- <https://developers.google.com/workspace/gmail/api/guides/configure-mcp-server.md.txt> and
  <https://developers.google.com/workspace/calendar/api/guides/configure-mcp-server.md.txt>:
  the setup steps and the service names to enable.
- <https://developers.google.com/workspace/gmail/api/reference/mcp.md.txt> and
  <https://developers.google.com/workspace/calendar/api/v3/reference/mcp.md.txt>: the tool lists.
- <https://developers.google.com/workspace/guides/configure-mcp-servers>, again on
  2026-12-10: the Tasks MCP server (`tasksmcp.googleapis.com`, no separate Tasks API needed,
  scopes `tasks` and `tasks.readonly`). The Tasks tool schemas are from an unauthenticated
  tools/list of `/mcp/v1self` on the same day.
- <https://developers.google.com/workspace/guides/mcp-elicitation.md.txt>: what a client with
  no elicitation capability receives (the `-32021` error), and the shapes of denied and
  blocked results.
- <https://developers.google.com/identity/protocols/oauth2/native-app>: the authorization and
  token endpoints, PKCE, loopback redirects, the refresh request.
- <https://developers.google.com/identity/protocols/oauth2/limited-input-device>: the device
  flow's allowed scopes.
- <https://developers.google.com/workspace/tools-safety> and
  <https://workspace.google.com/terms/ai-tools>: the 2027-02-01 requirement and the terms.

## Tests

`cargo test -p iris-google` runs the command against fake token and MCP servers on
`127.0.0.1` in a temporary home; nothing touches the network or a real credential directory.
`cargo test -p iris-google-access` runs the library's tests the same way. Details of what they
cover are in the library's README.

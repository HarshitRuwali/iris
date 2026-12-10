# iris-google

Gmail and Google Calendar for Iris, through Google's hosted MCP servers. It reads mail and
calendar events, and creates calendar events; it does nothing else. It is the replacement for
the REST calls of `hermes/jobs/iris-mail` (Python), which Google stops allowing for AI agents
from 2027-02-01. This crate does not change that job; it is the access layer a Rust job, or the
mail job through the command, can use instead. Hermes calls it through the skill
[`hermes/skills/iris-google`](../../hermes/skills/iris-google/SKILL.md), which answers calendar
and Gmail questions and creates an event only when the owner asks. The OAuth flow, the MCP client, the tool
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
| read | `read.json` | `gmail.readonly`, `calendar.events.readonly`, `calendar.calendarlist.readonly` | everything except `calendar create` |
| write | `write.json` | exactly `calendar.events` | `calendar create` only |

The read commands never load the write token. Files live in `~/.config/iris-google/<account>/`
(directory mode 0700, files 0600; `IRIS_GOOGLE_DIR` moves the whole tree).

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
   account), enable these four in the project:
   `gcloud services enable gmail.googleapis.com gmailmcp.googleapis.com calendar-json.googleapis.com calendarmcp.googleapis.com --project=PROJECT_ID`
   (the Gmail API, the Gmail MCP API, the Google Calendar API and the Calendar MCP API). The
   custom setup also needs the Google Auth Platform branding and audience filled in, and, for
   an External app, the account added as a test user.
4. Scopes. In the custom setup, add them under Data Access: `gmail.readonly`,
   `calendar.events.readonly`, `calendar.calendarlist.readonly`, and, only if events will be
   created, `calendar.events`. Do not add anything else; a token that carries another scope is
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
   then calls `list_labels` and `list_calendars` and prints their counts only.
8. Only if events should be created: sign the write token in with a separate, explicit
   `iris-google auth --account personal --write --listen 8765`. It asks for `calendar.events`
   and nothing else.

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

- **A token with a scope outside its allowlist.** A read token may carry only the three read
  scopes, a write token exactly `calendar.events`. The check runs on every sign-in, every load
  and every refresh; a refused token is not written. Reason: the scopes Google grants can be
  wider than what was asked for, and a read path must never hold a token that can write.
- **A tool off the allowlist.** A read token may call `search_threads`, `get_thread`,
  `get_message`, `list_labels`, `list_calendars`, `list_events`, `get_event` and
  `search_events`; a write token only `create_event` and `search_events`. Any other name is
  refused before a byte is sent, even though the servers list it. The Gmail server still lists
  its write tools on `/mcp/v1self` (trash, labels, filters, drafts), and the Calendar server
  lists `update_event`, `delete_event` and `respond_to_event`. `tools` shows them.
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

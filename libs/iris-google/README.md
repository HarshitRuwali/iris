# iris-google-access

The library behind the [`iris-google`](../../services/iris-google/README.md) command: OAuth sign-in,
an MCP client and typed Gmail, Calendar and Tasks calls, for reading mail, events and tasks
and creating calendar events and tasks through Google's hosted MCP servers. The package is `iris-google-access`
because the command already owns the name `iris-google`; the folder is `libs/iris-google`.
Rust, standard library plus `ureq` (TLS through `rustls` with the `ring` provider), `ring`
(SHA-256 for PKCE) and `serde_json`, no async runtime.

Setup steps for an account, the commands, the exit status and Google's terms for stored data
are in the command's README; this page is about the crate.

## The rules, and where each one is enforced

| Rule | Where | Tested by |
|---|---|---|
| A read token holds only the four read scopes; a write token only `calendar.events` and `tasks`; checked on sign-in, load and refresh; a refused token is never written | `scope::check_scopes`, `store::Token::{load, save}`, `oauth` | `scope`, `store`, `tests::oauth_flow` |
| A tool allowlist, checked before anything is sent | `mcp::McpClient::call_tool`, `mcp::{READ_TOOLS, WRITE_TOOLS}` | `tests::mcp_client`, `tests::fixtures` |
| No approvals: no elicitation capability, `NeedsApproval` on a request for one, no replay | `mcp` | `tests::mcp_client`, `tests::wrappers` |
| One refresh on HTTP 401, never a loop | `mcp::McpClient::rpc` | `tests::mcp_client` |
| Tokens, codes, the client secret and `Authorization` never appear in an error, log or `Debug` | `secret`, `error`, `http` | `tests::redaction` |
| Credential files are private: directory 0700, file created 0600 and the mode checked on the handle before the first byte | `store`, `iris_core::atomic` | `store`, `tests::oauth_flow` |
| Only `https` to Google or `http` to `127.0.0.1`; no redirect is followed; no proxy from the environment is used | `config::check_url`, `http::Http` | `config`, `tests::mcp_client` |
| `create_event` always sends `notificationLevel=NONE`, sends attendees only when given, and checks for a duplicate first | `calendar` | `tests::wrappers` |
| `create_task` sends only a title, notes, a scheduled date, time and zone and a list, and checks for a duplicate first; `update_task`, `delete_task` and `undelete_task` are refused | `tasks`, `mcp::{READ_TOOLS, WRITE_TOOLS}` | `tests::tasks`, `tests::fixtures` |

## Public API

- `config::Config`: the five endpoints (authorization, token, Gmail MCP, Calendar MCP, Tasks
  MCP, the last on `/mcp/v1self`),
  timeouts, the response size cap, the client name sent in `initialize`. `Default` is Google's.
  `check_url` is the one gate for URLs.
- `scope`: the scope constants, `TokenKind::{Read, Write}`, `check_scopes`.
- `store`: `Account` (a name and its directory), `ClientSecret::load`, `Token::{load, save}`,
  `default_root`.
- `oauth`: `SignIn::{start, complete, finish}`, `Loopback::{bind, wait}`, `parse_redirect`,
  `refresh`, `pkce_challenge`.
- `credentials::Credentials`: a token of one kind that keeps itself fresh; implements `mcp::Auth`.
- `mcp::McpClient<A: Auth>`: `initialize`, `list_tools`, `call_tool`; `is_allowed`,
  `allowed_tools`.
- `gmail::Gmail`: `search(query, max) -> SearchResult`, `message_raw(id) -> Vec<u8>`,
  `thread_minimal(id)`, `labels()`.
- `calendar::Calendar`: `calendars()`, `events(calendar, from, to)`, `event(id, calendar)`,
  `create_event(&NewEvent) -> Created`; `create_event_arguments` builds the request that is
  sent (what `--dry-run` prints).
- `tasks::Tasks`: `lists()`, `list(list, due_by, show_completed) -> TaskListing` (`has_more` when the page cap ended it), `task(id)`,
  `create(&NewTask) -> Created`, `complete(id)`, `uncomplete(id)`; `create_task_arguments`
  builds the request that is sent (what `--dry-run` prints). A token without the scope a call
  needs fails with `Error::ScopeMissing` before anything is sent, which is how a token signed
  in before Tasks was added behaves. `zone::task_zone` picks a task's zone (given, else the
  system zone) and refuses a `--due` offset that is not the zone's offset at that instant.
- `error::Error`: a typed error per kind of failure, with `class()` for output and
  `http_status()`.
- `testkit` (feature `testkit`, also compiled for this crate's own tests): `Server`, `McpFake`,
  `StaticAuth`, `seed_account`, `schema_violations`.

`Gmail::search` returns a `SearchResult` rather than a bare list: next to the threads it
carries `omitted`, what the server said it filtered out.

## Tests

`cargo test -p iris-google-access` needs no network and no real home directory. A fake OAuth
token endpoint and a fake MCP server (JSON and event-stream replies, the session header, a 401
followed by success, a tool error, an oversized reply, a request for approval) are built on
`std::net::TcpListener` in `src/testkit.rs`, on `127.0.0.1` port 0.

The fake MCP server answers tools/list with the recorded answer of the real server
([tests/fixtures](tests/fixtures/README.md)) and checks every tools/call against the recorded
input schema of that tool: an unknown tool, a missing required argument, an argument the schema
does not have, a wrong type or a value outside an enum is recorded as a violation, and the
wrapper tests assert there are none. That is the check that every tool the wrappers call
exists on the server with the arguments they send.

`tests::fixtures` also checks every other tool the servers list, writes and reads alike, against
the allowlists, and `tests::redaction` searches every error and `Debug` string for the fake
token, code and secret values, including when the fake server echoes them back.

# Recorded tool lists

`gmail-self-tools.json` and `calendar-tools.json` are the answers of Google's hosted MCP servers
to tools/list, recorded on 2026-12-02 with no credentials (Google answers `initialize` and
tools/list without them and no user data is involved):

| File | Endpoint |
|---|---|
| `gmail-self-tools.json` | `https://gmailmcp.googleapis.com/mcp/v1self` |
| `calendar-tools.json` | `https://calendarmcp.googleapis.com/mcp/v1` |

The servers were stateless (no `Mcp-Session-Id`), answered `application/json`, and agreed to the
protocol version `2025-11-25` that was proposed.

They are trimmed so the files stay small, by `record_fixtures.py` in this folder:

- the nine tools the wrappers call (`search_threads`, `get_thread`, `get_message`,
  `list_labels`, `list_calendars`, `list_events`, `get_event`, `search_events`, `create_event`)
  keep their name, annotations, description, input schema and output schema;
- every other tool keeps only its name and annotations, which is all the allowlist tests need;
- every `description` is cut to 160 characters and the `x-google-enum-descriptions` are dropped;
  nothing else in a schema is changed.

The tests use them to check that every tool the wrappers call exists with the arguments they
send, that every other listed tool is refused, and, in the fake MCP server, as the tools/list
answer.

## Re-recording

When Google changes a schema, run `python3 -I record_fixtures.py` here. It asks each endpoint
for `initialize` and tools/list once, without credentials, and rewrites the two files. With
`--from DIR` it reads raw answers saved earlier (`gmail.list.body`, `calendar.list.body`) and
makes no request. Then run the library's tests: a schema change that the wrappers do not
follow shows up as a recorded violation.

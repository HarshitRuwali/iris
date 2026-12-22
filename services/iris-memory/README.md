# iris-memory

Iris's own memory. The store belongs to Iris, not to any one agent, so the native router,
Hermes and a later Claude backend all read and write the same facts. Python 3 standard library
only (SQLite with FTS5 and `urllib`); no package is installed.

It is modelled on how Claude Code's file memory works, made retrievable by a model:

| Claude Code file memory | iris-memory |
|---|---|
| `MEMORY.md`, an always-loaded index, one line per entry | `profile()`: one line per active fact, at most 1500 bytes, preferences and standing facts first |
| a memory file with a one-line `description` that decides relevance | a fact: `type`, `scope`, `name`, `description`, `body`, `source`, times, `superseded_by`, `active` |
| types `user`, `feedback`, `project`, `reference` | types `user`, `preference`, `project`, `device`, `reference` |
| nothing for what happened | episodes: every exchange and local action, and a summary per day |
| the model decides what to save | the writer (`iris-memory distill`) decides, from strict JSON that is validated |

This is not wired into the relay yet. Today it is a library, a command, a writer on a timer and
an MCP server; how it is installed and run on the box is in
[Iris memory](../../docs/voice/memory.md#iris-memory).

## Layout

```
services/iris-memory/
  iris_memory_cli.py     the `iris-memory` command (installed as ~/.local/bin/iris-memory)
  iris_memory/           the package (installed as ~/.local/bin/iris_memory/)
    store.py             SQLite: facts, episodes, daily summaries, FTS5 indexes, migration
    scope.py             personal and work scopes, the work signals that force a write into work
    memory.py            the API: profile, recall, remember, supersede, forget, episodes
    guard.py             refuses secrets and sensitive text
    semantic.py          optional meaning-based search through open-memory
    models.py            model clients: the model-queue proxy, direct Anthropic
    distill.py           the writer
    importer.py          the seed file and the one-time import of Hermes's notes
    exporter.py          Markdown export
    mcp.py               the MCP server on stdio
    seed.json            the facts the owner has stated, reviewable
  tests/                 unittest, standard library only
```

## The store

`~/.local/share/iris/memory/memory.db` (`IRIS_MEMORY_DB` or `--db` overrides it). The directory
is created 0700, the file 0600, the journal mode is WAL (the `-wal` and `-shm` files are 0600
too). Tables:

- `facts`: `id`, `type`, `scope`, `name`, `description`, `body`, `source`, `created`,
  `updated`, `superseded_by`, `active`. At most one active fact has a given name in a scope. An
  FTS5 index covers name, description and body.
- `episodes`: `id`, `ts`, `scope`, `origin`, `said`, `reply`, `actions` (JSON). An FTS5 index
  covers `said` and `reply`.
- `daily_summaries`: one text per local day and scope.
- `meta`: the writer's watermark (`distill_last_id`, the id of the last episode processed).

A database written before scopes is migrated when it is opened: the `scope` columns are
added with every existing row `personal`, the unique index on names becomes one per scope and
the summaries table is rebuilt with a (date, scope) key. Nothing is lost and a second open
changes nothing.

Times are UTC, `YYYY-MM-DDTHH:MM:SSZ`. A fact's `description` is one line of at most 200
characters, its `body` at most 4000.

Nothing secret or sensitive is stored. `guard.py` is a small mirror of the idea in
`hermes/jobs/iris-mail/iris_mail/sensitive.py` (deliberately broad: a refused note costs a
sentence, a leak costs more). It refuses API keys and tokens, `password is ...` style
assignments, long opaque strings, one-time codes, card numbers (Luhn), IBANs, PAN, Aadhaar and
SSN numbers. A fact with such text is refused with the category named and never the text; an
episode with such text is stored with the marker `[withheld: <category>]` instead. Mail and
calendar content is not stored as facts and is never sent to a model or to the semantic
service: an episode whose origin or action is a mail or calendar skill stays in the local
database and is left out of the writer's prompt and of the daily summary.

## Scopes

Work content (the T3 environments the digest flags as work and their projects, the Google `work` account)
may be spoken and posted only to a separate work Matrix room, never to the personal one. So
every fact, episode and daily summary has a scope, `personal` (the default) or `work`, and
everything that feeds a personal prompt reads the personal scope only.

- **Writers set it.** `remember(..., scope="work")`, `log_episode(..., work=True)`,
  `iris-memory remember --scope work`, `iris-memory log --work` and the `scope` argument of
  `memory_remember`. Anything whose text matches a work signal is forced into `work`, whatever
  was asked; nothing is ever moved back to `personal` (a superseded or updated work fact stays
  work). The text checked is the name, description and body of a fact, and the origin, words,
  reply and actions of an episode.
- **Work signals.** A route header line whose first word after `=>` is `work` (quotes,
  backticks and spaces around the header and the word are ignored, as in the relay), and any
  term from `~/.local/share/iris/context/work-terms.json` (`IRIS_WORK_TERMS_FILE` overrides
  the path), format `{"generated_at": ..., "terms": [...]}`, plus the owner's site
  terms, a plain text file at `$IRIS_SITE_WORK_TERMS` (default
  `${XDG_CONFIG_HOME:-~/.config}/iris/work-terms`), one term per line, blank lines and lines
  starting with `#` ignored. Text and terms are compared lower case, hyphens and underscores
  read as spaces; a generated term under 5 characters is ignored (a site term is always
  used); both files are reread when they change, and a missing or broken one leaves the
  terms of the other (an unreadable site file is logged and counts as missing). The match is a plain substring test, so a
  false positive only moves something into the work scope, the safe direction.
- **Readers default to personal.** `profile()`, `recall()`, `recent()`, `search_episodes()`,
  the exporter and the store's own readers return personal rows only. `scope="work"` returns
  the work rows instead and `include_work=True` both (profile lines of work facts are then
  marked `[work]`). The MCP tools and the CLI commands take an explicit `scope` that defaults
  to `personal`; a value that is not `personal` or `work` is an error, not a fallback.
- **Names are unique per scope.** A personal and a work fact may share a name.
- **The writer.** `iris-memory distill` reads personal episodes only: work episodes are never
  shown to the model and never become personal facts, and a created fact whose text has a work
  signal is filed as work, not personal. `iris-memory distill --scope work` is the opt-in pass
  over work episodes; it sees the work profile only, writes the work scope only and has its own
  watermark (`distill_last_id:work`). Nothing runs it on a timer.
- **Summaries.** `summarise_day` makes one summary per scope, each by its own model call over
  that scope's exchanges, so a personal summary never mentions work and the reverse.
  `iris-memory summarise` writes both (it prints the personal one); `--scope personal` or
  `--scope work` runs one. The work summary is read with `list_summaries(("work",))`, and the
  export of a scope (`iris-memory export --scope work`) includes it.

## Library

```python
from iris_memory import Memory, Store
from iris_memory.semantic import Semantic

memory = Memory(Store(), Semantic())  # Semantic() is optional
memory.profile()  # the always-loaded index, <= 1500 bytes, personal facts
memory.recall("floor lamp colour", k=5)  # list[Fact], best first, personal facts
memory.recall("release plan", scope="work")  # the work facts instead (see Scopes)
memory.remember(
    "device", "lamp-look", "default lamp look", "warm: R255 G126 B30", "cli"
)
memory.supersede(
    old_id, "device", "lamp-look", "default lamp look", "cool white", "voice"
)
memory.update(fact_id, body="reworded")  # in place, same record
memory.forget(fact_id)  # hard delete, here and in the semantic index
memory.log_episode("voice", "lamp on", "done", [{"skill": "lamp"}])
memory.log_episode("voice", "standup", "noted", work=True)  # filed in the work scope
memory.recent(10)  # the last personal exchanges
memory.search_episodes("lamp", since="2026-11-01T00:00:00Z")
memory.summarise_day("2026-11-25")  # a model call per scope, kept in daily_summaries
```

- **Profile.** One line per active fact, `- [type] name: description`, under a header that
  gives the fact count. Order: `preference`, `user`, `device`, `project`, `reference`; within a
  type the most recently updated first. When the lines do not fit in 1500 bytes the last line
  says how many are left (`- ... N more, use recall`).
- **Recall.** SQLite FTS5 (bm25, an OR over the content words of the query) and, when the
  semantic service answers, its hits, merged by reciprocal-rank fusion, deduplicated by id and
  weighted by recency (half-life 60 days). A superseded or deleted fact is never returned, even
  when the semantic index still has it.
- **Remember.** A fact with the name of an active fact replaces it: the old record stays as
  inactive history with `superseded_by` pointing at the new one. Saving the same text again
  changes nothing.

## Semantic search

Optional, through the open-memory service whose URL is in `IRIS_MEMORY_SEMANTIC_URL`
(unset or empty: off, keyword search only). Only facts go there, one chunk each, as agent
`iris`; personal facts in project `iris` at the path `iris/facts/<id>.md` and work facts in
project `iris-work` at `iris-work/facts/<id>.md` (tagged `work`), and only text that passes the guard
and does not come from a mail or calendar source. Episodes never go there. The calls are
`POST /memory/search`, `POST /memory/store` and `DELETE /memory/delete`, always scoped to that
agent and project (never `all_scopes`). A search names one project, so personal and work
are never searched together, and a hit whose path is not that project's is ignored; the
local record decides the scope of a hit in any case. A fact moved into the work scope is
deleted from the personal project and stored in the work one.

When the service is down or slow (timeout 2 s) the call returns nothing, one warning is logged
(`semantic search is down (...); using keyword search only`) and no call is made for the next
300 s. `iris-memory sync` pushes every active fact again, for example after an outage.

## Command

`iris-memory` takes `--db PATH` and `--no-semantic` before the command. The read commands
(`profile`, `recall`, `episodes`, `export`) and the writers (`remember`, `distill`) take
`--scope personal|work`, default `personal`; `summarise` takes `--scope personal|work|all`,
default `all`; `log` takes `--work`. See [Scopes](#scopes).

| Command | What it does |
|---|---|
| `iris-memory profile` | print the always-loaded index (`--scope work` for the work facts) |
| `iris-memory recall QUERY -k 5` | facts relevant to the query (exit 1 when none); `--scope work` searches the work facts |
| `iris-memory remember --type T --name N --description D --body B` | save a fact (`--source` names where it came from; `--scope work` files it as work, and a work signal forces that) |
| `iris-memory forget ID` | delete a fact |
| `iris-memory episodes -n 10` | the latest exchanges; `--query Q` searches, with `--since TS`; `--scope work` lists work exchanges |
| `iris-memory log --origin voice --said S --reply R --actions '[...]'` | record one exchange (`--work` files it in the work scope) |
| `iris-memory summarise --date 2026-11-25` | summarise a day with a model (default yesterday; `--force` redoes one); a personal and a work summary, or one with `--scope` |
| `iris-memory distill --since TS` | the writer; `--dry-run` shows the operations and writes nothing; personal exchanges only unless `--scope work` |
| `iris-memory export --out FILE` | everything as Markdown (file mode 0600, written to a temp file and renamed over FILE, so a failure leaves the old file); `--all` adds superseded facts; `--scope work` exports the work scope |
| `iris-memory seed` | the owner-stated facts in `iris_memory/seed.json`; a dry run until `--apply` |
| `iris-memory import-hermes` | one-time seed from Hermes's notes; a dry run until `--apply` |
| `iris-memory sync` | push every active fact to the semantic index |
| `iris-memory mcp` | the MCP server on stdio |

Failures print `iris-memory: <reason>` and exit 1.

### Seeding

`services/iris-memory/iris_memory/seed.json` is a short list of rules the assistant keeps: that work content never goes to the personal
Matrix room, that installs need a yes in Matrix first, that finished background work goes to
Matrix and is never spoken out of the blue, that destructive actions need the owner's voice and
a spoken yes, that replies are short when spoken with the details on Matrix, and that other
people may use music, time and lights only. Facts about one home (a lamp's colour, who lives
there) go in a file of the owner's own, given with `seed --file`. Review the file; the
command skips a fact whose name already exists.

`iris-memory import-hermes` reads `~/.hermes/memories/*.md` (`--dir` points elsewhere) and never
writes there. Entries separated by a `§` line (`USER.md`, `MEMORY.md`) become one fact each; a
topic file is split at its `##` headings. It skips index pointers, entries over 4000
characters, entries the guard flags, files that are trackers or how-tos (`DASHBOARD.md`,
`IRIS_BLINDSPOTS.md`, `MEMORY_STACK.md`) and names that already exist. The dry run lists every
entry with the reason for each skip. Read it before adding `--apply`: the import is a seed, and
older notes may no longer be true.

## The writer

`iris-memory distill` runs one model pass over the next exchanges after the last successful
pass (`--since` overrides the watermark; with no watermark, the last 24 hours). It sends the
current profile and the oldest at most 60 of those exchanges, without mail and calendar ones and
without work exchanges (see [Scopes](#scopes)), and expects JSON only. The watermark is an
episode id, not a time, so exchanges logged in the same second are never lost, and a backlog of
more than 60 drains over several passes (30 minutes apart on the timer) with none skipped:

```json
{"operations": [{"op": "create", "type": "preference", "name": "coffee-order",
  "description": "Drinks a flat white", "body": "The owner drinks a flat white, no sugar.",
  "reason": "stated by the owner"}]}
```

`op` is `create`, `update` (refine a fact in place) or `supersede` (a correction: the old fact
stays as history); the last two name the existing fact in `target`. The prompt tells the model
to save only durable, stated or surprising facts and never what is transient, derivable,
secret, from mail or calendar, or about other people.

- A reply that is not an object with only an `operations` list (a code fence is tolerated)
  fails the whole pass and changes nothing.
- Each operation is validated (known keys only, a valid type, a one-line description of at
  most 160 characters, a body, a reason, a target that exists) and a bad one is rejected and
  reported while the others go on.
- A `create` that matches an existing fact by name or, by recall, by near-identical text is
  skipped as a duplicate; a `create` with the name of an active fact whose text differs
  supersedes it.
- An operation that holds a secret is refused.
- The watermark moves only after a pass succeeds, and only to the last exchange that pass
  looked at. With no new exchanges there is no model call. A database that only has the old
  time watermark (`distill_since`) is converted on its first pass: it starts at the first
  exchange whose time is the same as or later than that time, so it may read a few again but
  never skips one. `--since TS` is converted the same way.

The source of a written fact is `distill:<time of the first exchange>: <reason>`.

**Model.** The local model-queue proxy by default: `http://127.0.0.1:8099/v1/chat/completions`
(`IRIS_MEMORY_MODEL_URL` points elsewhere), model `qwen3.8-27b`, no key, `reasoning_effort: none`, a 90 s timeout. When it is down or slow
the command exits 1 with `model queue unavailable: ...`. A hosted model is opt-in, because it
sends the exchanges (voice transcripts) off the box: with `IRIS_MEMORY_REMOTE_MODEL=1` and a
`~/.config/iris/anthropic.key` with mode 0600, a direct Anthropic Messages API call is used
instead (a key file others can read is ignored with a warning). A key file without the variable
never selects it. The key is read from the file for each call, sent in one header and never
printed, logged or put in an error message. The request carries no sampling parameters
(Claude Haiku 5.5 rejects `temperature`), asks for `effort: low` and adds 2048 tokens to the
caller's `max_tokens` for the model's thinking; only the text blocks of the reply are used.

**Timers.** `deploy/voice/iris-memory.timer` runs `iris-memory distill` (personal scope) every 30 minutes and
`deploy/voice/iris-memory-summarise.timer` runs `iris-memory summarise` (yesterday) at 03:30.
Both are not persistent, run at `Nice=15` with `CPUWeight=20` and idle I/O, are installed by
`deploy/voice/install.sh memory` and are never enabled by it.

## MCP server

`iris-memory mcp` speaks JSON-RPC 2.0 over stdio, one JSON message per line. The read tools are
always listed: `memory_profile`, `memory_recall` (`query`, `k`) and `memory_episodes` (`n`,
`query`, `since`). Every tool takes `scope`, `personal` (the default) or `work`.

What an agent writes is loaded into every later prompt through `profile()`, so text injected
from a web page or a chat message must not be able to write by default:

- `memory_remember` (`type`, `name`, `description`, `body`; the source is `mcp`) is listed only
  when the server runs with `IRIS_MEMORY_MCP_WRITE=1` (exactly `1`; add it to the `env:` block
  of the entry below). Without it the tool is not offered to the client and a call returns a tool
  error that names the variable. A write with a work signal in its text lands in `work`
  whatever it asks.
- There is no delete tool. Deleting is `iris-memory forget ID` on the command line; a
  correction over MCP is `memory_remember` with the same name, which keeps the old fact as
  history. A call to `memory_forget` is an unknown tool.

A tool failure (a refused secret, a bad type, a bad scope, a database error such as `database
is locked`) is a result with `isError: true` and the server keeps serving; a protocol failure
is a JSON-RPC error.

For Hermes, add a stdio entry to `mcp_servers` in `~/.hermes/config.yaml` (this repo never
writes that file; the gateway reconciles `mcp_servers` within a minute of a change):

```yaml
mcp_servers:
  iris-memory:
    command: /home/owner/.local/bin/iris-memory
    args: [mcp]
    enabled: true
```

The server uses the default store, semantic URL and model settings; add an `env:` block with the
variables below to change them. The tests exercise the protocol in process and through a real
`iris-memory mcp` process; the entry itself has not been tried against a running Hermes.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_SITE_WORK_TERMS` | `${XDG_CONFIG_HOME:-~/.config}/iris/work-terms` | the owner's always-work terms, one per line |
| `IRIS_MEMORY_DB` | `~/.local/share/iris/memory/memory.db` | the SQLite file |
| `IRIS_MEMORY_SEMANTIC_URL` | empty | the open-memory service; unset or empty keeps semantic search off |
| `IRIS_MEMORY_MODEL_URL` | `http://127.0.0.1:8099/v1/chat/completions` | the model-queue proxy |
| `IRIS_MEMORY_MODEL` | `qwen3.8-27b` | its model |
| `IRIS_MEMORY_MODEL_TIMEOUT` | `90` | seconds before the call fails |
| `IRIS_MEMORY_MCP_WRITE` | unset | `1` lists `memory_remember` in the MCP server; otherwise the MCP server is read-only |
| `IRIS_MEMORY_REMOTE_MODEL` | unset | `1` allows the hosted Anthropic model (it receives the exchanges); anything else keeps the local queue, key file or not |
| `IRIS_MEMORY_ANTHROPIC_KEY_FILE` | `~/.config/iris/anthropic.key` | the key file, used only with `IRIS_MEMORY_REMOTE_MODEL=1` |
| `IRIS_MEMORY_ANTHROPIC_MODEL` | `claude-haiku-5-5` | the Anthropic model |

The relay's own `IRIS_MEMORY_URL`, `IRIS_MEMORY_MIN_SCORE` and `IRIS_MEMORY_AGENTS` belong to
its Hermes memory pre-fetch and are unrelated.

## Rust program

The same store in Rust (`src/`, on `iris-core`, `iris-host` and `iris-pyjson`, SQLite compiled
in). Command line, database, files, environment variables, output and MCP replies are the same,
and both programs can use one database at once. The Python one stays the default: `install.sh
memory-rust` only puts the binary at `~/.local/bin/iris-memory-rs`, and nothing runs it.

Switch the two timers' jobs to it:

```
deploy/voice/install.sh memory-rust
iris-memory-rs profile
systemctl --user edit iris-memory             # ExecStart= then ExecStart=%h/.local/bin/iris-memory-rs distill
systemctl --user edit iris-memory-summarise   # ExecStart= then ExecStart=%h/.local/bin/iris-memory-rs summarise
```

Each drop-in is `[Service]`, an empty `ExecStart=` and the new one. A Hermes `mcp_servers` entry
switches by naming `iris-memory-rs` as its command. Go back with `systemctl --user revert` for
each unit, and the old command in the entry.

Differences:

- Words with vowel signs (Hindi and other Indic scripts) stay whole in keyword search and in the
  writer's check for duplicates. Python cuts them at every vowel sign, so it misses facts by
  words the Rust program finds, and matches others by a fragment.
- `seed` uses the seed list compiled into the binary.
- A database error on the command line is one line (`iris-memory: ...`) where Python prints a
  traceback, and a number too large for the program is a usage error (exit 2).
- The text of an unexpected I/O or network error can differ.

A hosted model call is covered by a unit test against a local stub only.

## Tests

```
for t in services/iris-memory/tests/test_*.py; do python3 -I "$t" || break; done
```

They use temporary directories and local stub servers; nothing touches the real store, the
open-memory service or a model. CI runs the same loop in the `python` job. `cargo test -p
iris-memory` runs the Rust unit tests and the parity harness (`parity.py`), which runs both programs on the
same fixtures and compares output, database, files and the requests a stub server saw.

## Limits

- The relay and the router do not call it yet.
- Recall by meaning needs the open-memory service; without it, only keyword search (stemmed
  words, no synonyms).
- `forget` removes the semantic chunk best effort; a chunk left behind by an outage is ignored
  by `recall` (the local record decides) and replaced by `iris-memory sync`.
- The guard is pattern based and deliberately broad; it will refuse some harmless text
  (a note that says `token: ...` is refused) and cannot know a secret that has no pattern.
- Facts hold no per-fact reason column; the writer's reason is in `source`.
- The scope of a write is decided by substring signals, not by understanding: a personal
  note that mentions a work term is filed as work (and so is read only with `scope="work"`),
  and work text that uses no listed term and no `=> work` header stays personal unless the
  caller says `work`. The terms file is generated elsewhere; this package only reads it.
- The migration marks every existing row `personal` and does not rescan it. Rows written
  before scopes that mention work are not moved; review `iris-memory export` once after
  upgrading, and `remember` the text again (a work signal files it as work) or `forget` it.

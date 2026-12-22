# Memory

Off by default (`IRIS_MEMORY_URL` empty). With it set, when a request that the local commands
did not take arrives (a wake or follow session), a thread asks the open-memory service
(`POST /memory/search`, read-only) for what it holds on his words, while the fast tier looks at
the request. The search is scoped to the agent ids in `IRIS_MEMORY_AGENTS` (default `hermes`,
Iris's own memories; several are comma separated), so another agent's memories (Claude Code's,
say) do not reach her. The run's input then starts with `What you remember:` and up to three hits
scoring at least `IRIS_MEMORY_MIN_SCORE` (default 0.75), one line each (240 characters at most).

The run waits for the search at most 0.4 s from the moment the request arrived, and never while
holding the relay's lock: the wait is in the run's own thread (the fast tier's, or one started for
the purpose when the fast tier is off or did not take the request), so replies, other requests
and housekeeping go on meanwhile. A failed search is one log line (`memory: search failed
(<exception>), no search for 300 s`), a search not back in time one more (`memory: search not
back in time, ...`); either way the run goes on without a block, and for the next 300 s no search
is made, so a service that is down costs one wait of 0.4 s and not one per request. Answers to her
own questions and test runs are not searched for. The relay logs neither his words nor a hit.

What is stored: the memory block, the other notes and his earlier words (in the note on what the
desk session missed, cut at 200 characters) are part of the run's input, and Hermes keeps the
input in its session store (`state.db`) and sends it again with every later turn of the desk
session. A hit therefore stays in the transcript of the session for as long as it lives, until
the next rollover, and is visible to anyone who reads that store.

The default score is not measured: similarities of the bge embeddings are said to cluster
between 0.6 and 1, so a lower threshold would pass hits that have little to do with the request. Look
at real hits (what the service returns for the requests he actually makes, and which of them he
would call relevant) and set `IRIS_MEMORY_MIN_SCORE` from that before setting `IRIS_MEMORY_URL`.

## Iris memory

The open-memory pre-fetch above reads a store that belongs to Hermes. Iris has a store of her
own, `services/iris-memory`, that belongs to no agent: the router, Hermes and a later Claude
backend all read and write the same facts through one library, one command (`iris-memory`) and
one MCP server (`iris-memory mcp`). Nothing in the relay calls it yet. What it holds, how it
searches, what it refuses to store, the writer and the Hermes `mcp_servers` entry are described
in [services/iris-memory/README.md](../../services/iris-memory/README.md); this section covers
what runs on the box.

- **Store.** `~/.local/share/iris/memory/memory.db` (the directory 0700, the file 0600, WAL),
  created on first use. It holds typed facts (`user`, `preference`, `project`, `device`,
  `reference`), episodes (every exchange and local action) and daily summaries, each in a
  scope: `personal` (the default) or `work`. Work content (the T3 environments flagged work
  and their projects, the Google `work` account) may be spoken and posted only to the work room,
  so every reader and the writer timer use the personal scope unless asked for `work`; the
  rules, including the owner's site file of always-work terms, are in the
  [Scopes](../../services/iris-memory/README.md#scopes) section of the README.
- **Install.** `deploy/voice/install.sh memory` installs the command, the package and four units:
  `iris-memory.service` with `iris-memory.timer` (the writer, `iris-memory distill`, every 30
  minutes) and `iris-memory-summarise.service` with `iris-memory-summarise.timer` (yesterday's
  summary at 03:30, a personal and a work summary kept apart; the writer timer reads personal
  exchanges only). All four run at low priority (`Nice=15`, `CPUWeight=20`, idle I/O), the
  timers are not persistent, and the installer never enables them.
- **First use.** `iris-memory seed` and `iris-memory import-hermes` print a plan and write
  nothing; add `--apply` after reading it. Then `systemctl --user enable --now
  iris-memory.timer iris-memory-summarise.timer` when the model queue (or an Anthropic key
  file and `IRIS_MEMORY_REMOTE_MODEL=1`) is set up.
- **Model.** The writer and the summary use the model-queue proxy by default, and Anthropic only
  when `IRIS_MEMORY_REMOTE_MODEL=1` is set and `~/.config/iris/anthropic.key` exists with mode
  0600: a key file alone never sends an exchange to a hosted model. A proxy that is down fails the unit
  with one clear line in the journal; the next run tries again from where the last one stopped.
- **Rust build.** `install.sh memory-rust` puts the same command in Rust at
  `~/.local/bin/iris-memory-rs`; nothing runs it until a unit is pointed at it
  ([Rust program](../../services/iris-memory/README.md#rust-program)).

---
name: iris-setup-memory
description: Sets up iris-memory, Iris's own store of facts, exchanges and daily summaries (the `iris-memory` command, the writer and summary timers, the MCP server for Hermes). Use when the person wants Iris to remember things across sessions, or as one optional part of setting the whole project up.
---
# Set up Iris's memory (`iris-memory`)

`iris-memory` is a small SQLite store that belongs to Iris and to no single agent: typed facts about the person ("prefers short replies"), a log of exchanges, and one summary per day. When it is done the `iris-memory` command works, a writer timer can distil durable facts from recent exchanges with a model, a summary timer can write yesterday's summary, and Hermes can read the store through an MCP server. It is optional: the voice loop runs without it. It runs after the core: it needs `deploy/voice/install.sh` usable and `~/.config/iris/env` in place (`iris-setup-site`), and the MCP entry needs Hermes (`iris-setup-hermes`). It needs only `python3` (standard library, SQLite with FTS5); no package is installed.

Follow the ground rules in `skills/iris-setup/RULES.md`.

In commands below, `<checkout>` is the directory of this repository's checkout (the one that holds `deploy/voice/install.sh`); `<name>`-style words in angle brackets are values to fill in.

What the repo does not do (read this before promising the person anything):

- The relay and the router do not call `iris-memory` yet (`services/iris-memory/README.md`, "Limits"). A grep of the repo finds nothing that writes an exchange into the store except the `iris-memory log` command. So on a fresh install the store holds only facts the person or an agent saves (`iris-memory remember`, the seed, the Hermes import, the MCP write tool), and the writer and summary timers find no exchanges to work on until something logs them. Tell the person this.
- The older open-memory pre-fetch (`IRIS_MEMORY_URL`, `docs/voice/memory.md`) is a different thing, off by default, and not part of this skill.

## Ask the person

1. Whether they want this part at all, after you say what it gives (above) and the limit just described. If no, skip the whole skill and report it as skipped.
2. Which model the writer and the summary may use. These send the person's exchanges (voice transcripts) to the model, so the choice is theirs:
   - A model server on their own machine or network that speaks OpenAI chat completions. Default `http://127.0.0.1:8099/v1/chat/completions`, model `qwen3.8-27b`, no key. If they have one elsewhere: its full URL and model name (example: `http://gpubox.example.ts.net:8099/v1/chat/completions`). Stored as `IRIS_MEMORY_MODEL_URL` and `IRIS_MEMORY_MODEL` in `~/.config/iris/env`. Not secret.
   - Or the hosted Anthropic model, which is opt-in and sends the exchanges off the machine: an Anthropic API key, kept in `~/.config/iris/anthropic.key` (mode 0600, one line) plus `IRIS_MEMORY_REMOTE_MODEL=1`. Secret: take it through your harness's private input, never print it, never put it on a command line.
   - Or neither: then do not enable the two timers (the command, the seed and the MCP server still work).
3. Whether Iris may use semantic search (search by meaning). Off by default. It needs an open-memory service the person already runs; ask for its URL (example: `http://devbox.example.ts.net:8080`) only if they have one. Stored as `IRIS_MEMORY_SEMANTIC_URL`. Facts that pass the secret guard are then sent to that service. If they do not have one, leave it unset: keyword search only.
4. Whether to keep the six rules of the seed. `iris-memory seed` writes the facts in `services/iris-memory/iris_memory/seed.json`: six rules the assistant keeps, all of type `preference` (`services/iris-memory/README.md`, "Seeding"): work content never goes to the personal Matrix room; installing anything needs the owner's yes in Matrix first; finished background work goes to Matrix and is never spoken out of the blue; destructive actions need the owner's own voice and a spoken yes; spoken replies are short, the details go to Matrix; other people may use music, the time and the lights only. Read them to the person and ask whether they want them as they are, without some, or none. Facts about their own home (who lives there, a lamp's colour) are not in the seed: if they want such facts stored, they say them, and step 4 puts them in a file of their own. See step 4.
5. Whether to import Hermes's notes (`~/.hermes/memories/*.md`) as a first set of facts. Only if Hermes has such notes (a fresh Hermes usually has none); show the dry-run plan first.
6. Whether Hermes may also write facts through MCP (`IRIS_MEMORY_MCP_WRITE=1`). Default no, and the default is the right one for most people: what an agent writes is loaded into every later prompt, so text injected from a web page or chat message could plant instructions. Recommend leaving it off.

The work scope reads the same `~/.config/iris/work-terms` that `iris-setup-site` writes; nothing about it is asked here.

## Needs root

Nothing. Everything installs under the person's home (`~/.local/bin`, `~/.local/share/iris`, `~/.config/systemd/user`).

## Check first

Run these and skip the steps whose answer shows they are done.

```bash
cd <checkout>   # the repo root; the directory that holds deploy/voice/install.sh
command -v iris-memory || ls -l ~/.local/bin/iris-memory
```
A path means the command is installed. "not found" means step 1 is needed. (`~/.local/bin` must be on the person's `PATH` for the bare command; the units use the full path `%h/.local/bin/iris-memory` and do not care.)

```bash
deploy/voice/install.sh --check memory
```
Prints `same`, `differs` or `missing` per file and exits 1 unless everything is the same. `differs` means an older copy is installed: step 1 updates it.

```bash
ls -l ~/.local/share/iris/memory/memory.db
systemctl --user is-enabled iris-memory.timer iris-memory-summarise.timer
systemctl --user list-timers 'iris-memory*' --no-pager
```
The first shows whether a store exists (mode must be `-rw-------`). The second prints `enabled` or `disabled` (or an error for a unit that is not installed). The third shows whether the timers are scheduled.

```bash
iris-memory profile
```
Prints the always-loaded index: a header with the count of facts, then one line per fact. A count above 0 means the person already has facts: do not seed or import again without asking (both skip names that exist, but still show the plan).

```bash
grep -n -A4 'iris-memory' ~/.hermes/config.yaml
```
Shows whether the Hermes MCP entry exists. If `~/.hermes/config.yaml` is missing, Hermes is not set up yet: skip step 6 and say so.

## Steps

1. Install the command, the package and the four units. See what it would do, then run it.
   ```bash
   cd <checkout>
   deploy/voice/install.sh --dry-run memory
   deploy/voice/install.sh memory
   ```
   The dry run prints `install` lines for `~/.local/bin/iris-memory`, the files in `~/.local/bin/iris_memory/` (including `seed.json`) and four units in `~/.config/systemd/user/` (`iris-memory.service`, `iris-memory.timer`, `iris-memory-summarise.service`, `iris-memory-summarise.timer`), then `systemctl --user daemon-reload`. A real run needs a clean checkout of `master` (see the rules; `--force-branch` only on the person's say-so). It creates `~/.local/share/iris` and `~/.local/share/iris/memory` with mode 0700. It never enables a timer.
   Good result: exit 0 and `deploy/voice/install.sh --check memory` reports every file `same`. If it stops with a branch or tree error, see "When it goes wrong".

2. Smoke test with a throwaway database, so nothing touches the real store:
   ```bash
   t="$(mktemp -d)"
   iris-memory --db "$t/m.db" --no-semantic remember --type preference --name smoke --description "smoke fact" --body "a smoke fact"
   iris-memory --db "$t/m.db" --no-semantic recall smoke
   rm -rf "$t"
   ```
   Good result: `saved [1] smoke`, then a line `[1] (preference) smoke: smoke fact`. A failure prints `iris-memory: <reason>` and exits 1.

3. Settings. Set only the lines the person chose in "Ask the person", with the helper `iris_env_set` from `iris-setup-site` (section "The helper"; paste its definition into the same shell call). It keeps a dated copy of the file, leaves it mode 0600, prints only the name, and refuses to change a line the person set before unless given `replace` (ask first). The values here are examples:
   ```bash
   iris_env_set IRIS_MEMORY_MODEL_URL 'http://gpubox.example.ts.net:8099/v1/chat/completions'
   iris_env_set IRIS_MEMORY_MODEL 'qwen3.8-27b'
   iris_env_set IRIS_MEMORY_SEMANTIC_URL 'http://devbox.example.ts.net:8080'
   iris_env_set IRIS_MEMORY_REMOTE_MODEL 1
   ```
   The two services load the file through their units (`EnvironmentFile=-%h/.config/iris/env`). A command you run by hand does not: it uses the defaults unless the variable is in your shell. For a hand run that must use the settings, start the unit instead (`systemctl --user start iris-memory.service`, step 7) or export the variable for that one command.
   Defaults when a line is absent: the model at `http://127.0.0.1:8099/v1/chat/completions` (model `qwen3.8-27b`, 90 s timeout, `IRIS_MEMORY_MODEL_TIMEOUT` changes it), semantic search off. The hosted model is used only when `IRIS_MEMORY_REMOTE_MODEL=1` and `~/.config/iris/anthropic.key` exists with mode 0600; a key file alone never selects it, and a key file readable by others is ignored with a warning. If the person chose the hosted model, create the key file through a private input, then `chmod 600 ~/.config/iris/anthropic.key`. `IRIS_MEMORY_ANTHROPIC_KEY_FILE` and `IRIS_MEMORY_ANTHROPIC_MODEL` (default `claude-haiku-5-5`) override the file and the model.

4. Seed the rules the person kept (question 4). First the plan (writes nothing):
   ```bash
   iris-memory seed
   ```
   It lists the six rules as `create ...` lines (or `skip ...` for a name that already exists) and ends `dry run: 6 would be written, 0 skipped; add --apply` on an empty store. When the person kept all six:
   ```bash
   iris-memory seed --apply
   ```
   When they kept only some, or want facts of their own home stored too, write those into a file of their own with the same shape as the shipped one (a JSON list of objects with `type`, `name`, `description`, `body`, `source`; types are `user`, `preference`, `project`, `device`, `reference`; description one line; copy the kept rules from `services/iris-memory/iris_memory/seed.json` unchanged), keep it at `~/.config/iris/memory-seed.json` (mode 0600, not in the repo), check it, then apply it:
   ```bash
   iris-memory seed --file ~/.config/iris/memory-seed.json
   iris-memory seed --file ~/.config/iris/memory-seed.json --apply
   ```
   Good result: the `--apply` run prints the plan and ends with `wrote N facts, skipped M`, and `iris-memory profile` lists the facts. A fact with a secret in it is refused with the category named; a name that already exists is skipped. If the person wants none, skip this step.

5. Import Hermes's notes, only if the person said yes and `~/.hermes/memories` exists. The dry run lists every entry and the reason for each skip:
   ```bash
   ls ~/.hermes/memories
   iris-memory import-hermes
   ```
   Read it with the person: older notes may no longer be true. Apply only what they accept; the command has no per-entry selection, so if some entries are wrong, apply nothing and let them add the right ones with `iris-memory remember`. To apply everything listed:
   ```bash
   iris-memory import-hermes --apply
   ```
   `--dir DIR` points at another notes folder. The command only reads Hermes's files and never changes them. It skips index pointers, entries over 4000 characters, entries the secret guard flags, and the files `DASHBOARD.md`, `IRIS_BLINDSPOTS.md` and `MEMORY_STACK.md`.

6. Register the MCP server in Hermes. This repo never writes Hermes's config; the Hermes side belongs to `iris-setup-hermes`. Hand that skill, or do it yourself with a tool that does not echo the file, this block under `mcp_servers:` in `~/.hermes/config.yaml` (the key is the person's real home directory, from `echo "$HOME"`, not `/home/owner`):
   ```yaml
   mcp_servers:
     iris-memory:
       command: /home/<user>/.local/bin/iris-memory
       args: [mcp]
       enabled: true
   ```
   If `mcp_servers:` already exists, add only the `iris-memory:` entry under it. Keep a copy of `~/.hermes/config.yaml` first. The README says the gateway picks up a change within a minute. If the person chose a non-default model or semantic URL, or chose write access, add an `env:` block to the entry (the server does not read `~/.config/iris/env`):
   ```yaml
       env:
         IRIS_MEMORY_SEMANTIC_URL: http://devbox.example.ts.net:8080
         IRIS_MEMORY_MCP_WRITE: "1"
   ```
   Without `IRIS_MEMORY_MCP_WRITE` exactly `1` the server offers only `memory_profile`, `memory_recall` and `memory_episodes`; with it, also `memory_remember`. There is never a delete tool over MCP.
   Unverified: the README states the entry has not been tried against a running Hermes. Say so in the report.

7. Enable the timers only if the person has a model to use (the local server answering, or the hosted model chosen and its key file in place). Check the model first:
   ```bash
   curl -sS -m 5 -o /dev/null -w '%{http_code}\n' "${IRIS_MEMORY_MODEL_URL:-http://127.0.0.1:8099/v1/chat/completions}" -H 'content-type: application/json' -d '{"model":"x","messages":[{"role":"user","content":"hi"}],"max_tokens":1}'
   ```
   Any HTTP status (200, 400, 404) means something is listening; `000` means nothing answers. This is a reachability check, not a model test. Then:
   ```bash
   iris-memory distill --dry-run
   systemctl --user enable --now iris-memory.timer iris-memory-summarise.timer
   ```
   `distill --dry-run` prints `0 exchanges read` when the store has no exchanges (the normal state on a fresh install, see the limits above); with exchanges it calls the model and shows the operations without saving them. The timers: `iris-memory.timer` runs the writer at `*:0/30` (every 30 minutes), `iris-memory-summarise.timer` runs the summary daily at 03:30. Neither is persistent; they run at low priority. To run one by hand with the settings of the unit, `systemctl --user start iris-memory.service`.
   If the person changes when a timer fires later, run only `systemctl --user daemon-reload`; never restart a timer.

## Verify

```bash
cd <checkout>
deploy/voice/install.sh --check memory; echo "exit $?"
iris-memory profile
ls -l ~/.local/share/iris/memory/memory.db
ls -ld ~/.local/share/iris/memory
systemctl --user list-timers 'iris-memory*' --no-pager
for t in services/iris-memory/tests/test_*.py; do python3 -I "$t" || break; done
```
- `--check` ends with exit 0 (every file `same`).
- `profile` prints a header and, if seeded or imported, the facts.
- The database is `-rw-------` and the directory `drwx------`.
- The timers appear in the list only if step 7 was done.
- The test loop uses temporary directories and local stub servers (it touches no real store, service or model) and stops at the first failing file.
- If the MCP entry was added, `iris-memory mcp` answers by hand (it speaks JSON-RPC on stdio, one message per line):
  ```bash
  printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | timeout 5 iris-memory mcp
  ```
  Good result: one JSON line that lists `memory_profile`, `memory_recall` and `memory_episodes` (and `memory_remember` only with the write flag in your shell).

Done means: the command is installed and `--check` is clean, the smoke test passed, the settings the person chose are in the env file (mode 0600), the facts they confirmed are in `iris-memory profile`, and the MCP entry and the timers are in place or reported as skipped with the reason.

## Tell the person

- What works: `iris-memory` stores and finds facts; list which were seeded or imported (names only, no bodies unless asked); the timers (on or off, and which model they use, and that exchanges go to that model).
- That the voice loop does not write exchanges into this store yet, so the writer will only have exchanges that something logs with `iris-memory log`.
- Which options are off: semantic search, hosted model, MCP write.
- What to try: say or type a preference to a Hermes session and ask it to recall it (if the MCP entry is live), or `iris-memory remember ...` then `iris-memory recall ...`.
- What was skipped, and that the MCP entry has not been verified against a running Hermes.
- Where the data lives: `~/.local/share/iris/memory/memory.db`, only on this machine, mode 0600. `iris-memory export --out FILE` writes everything as Markdown (mode 0600).

## When it goes wrong

- `ModuleNotFoundError: No module named 'iris_memory'` when running `python3 services/iris-memory/iris_memory_cli.py` from the checkout with `-I`: `-I` drops the script's directory from the path. Run the installed command, or run without `-I` from `services/iris-memory`. The installed command finds its package next to it in `~/.local/bin/iris_memory/`.
- `iris-memory: command not found`: `~/.local/bin` is not on `PATH`, or step 1 was not run. Use `~/.local/bin/iris-memory`.
- `install.sh` stops about the branch or a dirty tree: see `skills/iris-setup/RULES.md`; do not use `--force-branch` unless the person asked.
- `model queue unavailable: ...` (exit 1) from `distill` or `summarise`: nothing answers at the model URL, or it timed out after 90 s. Fix the URL or start the model server; the next run continues from where the last one stopped (the watermark moves only after a success). In the timer's unit the same line appears in `journalctl --user -u iris-memory.service -n 20 --no-pager`.
- `model queue reply has no message content`: the server at the URL is not an OpenAI chat completions endpoint. The request also carries `reasoning_effort: none`; a server that rejects that field would fail with its own HTTP error (not verified against other servers).
- `0 exchanges read` every time: expected until something logs exchanges (see the limits at the top).
- A fact is refused with a category (`api key`, `card number` and so on): the guard is deliberately broad; a note that says `token: ...` is refused. Rephrase without the value.
- A recalled fact is missing from `profile` but found with `--scope work`: text with a work signal (a term in `work-terms`, a `=> work` route header) is filed into the work scope. Readers default to personal. `iris-memory profile --scope work` shows them.
- Warning `semantic search is down (...); using keyword search only`: the open-memory service at `IRIS_MEMORY_SEMANTIC_URL` did not answer within 2 s; no call is made for 300 s. Keyword search keeps working; `iris-memory sync` pushes every fact again after an outage.
- The Anthropic client is not used though a key file exists: both `IRIS_MEMORY_REMOTE_MODEL=1` and a regular file with mode 0600 are required (a key file readable by others logs `... is readable by others (want 0600); ignoring it`).
- The MCP server lists no `memory_remember`: `IRIS_MEMORY_MCP_WRITE` is not exactly `1` in the entry's `env:` block. A call to the tool anyway returns a tool error that names the variable.
- `database is locked`: another process holds the store; it is a tool error and the server keeps serving. Retry.
- Rows written before scopes existed are all `personal`, including any that mention work; on an upgraded old store review `iris-memory export` once.

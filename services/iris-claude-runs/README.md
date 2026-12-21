# iris-claude-runs

A second agent backend for the voice relay. It serves the same runs API the relay speaks to
Hermes (`POST /v1/runs`, the event stream, stop, status, approval) and runs the work on the
[Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview). Which backend the
relay uses is one setting. The wire format, field by field, is in [CONTRACT.md](CONTRACT.md).

```
relay  --HTTP, bearer token-->  iris-claude-runs (127.0.0.1)  --SDK-->  Claude Code process
                                  |  voice rules: hooks and permission callback
                                  |  tools: Bash, files, web, skills, MCP servers
                                  '- sessions: relay session id -> Claude session (resume)
```

## What it needs

- Python 3.11 or later and, for the install, `uv` or `python3 -m venv`. The install puts
  everything in one virtual environment under `~/.local/share/iris/claude-runs/venv`
  from `requirements.txt` (exact versions, every file's sha256, installed with
  `--require-hashes --no-deps`). Nothing is installed system-wide. The SDK wheel bundles the
  Claude Code program it drives (about 400 MB unpacked).
- `bubblewrap` (`bwrap`) on PATH: by default (`IRIS_CLAUDE_ENV_SCRUB=1`) the commands Claude
  runs must not see the API key, which needs it, and the server refuses to start without it.
  It is installed on the box.
- An Anthropic API key in `~/.config/iris/anthropic.key` (mode 0600, one line). The install
  never creates one and nothing here asks for one.
- The Hermes pieces the voice loop already installs: the `sudo-approval-gate` plugin in
  `~/.hermes/plugins/` (required: the server refuses to start without it), the `work-mark`
  plugin (required by default: the server refuses to start without it unless
  `IRIS_CLAUDE_WORK_MARK_REQUIRED=0`, see "Work marking"), the skills in `~/.hermes/skills/`, and
  `~/.hermes/SOUL.md` and the `mcp_servers` of `~/.hermes/config.yaml`.

## Install, switch, roll back

```
deploy/claude-runs/install.sh --dry-run     # print what it would do
deploy/claude-runs/install.sh               # venv, service, launcher, unit, token file
iris-claude-runs --check                    # validates the key, token, plugins; prints a summary
systemctl --user enable --now iris-claude-runs
```

The install never enables, starts or restarts anything (`--restart` restarts the service, nothing
else). It creates `~/.config/iris/claude-runs.env` (a line `API_SERVER_KEY=<token>`, mode 0600,
the token never printed) when it is missing.

**Switch the relay to Claude:** put `IRIS_AGENT=claude` in `~/.config/iris/env` (or a
`systemctl --user edit iris-voice-relay` drop-in) and restart `iris-voice-relay`. That setting
picks `http://127.0.0.1:8644` and the token file above. `HERMES_API` and `HERMES_ENV_FILE`
still override either half.

**Roll back:** remove `IRIS_AGENT` (or set it to `hermes`) and restart the relay. Hermes was
never changed, and the service can be stopped (`systemctl --user disable --now
iris-claude-runs`) once nothing uses it. To remove it: delete
`~/.local/share/iris/claude-runs` (its sessions and the Claude transcripts of the voice
runs), `~/.local/bin/iris-claude-runs`, the unit and the token file.

## Settings

All are environment variables (a drop-in of the unit, or `~/.config/iris/env`); they are
read once at start.

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_CLAUDE_RUNS_PORT` | `8644` | Port on `127.0.0.1` (1024 to 65535). The server only ever binds loopback. |
| `IRIS_CLAUDE_RUNS_TOKEN_FILE` | `~/.config/iris/claude-runs.env` | The bearer token, as the relay reads its own: a line `API_SERVER_KEY=<token>`. Mode 0600, a regular file you own. |
| `IRIS_CLAUDE_KEY_FILE` | `~/.config/iris/anthropic.key` | The Anthropic API key, one line, mode 0600. It goes to the Claude Code process as `ANTHROPIC_API_KEY` and nowhere else. |
| `IRIS_CLAUDE_RUNS_DIR` | `~/.local/share/iris/claude-runs` | Data: the `venv`, the working directory, Claude's config and transcripts (`claude/`), `sessions.json`. |
| `IRIS_SOUL_FILE` | `$HERMES_HOME/SOUL.md` | The persona, read at every start. |
| `HERMES_HOME` | `~/.hermes` | Where the plugins, skills, `config.yaml` and `SOUL.md` are. |
| `IRIS_CLAUDE_MODEL` | `claude-sonnet-5-5` | The model of a run that does not name one. |
| `IRIS_CLAUDE_EFFORT` | `low` | `low`, `medium`, `high`, `xhigh` or `max`; what a run gets unless its body asks for another. |
| `IRIS_CLAUDE_SKILLS` | `iris-background,iris-mail,t3-code,iris-lamp` | Hermes skills (folders of `~/.hermes/skills/` with a `SKILL.md`) offered to Claude. A name that is not installed is skipped with a warning. |
| `IRIS_CLAUDE_MAX_RUNS` | `4` | Runs in flight (1 to 16); more are `429`. The relay's own limit is 4. |
| `IRIS_CLAUDE_WARM` | `1` | Idle Claude Code processes kept ready for new sessions (0 to 4). A new session takes one at once; a resumed session starts its own. Each costs memory, so 0 turns it off. |
| `IRIS_CLAUDE_APPROVAL_TIMEOUT_S` | `300` | An approval nobody answers is a deny after this many seconds. |
| `IRIS_CLAUDE_RUN_TTL_S` | `3600` | How long a finished run stays pollable. |
| `IRIS_CLAUDE_T3_TOKEN_FILE` | `~/.config/iris/claude-runs-t3.token` | An access token for the T3 Code MCP server, one line, mode 0600 (see "Tools"). |
| `IRIS_CLAUDE_ENV_SCRUB` | `1` | `1`: Claude Code strips credentials from the environment of the commands it runs (needs `bwrap`; the server refuses to start without it). `0`: no scrub, for a host without `bubblewrap`. Nothing else is accepted. |
| `IRIS_CLAUDE_WORK_MARK_REQUIRED` | `1` | `1`: the server refuses to start when the `work-mark` plugin cannot be loaded, so a work call is never left unmarked. `0`: start without work marking (`--check` says so); use it for tests and for a checkout without the plugin. |
| `IRIS_CLAUDE_MCP_ALLOW` | empty | Comma-separated globs of MCP tool names (`mcp__server__tool`) allowed in addition to the built-in read-only list (see "Voice rules"). |
| `IRIS_CLAUDE_MEMORY_AGENT` | `iris-claude` | The `OPEN_MEMORY_AGENT_ID` the open-memory server is started with, so memories Claude writes are told from Hermes's. |
| `IRIS_MEMORY_BIN` | the `iris-memory` found on PATH | The `iris-memory` binary; its `mcp` command is offered as the `iris-memory` MCP server when it exists. |

`iris-claude-runs --init-token` creates the token file when it is missing; `--check`
validates everything and prints the non-secret facts (port, model, MCP servers, skills,
whether work marking is on) without starting anything.

## Authentication, and the terms

The service uses an API key, never a Claude subscription login. `CLAUDE_CONFIG_DIR` points at
the service's own directory, which holds no login, and the key is passed only in the
environment of the Claude Code process. An always-on assistant that serves requests by itself
should be on an API key for a reason beyond tidiness: Anthropic's page "Legal and compliance"
for Claude Code (https://code.claude.com/docs/en/legal-and-compliance, read on 2026-11-26; the
page carries no date of its own) says that OAuth authentication "is intended exclusively for
purchasers of Claude Free, Pro, Max, Ultra, Team, and Enterprise subscription plans and is
designed to support ordinary use of Claude Code and other native Anthropic applications",
that developers building products or services on the Agent SDK "should use API key
authentication through Claude Console or a supported cloud provider", and that "advertised
usage limits for Pro, Max, and Ultra plans assume ordinary, individual usage of Claude Code and
the Agent SDK". It does not forbid the owner using their own key in their own setup. Re-read
the page before relying on this: the terms change. An API key bills per token to the key's
owner; set a spend limit in the Console.

## Voice rules

The rules that today live in Hermes's plugins and persona are enforced here, in code, on every
tool call, so the model cannot talk its way past them. One policy function judges each call;
it runs in a `PreToolUse` hook (which holds whatever the permission mode) and again in the
`can_use_tool` callback (for any call the hook left open), and a hook that fails blocks the
call. The checks, in order:

1. **Elevation** (`sudo`, `pkexec`, `doas`, `su` in a shell command): the real
   `sudo-approval-gate` plugin recognises it, and it is always refused, never asked about. The
   unit sets `NoNewPrivileges=yes`, so `sudo` could not work on this backend anyway, and an
   approval flow that cannot end in a run would only be a trap. (The approval endpoint and
   event stay in the API for the relay's sake; only the tests switch them on.)
2. **Destructive work**: refused, and the model is told to answer "That one needs your
   go-ahead in Matrix." Deleting, moving or truncating files (`rm`, `mv`, `truncate`, `dd`,
   `shred`, `find -delete`), `gh ... merge|delete|close`, `kill`, `pkill`, `killall`,
   `crontab -r`, `chmod -R`, `chown -R`, `mkfs`, force pushes, pushes to `main` or `master`,
   `git reset --hard`, `systemctl stop|disable|mask|restart`, reboots, uninstalling, dropping
   data, `docker` and `podman` (`run`, `rm`, `exec`, `down`, ...), and `python -c`, `node -e`
   or `perl -e` code that deletes, moves, or starts a process. A spoken yes cannot show who
   said it (the t3-code skill's rule).
3. **Installs and fetched code** (package managers, `pip`, `npm install|exec`, `pnpm dlx`,
   `uvx`, `npx`, `cargo install`, `hermes plugins/skills install`, a piped `curl ... | sh`, a
   downloaded file that is then run): refused, with the instruction to post one Matrix message
   (what, source, exact version, why) and say by voice that it waits for approval there
   (SOUL.md). A voice run has no way to receive that approval, so the install itself is done
   from Matrix; see Limits.
4. **Secret files**: neither read nor written, by Read, Grep, Glob or a shell command. A path
   is resolved first (`~`, `$HOME`, a relative path after `cd`, `..`, symlinks that exist),
   then judged. Everything under `~/.hermes` and `~/.config/iris` is secret except
   `~/.hermes/skills` and `~/.hermes/SOUL.md`; so are `~/.ssh`, `~/.gnupg`, `~/.claude.json`,
   `~/.config/*/credentials*`, and files named `*recovery-key*`, `auth.json`, `mcp-tokens/`,
   `.env` (not `.env.example`), `*token*.json`, `*.key`, `*.pem`, `.netrc`. A recursive search
   of a directory that contains a secret directory (`grep -r x ~`) is refused too.
5. **Writes** (Write, Edit, NotebookEdit) work only inside the run's own working directory
   (`$IRIS_CLAUDE_RUNS_DIR/work`).
6. **MCP tools** are allowed by name, not blocked by name: the read-only T3 tools (list, read,
   status, search) and `memory_search`, `memory_status`, `memory_profile`, `memory_recall` and
   `memory_episodes`, plus the globs in `IRIS_CLAUDE_MCP_ALLOW`. Every other MCP tool, and any
   tool this list does not know, is refused. To let a run use one, add its name to
   `IRIS_CLAUDE_MCP_ALLOW` after reading what it does.

These are patterns, not a sandbox. A determined command can be written that none of them
matches, and anything running outside the agent is unaffected. They add to, and do not
replace, the model's own judgment and Claude Code's permission system.

**Work marking** (the `=> work` header of PR #35). When the `work-mark` plugin is installed
(`~/.hermes/plugins/work-mark/`), every tool call goes to its `is_work_call`, and a work call
(a T3 tool on a work environment, `iris-mail --account work`) writes the marker file the
relay reads, named for the relay's own `session_id`, exactly as it does for Hermes; the result
of `t3_environment_links` is handed to its `learn_environments`. The plugin is
required: if it cannot be loaded the server refuses to start (fails closed), unless
`IRIS_CLAUDE_WORK_MARK_REQUIRED=0`, which turns work marking off (`--check` says so) and leaves
the relay with only the `=> work` header the instructions ask for. The server imports the
plugin file; it does not copy its logic.

## Tools

- **Built-in:** Bash (the terminal), Read, Write, Edit, Glob, Grep, WebFetch, WebSearch, Skill
  and Agent (subagents, for short subtasks inside one turn).
- **MCP servers:** the enabled entries of `mcp_servers` in `~/.hermes/config.yaml`
  (today `open-memory`, as `OPEN_MEMORY_AGENT_ID=iris-claude`, and `t3code`), plus
  `iris-memory mcp` when the `iris-memory` binary exists. Only these servers are used
  (`strict_mcp_config`), whatever else Claude Code is configured with.
- **T3 Code needs its own token.** Hermes's sign-in (`~/.hermes/mcp-tokens/`) is not shared.
  T3's `/mcp` accepts an OAuth access token, not a `t3 auth session issue` bearer
  (docs/hermes-t3code.md). Get one the way `deploy/hermes/t3-mcp-login.sh` gets Hermes's (a
  one-time pairing token approves an OAuth client; the walkthrough is in
  docs/hermes-t3code.md), and put the access token on one line in
  `~/.config/iris/claude-runs-t3.token` (mode 0600); it is sent as `Authorization: Bearer`.
  Without that file `t3code` is still offered but with no credentials, so its calls fail;
  nothing else is affected. Not verified end to end: no T3 token was minted while this was
  written. T3 keeps a sign-in for 30 days, and this service does not refresh it.
- **Skills:** the skills named in `IRIS_CLAUDE_SKILLS` are linked from `~/.hermes/skills/`
  into the working directory's `.claude/skills/`. They are the same `SKILL.md` files Hermes
  reads, in the same format; nothing is copied. Only project settings are loaded
  (`setting_sources=["project"]`), so the user-level `~/.claude` (with its development rules)
  is not.
- **Persona:** `~/.hermes/SOUL.md` is read at every start and appended to a short preamble
  that says the assistant runs on Claude. It is not stored in this repository. Where it names
  Hermes commands, the preamble tells the model to use its own equivalents.

## Sessions and warmth

A relay session id maps to a Claude session id (kept in `sessions.json`, mode 0600, entries
dropped after 7 days), so the relay's yes/no answer, which goes back into the session that
asked, continues the same conversation. A fresh request normally has a new session id and its
recent conversation in `conversation_history`, which the server puts into the prompt. The
Claude Code process of a run is closed when the run ends. For a new session it is taken from
the idle ones (`IRIS_CLAUDE_WARM`), so the process start (the dominant cost) is not on the
request's clock.

Prompts are sent verbatim (`verbatim_prompts`), so something said aloud cannot expand into
`@/path` file reads or a slash command.

## Background helpers (a gap)

The `iris-background` skill starts a detached Hermes run (`hermes chat -q`, in its own systemd
scope) and the relay announces the result from the job record. It still works under this
backend, because the skill is loaded and runs the same script, but the helper is a Hermes run,
not a Claude one. The SDK's background facility (a subagent with `background`, whose end comes
back as a task notification into the same session) does not fit here, because a run's Claude
process is closed when its turn ends, which would kill the helper and lose the notification.
A Claude-native helper (a detached `claude -p` worker that writes the same job record) is not
built.

## Limits and known gaps

- Runs are held in memory; a restart loses the runs in flight (the relay then says it lost
  track of the run) but keeps the session map.
- Installs are refused by voice and there is no inbound path for a Matrix approval; an
  install approved in Matrix is done by the Matrix side (Hermes's gateway), not by this
  service. Elevated commands are always refused (see Voice rules).
- The T3 token is manual and unrefreshed (above).
- `provider` in a request body is ignored; reasoning events are not streamed.
- The policy is a pattern guard (above). Tool results and web pages are untrusted text; the
  model's judgment still matters.
- Verified: the SDK options against the real SDK and its bundled program (a client connects,
  the hooks are applied, the skill is listed, the API key is the auth source, no login), and
  all the behaviour above against a fake SDK. Not verified: a real model turn (no key was
  created or used), the T3 token, `bwrap` scrubbing on the box, and the service under systemd.

## Tests

```
python3 -I services/iris-claude-runs/tests/test_runs.py
python3 -I services/iris-claude-runs/tests/test_config_tools.py
python3 -I tests/claude-runs-relay-contract-test.py
```

The tests never load the `work-mark` plugin from `~/.hermes` (they use a stand-in or the
checkout's copy), so they need no setting for it; to run the service itself from a checkout
without the plugin, set `IRIS_CLAUDE_WORK_MARK_REQUIRED=0`.

They need PyYAML (`pip install --require-hashes -r services/iris-claude-runs/requirements-test.txt`
in a virtual environment; CI does that) and no network, no model and no Claude Code process:
`fake_sdk.py` (in the service's own tests folder) stands in for the SDK and imitates what the real client does with a tool
call (hook, then permission callback, then the tool). The contract test uses the relay's own
client code and the real `sudo-approval-gate` plugin.

## Updating the pins

Edit `requirements.in`, then regenerate the hashed file in a throwaway container, for example
`uv pip compile requirements.in --universal --python-version 3.11 --generate-hashes
--no-header -o requirements.txt`. Never edit `requirements.txt` by hand; re-run the tests and
the install in a container after any change.

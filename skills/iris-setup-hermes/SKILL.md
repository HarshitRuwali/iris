---
name: iris-setup-hermes
description: Installs and configures Hermes Agent, the agent behind Iris, and everything Iris needs inside it (model provider, gateway service, the API server the voice relay calls, toolsets, Iris's Hermes skills and plugins, the approvals block). Use when the person asks to set Iris up and Hermes is missing or not yet wired for the voice loop.
---
# Set up Hermes for Iris

Hermes Agent (https://github.com/NousResearch/hermes-agent) is the agent behind Iris: the voice relay hands every request the local commands do not take to Hermes over its HTTP API server on `127.0.0.1:8642`, and Hermes's gateway holds the Matrix connection. When this skill is done, Hermes runs as a user service, its API server answers the relay with a key the relay can read, Iris's skills and plugins are installed, and the plugins this part owns are enabled. It is the second core part: it needs `iris-setup-machine` first (the Rust toolchain that builds `iris-matrix-send`, and lingering), and `iris-setup-matrix` comes right after it. The relay exits at start without the API key this skill writes, so `iris-setup-voice` checks for it. `iris-setup-t3` adds the T3 Code connection afterwards.

Who enables which plugin, so each is enabled once and the gateway restarts once per skill: `matrix-outbox`, `sudo-approval-gate` and `a2a-handoff` here (step 8); `work-mark` in `iris-setup-matrix` (step 6, with the work room); `alerts-log` in `iris-setup-notifications` (step 7, with the alerts room). All Hermes settings in `~/.hermes/.env` that this skill writes are added before its one gateway start or restart (step 10).

Follow the ground rules in `skills/iris-setup/RULES.md`.

Upstream sources read for this skill on 2026-12-05 (no version number is printed on any of these pages):
https://github.com/NousResearch/hermes-agent, https://hermes-agent.nousresearch.com/docs/getting-started/installation, https://hermes-agent.nousresearch.com/docs/user-guide/features/api-server. Command flags below were checked against `--help` of a Hermes `v0.23.6 (2026.9.24)` install. Where this skill says "as this repo's docs state", the repo names a Hermes setting that was not checked against Hermes itself.

## Ask the person

Collect these in one round at the start.

1. **Which model provider Hermes should use, and its credential** (an API key, or a sign-in for providers that use one). Why: Hermes cannot answer without a model. Example: "OpenRouter with a key", "Anthropic with a key", "Nous Portal sign-in". The key is a secret: it is entered through Hermes's own prompt (step 2), never in plain chat, never on a command line. It is stored by Hermes in `~/.hermes/.env` (mode 0600) or in its own credential store, never printed. The answer also decides step 5 (the background helper's model) and `iris-setup-site` step 6 (the lookup model): both default to Anthropic.
2. **Optional: another agent reachable over A2A** (a peer Hermes or another A2A agent). Why: only then are the `a2a` toolset and the `a2a-handoff` plugin worth enabling. Default: no. Most people have none.

Nothing else is asked. Do not ask about the API server key: you generate it. The alerts room is asked by `iris-setup-notifications`, the work room by `iris-setup-matrix`.

## Needs root

List these to the person once and run them only after their yes. Each is conditional, so run only what the checks below show is missing.

- Hermes's installer needs `git`, `curl`, `tar` and a SHA-256 tool (upstream, 2026-12-05). If `command -v git curl tar sha256sum` shows one missing, the person's package manager installs it (Debian or Ubuntu: `sudo apt install git curl tar coreutils`). Upstream also says the installer installs `libatomic` itself when it is missing, "as root or via `sudo -n`".
- Keeping the gateway running after the person logs out needs lingering. `iris-setup-machine` owns that step (its step 3); here you only check it.
- A Rust toolchain (`cargo`) is needed to build `iris-matrix-send` in step 7. It comes from `iris-setup-machine` (step 4, a user-level `rustup` install, no root). If `cargo` is still missing, finish that step first.

## Check first

```bash
command -v hermes && hermes --version        # installed? which version?
hermes doctor                                # what Hermes itself says is missing
hermes gateway status                        # is the gateway service installed and running?
systemctl --user list-unit-files 'hermes-gateway*'   # the Iris units name hermes-gateway.service
loginctl show-user "$USER" -p Linger         # Linger=yes means the gateway survives logout
curl -s -m 5 -w ' [%{http_code}]\n' http://127.0.0.1:8642/health   # is the API server up?
hermes plugins list --plain | grep -E 'matrix-outbox|work-mark|alerts-log|sudo-approval-gate|a2a-handoff'
hermes tools list --platform api_server      # which toolsets the API server platform has
command -v cargo                             # needed for step 7
```

Check key presence without showing values (counts only, never `cat` the file):

```bash
for k in API_SERVER_ENABLED API_SERVER_KEY IRIS_BG_MODEL IRIS_BG_PROVIDER IRIS_BG_TOOLSETS; do
  printf '%s lines: ' "$k"; grep -c "^${k}=" ~/.hermes/.env 2>/dev/null || true
done
```

What the answers mean:

- `command -v hermes` prints nothing: do step 1. A version prints: skip step 1.
- `/health` returns `{"status": "ok", ...} [200]`: the API server is already running; skip step 3 when both key lines show `1`. Connection refused: the gateway is stopped or the API server is not enabled.
- A count of `0` (or no number, when `~/.hermes/.env` does not exist yet) for `API_SERVER_ENABLED` or `API_SERVER_KEY`: step 3 adds it. `1`: leave it alone. More than `1`: two lines of the same name, which the relay and Hermes may read differently; keep the first, remove the other with the person's yes.
- `hermes gateway status` or `list-unit-files` shows `hermes-gateway.service` installed: skip step 4.
- A plugin line reads `enabled  user  <version>  <name>`: already enabled, skip it in step 8. `not enabled` or no line: still to do. Plugins show as `user` once step 7 has copied them.
- `Linger=no`: tell the person the gateway stops at their last logout until `iris-setup-machine` step 3 is done.
- Anything the person already has (a provider, an existing key, a working gateway) is kept. Do not reinstall or reconfigure it.

## Steps

1. **Install Hermes, when it is missing.** Use the upstream command exactly as published (read on 2026-12-05 on the repository page and the installation page; it supports Linux, macOS and WSL2):

   ```bash
   curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
   ```

   The installer puts the code in `~/.hermes/hermes-agent/`, the launcher in `~/.local/bin/hermes` and the data in `~/.hermes/`. An interactive run also starts Hermes's setup wizard. The installation page lists a `--non-interactive` flag for the script; when you have no terminal, pass it through bash as `curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash -s -- --non-interactive` (the flag is from upstream's page; the `bash -s --` hand-over is plain shell and was not run here). Then open a new shell or run `export PATH="$HOME/.local/bin:$PATH"`.
   Good: `hermes --version` prints a version line and `hermes doctor` runs. If the page cannot be reached, or the command fails, say so in the report and stop this skill: do not substitute another install method from memory. Hermes's own `hermes update` updates it later (upstream README).

2. **Choose the model provider and give Hermes its credential.** Hermes's own commands are `hermes model` (interactive provider and model picker), `hermes setup model` (the same section of the wizard) and `hermes auth add <provider> --type api-key` (the key is "prompted securely" when `--api-key` is left out, so it never lands on a command line). All three need a terminal. If your harness has none, ask the person to run the one that fits in their own terminal and wait; that is the one time the person types a command, and only because the secret cannot go through the harness. Never use `--api-key <value>` or `hermes config set <KEY> <value>` with the key as the value: either puts the key on a command line.
   Good: `hermes status` shows the provider as configured (`hermes auth status <provider>` takes the provider id), and `hermes doctor` raises no provider error. A short real call is the proof: `hermes -z "say ok"` (`-z, --oneshot PROMPT` in `hermes --help`: one prompt in, only the final answer out) prints an answer.
   Not good: a 401 or a "no provider" message means the key or provider is wrong; run step 2 again, do not guess other settings.

3. **Enable the API server and generate its key.** The relay needs the API server on `127.0.0.1:8642` (`HERMES_API`, default `http://127.0.0.1:8642`) and reads `API_SERVER_KEY` from `~/.hermes/.env` (`HERMES_ENV_FILE`), as `docs/voice/install.md` and the relay's docstring state. The relay finds the key by looking for a line that starts exactly with `API_SERVER_KEY=` (no `export`, no leading space, quotes are stripped). Upstream's API server page says `API_SERVER_ENABLED` defaults to false, the port to 8642, the host to `127.0.0.1`, and that `API_SERVER_KEY` is required on every deployment, loopback included. Add the two lines, only when they are missing. The key is made and appended inside one Python process, so it never appears in a process list, on a command line or in the output:

   ```bash
   umask 077; mkdir -p ~/.hermes
   grep -q '^API_SERVER_ENABLED=' ~/.hermes/.env 2>/dev/null || printf 'API_SERVER_ENABLED=true\n' >> ~/.hermes/.env
   grep -q '^API_SERVER_KEY=' ~/.hermes/.env 2>/dev/null || python3 -I -c 'import os, secrets; f = open(os.path.expanduser("~/.hermes/.env"), "a"); f.write("API_SERVER_KEY=" + secrets.token_hex(32) + "\n"); f.close()'
   chmod 600 ~/.hermes/.env
   ```

   (Make sure the file ends with a line break before appending: `tail -c1 ~/.hermes/.env | od -An -c` prints `\n` for a good file; if it prints anything else, append one first with `printf '\n' >> ~/.hermes/.env`. This prints one character, not a value.)

   Do not set `API_SERVER_HOST` to anything but `127.0.0.1`: the API server runs terminal commands for whoever holds the key. Keep the default port; if the person's port 8642 is taken, the relay must be told too: `HERMES_API` in `~/.config/iris/env` (`docs/voice/config/iris-voice-relay.md`), set with the helper of `iris-setup-site` once that file exists; say so in the report.
   Good: `grep -c '^API_SERVER_KEY=' ~/.hermes/.env` prints `1`.

4. **Install the gateway as a user service, when it is not installed.** The relay's unit (`deploy/voice/iris-voice-relay.service`) is ordered `After=hermes-gateway.service` and `Wants=hermes-gateway.service`, so the user unit must be called `hermes-gateway.service`. Hermes's installer command (flags from `hermes gateway install --help`):

   ```bash
   hermes gateway install --start-on-login --no-start-now
   systemctl --user list-unit-files 'hermes-gateway*'
   ```

   Good: the second command lists `hermes-gateway.service`. If Hermes named it differently, say so in the report: the relay's ordering line then does not apply, and every skill that restarts `hermes-gateway` must use that name. The service is started in step 10 after everything is configured, so it starts once.

5. **Toolsets of the API server platform.** The relay's voice runs go through the `api_server` platform, so what Iris can do by voice is limited to the toolsets enabled there. Iris's skills run commands through the `terminal` tool and read their instructions through `skills` (`hermes/skills/iris-background/SKILL.md`, `hermes/skills/iris-lamp/SKILL.md`, `hermes/skills/iris-presence/SKILL.md`, `hermes/skills/iris-mail/SKILL.md`). On a Hermes `v0.23.6` install, `hermes tools list --platform api_server` showed `web`, `terminal`, `skills`, `todo`, `memory`, `session_search` and `cronjob` enabled by default; check that `terminal` and `skills` are enabled on this machine and enable any that is not:

   ```bash
   hermes tools list --platform api_server
   hermes tools enable terminal skills --platform api_server
   ```

   Only when the person has an A2A peer (question 2): `hermes tools enable a2a --platform api_server`. As this repo's docs state (`docs/voice/install.md`), the voice runs reach a peer over A2A through the `a2a` toolset in `platform_toolsets.api_server`, and the box this repo came from set it by hand as `[hermes-api-server, a2a]`; nothing in this repo sets or checks it. The Spotify and T3 Code toolsets are owned by the music setup and by `iris-setup-t3`.
   Background helpers: `iris-background` starts helpers with the toolsets `a2a,file,memory,skills,terminal,web,t3code` and the model `claude-haiku-5-5` on `anthropic` unless told otherwise (`hermes/skills/iris-background/SKILL.md`). For a person with no Anthropic credential and no A2A peer or T3 Code, set the helper's defaults in `~/.hermes/.env` (the settings are `IRIS_BG_MODEL`, `IRIS_BG_PROVIDER`, `IRIS_BG_TOOLSETS`, as `docs/voice/background-jobs.md` states): the model and provider the person chose in step 2, and `file,memory,skills,terminal,web`. Whether Hermes rejects a toolset it does not have, such as `a2a`, was not tested; setting the list avoids finding out.

   ```bash
   grep -q '^IRIS_BG_TOOLSETS=' ~/.hermes/.env || printf 'IRIS_BG_TOOLSETS=%s\n' 'file,memory,skills,terminal,web' >> ~/.hermes/.env
   ```

   Add `IRIS_BG_MODEL=<model>` and `IRIS_BG_PROVIDER=<provider>` the same way (the values are not secret), only when the person's provider is not Anthropic. Keep any `IRIS_BG_` line that is already there (the counts in "Check first"): it is the person's own choice.

6. **Check that the repo is installable.** `deploy/voice/install.sh` installs from a clean checkout of `master` and stops on any other branch or with local changes (`--force-branch` overrides it only when the person asked for that branch; a dry run is always allowed). Run the dry run first and read it:

   ```bash
   deploy/voice/install.sh --dry-run hermes-skills hermes-plugins runbook
   ```

   Good: it prints `+ cargo build --release -p iris-matrix-send`, one `unchanged` or `+ install ...` line per file, then `Dry run: nothing was changed.` Note which components it covers: `hermes-skills` copies every folder under `hermes/skills/` to `~/.hermes/skills/` except a skill that has its own job installer (`hermes/jobs/<skill>/install.sh`; today that is `iris-mail`, which `iris-setup-mail` copies by hand because its job installer does not), plus the relay's `iris_work.py` next to `bg_task.py`; `hermes-plugins` copies every plugin under `hermes/plugins/` to `~/.hermes/plugins/` and builds and installs `~/.local/bin/iris-matrix-send`; `runbook` joins the `docs/voice/` pages into `~/.hermes/docs/voice-loop.md` (Iris's own manual). `HERMES_HOME` moves all of them.

7. **Install them.**

   ```bash
   deploy/voice/install.sh hermes-skills hermes-plugins runbook
   ```

   Good: `installed` or `unchanged` per file, no `error:` line, and `ls ~/.local/bin/iris-matrix-send` exists. It never enables a plugin and never restarts anything. If it stops with "refusing to install from ...", the checkout is not on `master` or has local changes: tell the person and ask which they want, do not add `--force-branch` yourself.

8. **Enable the plugins.** Each plugin is a folder under `hermes/plugins/` with a `plugin.yaml`; they register only inside the gateway process (`sys.argv` holds `gateway run`) and take effect after the gateway restarts. What each does, from its `plugin.yaml` and module docstring:

   | Plugin | What it does | Needs | Enable |
   |---|---|---|---|
   | `matrix-outbox` | Serves a Unix socket in the gateway so every Matrix post (voice notes, background results, notifications) goes out through the gateway's live Matrix session, never a one-shot `hermes send` | Hermes's Matrix platform connected (`iris-setup-matrix`). The relay's posts depend on it | Required when Matrix is used. Enable it. |
   | `work-mark` | Marks a Hermes session as work when it calls a T3 tool on a work environment or runs `iris-mail --account work`, so the relay posts it to the work room. Observes only, writes an empty marker file | T3 Code or the mail job with a work account, and the work room | Not here: `iris-setup-matrix` step 6 enables it with the work room |
   | `alerts-log` | Appends the title and firing or resolved state of each message in a named alerts room to `~/.local/share/iris/alerts.jsonl`, for `iris-notify` | The alerts room admitted by `MATRIX_ALLOWED_ROOMS`; room named by `IRIS_ALERTS_ROOMS` or `IRIS_ALERTS_ROOM_NAME` (default `Homelab Alerts`) | Not here: `iris-setup-notifications` step 7 enables it with the alerts room |
   | `sudo-approval-gate` | Asks the owner before any command with `sudo`, `pkexec`, `doas` or `su`; harmful ones are refused by `approvals.deny` | The approvals block (step 9) | Recommended whenever the account Iris runs as has passwordless sudo. Enable it |
   | `a2a-handoff` | Keeps follow-ups to an A2A peer in one conversation, posts "handing this to ..." in Matrix threads, and adds `--deliver` to a background start made in a Matrix session | Hermes's `a2a_call` tool (the `a2a` toolset) | Optional. Only for question 2 |

   Enable what applies, one at a time (`hermes plugins enable --help`: it takes the plugin name; it may ask whether to grant "built-in tool override", which none of these needs: pass `--no-allow-tool-override`):

   ```bash
   hermes plugins enable matrix-outbox --no-allow-tool-override
   hermes plugins enable sudo-approval-gate --no-allow-tool-override
   ```

   Good: `hermes plugins list --plain | grep -E 'matrix-outbox|sudo-approval-gate'` shows `enabled  user`. The repo's own next steps (`deploy/voice/components/hermes-plugins.sh`) and `docs/approval-bridge.md` enable `sudo-approval-gate` and `a2a-handoff` by adding the name to `plugins.enabled` in `~/.hermes/config.yaml` instead. If `hermes plugins list --plain` does not show one of them as enabled after the command, do that: keep a copy of the file first (`cp -p ~/.hermes/config.yaml ~/.hermes/config.yaml.before-iris`), add the one name with a tool that does not print the file, check with `hermes config get plugins.enabled`, and say it in the report.

9. **The approvals file, for `sudo-approval-gate`.** `hermes/config/approvals.yaml` is a template of the top-level `approvals:` block, an `approvals.deny` list of fnmatch globs that refuse harmful root commands outright (partitioning, sudoers, accounts and passwords, firewall flushes, stopping Tailscale, SSH or monitoring agents, root shells, piping a download into sudo). `docs/approval-bridge.md` explains it: the plugin checks the globs first and blocks a match, and every other elevated command goes to the owner for approval; with nobody to answer, Hermes refuses. It is a guard inside the agent, not a privilege boundary. Install it at the top level of `~/.hermes/config.yaml`:
   - Keep a copy first: `cp -p ~/.hermes/config.yaml ~/.hermes/config.yaml.before-iris`.
   - If `grep -c '^approvals:' ~/.hermes/config.yaml` prints `0`, append the file's `approvals:` block (everything below the comment header) to the end of `config.yaml`. If it prints `1`, the person already has an `approvals:` block: merge the `deny` globs into it by hand, never overwrite their settings (ask first if the merge is not obvious).
   - Check that the result parses and that Hermes sees it: `hermes config check`, then `hermes config get approvals --json`.
   Skip this step when `sudo-approval-gate` was not enabled. Hermes configuration keys named here (`approvals.deny`, `plugins.enabled`) are as this repo's docs state; the approvals file has not been checked against a running Hermes in this skill.

10. **Start or restart the gateway once, then check the relay's view.** Plugins and `.env` changes load when the gateway starts. This is this skill's only start or restart of the gateway; everything above is done first:

    ```bash
    systemctl --user restart hermes-gateway
    ```

    `restart` also starts a stopped unit, so it covers a first start. Upstream says a running gateway needs a restart to pick up API server settings. If the relay already runs (a later re-run of this skill), it needs nothing: it reads the key on first use. Then wait a few seconds and run the Verify section. Matrix is not connected yet at this point (`iris-setup-matrix` comes next and restarts the gateway once more at its end); `matrix-outbox` loads now and serves its socket once Matrix is up.

## Verify

```bash
systemctl --user is-active hermes-gateway                       # active
curl -s -m 5 -w ' [%{http_code}]\n' http://127.0.0.1:8642/health   # {"status": "ok", ...} [200]
hermes plugins list --plain | grep -E 'matrix-outbox|sudo-approval-gate|work-mark|alerts-log|a2a-handoff'
ls ~/.hermes/skills/iris-background/SKILL.md ~/.hermes/skills/iris-background/bg_task.py ~/.local/bin/iris-matrix-send ~/.hermes/docs/voice-loop.md
```

The relay's own view: it sends the key as a bearer token, so prove the key works the same way, without putting it on a command line (curl reads its options from standard input with `-K -`, and `printf` is a shell builtin):

```bash
key="$(grep '^API_SERVER_KEY=' ~/.hermes/.env | head -n1 | cut -d= -f2- | tr -d "\"'")"
printf 'header = "Authorization: Bearer %s"\n' "$key" | curl -s -m 10 -o /dev/null -w '%{http_code}\n' -K - http://127.0.0.1:8642/v1/models
unset key
```

Done when: the gateway is `active`; `/health` answers 200; the authenticated call prints `200` (and the same call without the header, `curl -s -m 10 -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8642/v1/models`, prints `401`, which proves the key is checked); `hermes plugins list` shows `enabled` for each plugin chosen in step 8; the files in the `ls` command exist. After the relay is installed and started by `iris-setup-voice`, `journalctl --user -u iris-voice-relay -n 20 --no-pager` must not contain `API_SERVER_KEY missing`.

## Tell the person

- What works now: Hermes is installed and answers through the chosen provider; its gateway runs as a user service; the API server is up on this machine only; Iris's skills and the runbook are installed; the named plugins are enabled.
- What to try: `hermes -z "say ok"` for a plain answer. Voice and Matrix come with the other setup skills.
- What was skipped and why: `a2a-handoff` and the `a2a` toolset (no A2A peer), the approvals block if `sudo-approval-gate` was not enabled, the helper model settings if they use Anthropic. (`work-mark` and `alerts-log` belong to the Matrix and notification parts.)
- What needs them: the provider credential if you could not take it; a decision when the checkout was not on `master`.
- Say that approvals are only a guard inside Hermes: anything running as the same account outside Hermes can still use sudo.

## When it goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| `hermes: command not found` after the install | `~/.local/bin` is not on `PATH` in this shell | `export PATH="$HOME/.local/bin:$PATH"` or open a new shell (upstream) |
| The upstream page or script cannot be reached | No network or the vendor moved it | Stop, report it, do not use a remembered install method |
| `/health` fails with connection refused | `API_SERVER_ENABLED=true` is missing from `~/.hermes/.env` or the gateway was not restarted after it was added (upstream's troubleshooting says a failing `/health` means exactly this) | Step 3, then step 10 |
| `/v1/models` returns 401 with the key | The relay's key and the gateway's differ: the gateway started before the key was written, or a second `API_SERVER_KEY` line exists | `grep -c '^API_SERVER_KEY=' ~/.hermes/.env` must print `1`; restart the gateway |
| The relay exits with "API_SERVER_KEY missing from ..." | The line is absent, indented or prefixed with `export` in the env file the relay reads (`HERMES_ENV_FILE`, default `~/.hermes/.env`) | Fix the line (`docs/voice/operations.md` lists this symptom) |
| The relay exits with "No such file ... voice-notes-room" | The Matrix room id file is missing; this is `iris-setup-matrix`, not Hermes | See that skill |
| The relay logs `matrix post failed (exit 3)` | No gateway socket: gateway down or `matrix-outbox` not enabled or the gateway was not restarted after enabling it (`docs/voice/matrix-sends.md`: exit 3 = no socket) | Steps 8 and 10 |
| `install.sh` says "refusing to install from ..." | Not on `master` or the tree is dirty | Ask the person; `--force-branch` only if they ask for that branch |
| `install.sh` stops with `missing required command: cargo` | No Rust toolchain in this shell (`install.sh` needs `cargo` for `iris-matrix-send`) | `. "$HOME/.cargo/env"`, or `iris-setup-machine` step 4 |
| A skill is not seen by Hermes | Hermes reads a skill folder on the next session | Start a new session; no restart is needed (`deploy/voice/components/hermes-skills.sh`) |
| A plugin shows `not enabled` after `hermes plugins enable` | The enable did not complete (a prompt about tool override unanswered) | Run it again with `--no-allow-tool-override` |
| A sudo command from Hermes is not asked about | `sudo-approval-gate` not enabled, or the gateway was not restarted, or approvals are off (`approvals.mode: off` or `--yolo` skip the gate, per `docs/approval-bridge.md`) | Steps 8 to 10 |
| Background helpers fail at once | The helper's default model is `claude-haiku-5-5` on `anthropic`, which needs an Anthropic credential | Set `IRIS_BG_MODEL` and `IRIS_BG_PROVIDER` as in step 5 |

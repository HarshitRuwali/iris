# t3-digest

A project digest for T3 Code, refreshed in the background and read instantly. Iris answers
"where are we on <project>", "is the <project> build complete" and "what's pending on
<project>" from one file instead of walking T3 through many tool calls.

Standard library only, Python 3.

## What it does

Every five minutes `t3-digest` asks T3 Code about the local server (this box) and each linked
environment that answers. For every project it records the threads updated in the last 14
days (title, id, state, last update, branch, linked pull requests, and the first 600
characters of the latest assistant message) and writes, in `~/.local/share/iris/context/`
(directory 0700, files 0600, each written atomically):

| File | Content |
| --- | --- |
| `t3-digest.json` | Everything collected, with `generated_at`; one record per environment, project and thread. |
| `t3-digest.md` | The same for a model prompt, capped near 6 KB: one section per project, newest first, with what is running or waiting, what finished last, what failed and the open pull requests. The cap shrinks summaries first, then drops the oldest projects (the file says so). |
| `t3-aliases.json` | Every spoken or misheard spelling of a project name, mapped to `{env, project}`. |
| `t3-hotwords.txt` | Candidate hotwords: the names of projects with recent threads. Never applied (see Hotwords). |

Thread `state` is `running` (T3 `preparing`, `queued`, `starting`, `running`), `waiting`
(T3 `waiting`, a thread that needs an answer), `done` (`completed`), `idle`, `stopped`
(`interrupted`, `cancelled`, `rolled_back`) or `error` (`failed`); the raw T3 status is kept as
`status`. Subagent threads are left out; their parent thread carries the story. A thread with
no messages is listed with `no_messages: true` and no summary. A project with no thread in the
window is only named at the end of the Markdown.

### Environments

An environment that does not answer (T3 reports it unreachable, or a call fails) is listed
with `reachable: false`, the error, and its last good data with the date it was collected
(`last_good_at`). If the local T3 itself cannot be reached or the sign-in has lapsed, every
environment keeps its last good data the same way and the run exits 1. An environment that
is no longer linked drops out of the digest.

Environments whose label is in the work list carry `work: true` in the JSON and `WORK` in the
Markdown. The default list is `optimuslabs`; `--work-env LABEL` (repeatable) replaces it. Work
answers are for voice only: the skill forbids posting them to the personal Matrix room,
memory or notes until a separate work room exists.

### Pull requests

The digest holds each linked pull request's number, repository, URL and state (from T3's
thread list). Check results are not collected: T3 serves pull request checks only to a client
running inside a thread, so `checks` is `null`. The skill points Hermes at `gh pr checks` for
the pull requests on this box.

## How it reaches T3

The `t3` command line covers only this box's server and has no project listing, so it cannot
see linked environments. T3's MCP endpoint does: `t3_environment_links`, `t3_project_list`,
`t3_thread_list` (with `allProjects`, one call per hundred threads) and `t3_thread_read`
(with an `environmentId` for a linked machine). The collector speaks the few JSON-RPC calls
this needs over streamable HTTP itself, and signs them with Hermes's own OAuth access token,
`~/.hermes/mcp-tokens/t3code.json`. That is the smallest option: it has no dependency, does
not import Hermes (whose internals change between releases) and adds no second sign-in.
T3 gives that token 30 days and no refresh token, and `t3-links-renew` (docs/hermes-t3code.md)
renews it daily, so the digest depends on that renewal. The URL is the issuer recorded beside
the token (`t3code.meta.json`).

- Only read tools are called. Nothing in T3 is changed.
- The token is sent only to a loopback, private, tailnet or `*.ts.net` host (`--allow-remote`
  lifts that) and is never printed, logged or written anywhere. Errors name the failure, never
  a body or a header.
- Thread reads are budgeted: the newest six threads per project (`--reads-per-project`), 80 per
  environment (`--max-reads`), stopping after 120 seconds (`--deadline`). A run on the box
  takes a few seconds.

## Spoken names

The alias table is built from every project's title and folder name (the words spaced and
run together: `open-memory-stack` is heard as "open memory stack"), plus the manual table.
Misheard spellings cannot be guessed, so they are added by hand:

- `aliases.json` next to this file is the shipped table (`install-t3-digest.sh` copies it to
  `~/.local/share/iris/t3-digest/aliases.json`).
- `~/.config/iris/t3-aliases.json` holds your own additions, in the same format, and survives
  an install. Both are merged.

```json
{
  "projects": {"ardia": ["aria", "arya", "ardea"], "skill-scanner": ["skillspatrol", "skills patrol"]},
  "hotwords": {"skill-scanner": ["Skills Patrol"]}
}
```

`projects` keys match a project title or folder name by its letters and digits only
(`Skills-Patrol` matches `skillspatrol`). `hotwords` lists the spoken forms worth boosting.

### Hotwords

The listener boosts the phrases in the file named by `HOTWORDS_FILE` (one per line, casing
matters, see `services/iris-listen`). This job never edits it. `t3-digest --print-hotwords`
reads the last digest and prints the lines the live file lacks:

```
t3-digest --print-hotwords [--hotwords-file PATH]
```

Candidates are the project titles in file casing plus the manual `hotwords`; misheard
spellings are left out on purpose, since boosting them would teach the recogniser the
mistake. Every extra phrase dilutes the boost, so add only names that are said aloud and
recognised badly.

## Install

```
deploy/hermes/install-t3-digest.sh --dry-run
deploy/hermes/install-t3-digest.sh --enable
```

The script copies `t3-digest` to `~/.local/bin/`, the alias table, `t3-digest.service` and
`t3-digest.timer` (from `deploy/hermes/`) to `~/.config/systemd/user/`, and the `t3-status`
skill to `~/.hermes/skills/t3-status/`. Without `--enable` it enables nothing; `deploy/voice/install.sh`
runs it that way. It restarts nothing: Hermes rebuilds its skills index for every gateway run,
so the skill needs no gateway restart (see docs/hermes-t3code.md).

The unit runs at `Nice=15` and `CPUWeight=20`, below the voice services. The timer fires on
every five-minute mark and two minutes after boot, with `Persistent=false`, so a missed run is
never replayed. Check it:

```
systemctl --user list-timers t3-digest.timer
journalctl --user -u t3-digest.service -n 5
t3-digest --dry-run
```

`--dry-run` collects and prints counts only, and writes nothing. A normal run prints one line
of counts (environments, projects, threads, summaries) and one stderr line per unreachable
environment.

## The skill

`hermes/skills/t3-status/SKILL.md` tells Hermes to read `t3-digest.md` first, resolve the
spoken name, answer in one or two sentences, and call the live thread tools only when the
file is older than 15 minutes or the question needs detail.

## Tests

The test file in this job's `tests` folder runs the collector against fake T3 answers (an unreachable
environment, a thread with no messages, pagination, the read budget, rendering and the size
cap, file modes, the alias and hotword rules) and against a small MCP server on 127.0.0.1
(JSON and event-stream replies, sessions, a 401, a server that is gone, a full run and a later
outage). No real network. CI runs it in the `python` job; locally:

```
python3 -I hermes/jobs/t3-digest/tests/test_t3_digest.py
```

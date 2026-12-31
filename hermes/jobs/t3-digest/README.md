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
| `work-terms.json` | `{"generated_at", "terms"}`: names that mark a reply as work (see Work terms). |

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
Markdown. The list is the lines of the owner's site file, `$IRIS_SITE_WORK_TERMS` or else
`${XDG_CONFIG_HOME:-~/.config}/iris/work-terms` (plain text, one label per line, blank lines and
lines starting with `#` ignored; a missing file means no work environment, an unreadable one is
reported on stderr and counts as missing); `--work-env LABEL` (repeatable) replaces it. Each
target in `t3-aliases.json` (`aliases` and `projects`) carries the same flag as `work`. The
skill has Hermes begin a work answer with a `=> work` line; the voice relay strips that line
and routes the post to the work room, never the personal one.
`work-terms.json` (below) is the relay's backstop when that line is missing.

### Work terms

Every run writes `work-terms.json` (0600, atomically) beside the digest:

```json
{"generated_at": "2026-11-26T11:55:09Z", "terms": ["acme corp", "acmecorp", "billing api"]}
```

`terms` is sorted, each term normalised (lower case, hyphens and underscores as spaces, runs of
spaces collapsed). It holds the label of every work environment (and its spaced form from the
alias table) and the title, folder name and alias phrases of every project in one. It leaves
out:

- any phrase that also names a project, or the label, of a non-work environment (a project
  "hermes" on both sides leaves "hermes" out; the work project's other names stay);
- any term shorter than 5 characters after normalising, spaces included;
- the catch-all "No project".

A `work_terms` list in the alias files (the shipped `aliases.json` or
`~/.config/iris/t3-aliases.json`) is always added, even when the name also exists outside
work: if `billing-api` is also a project on a personal machine, a list that names it forces
"billing api" and its spoken forms. A wrong match only sends a reply to the work room, which is
the safe direction.

```json
{"work_terms": ["billing epi", "billing api"]}
```

While a work environment is not reachable (or is no longer linked), the file keeps the terms
of the previous run, so the set never shrinks on a bad run; `generated_at` is still the time
of the run. With no previous file, the last good data of the digest is used. A work
environment's label must be in the work list for any of this to apply, so a renamed work
machine needs `--work-env` updated.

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
the token (`t3code.meta.json`); `--url` or `T3_DIGEST_URL` overrides it, and with neither the
default is the local server, `http://127.0.0.1:3773/mcp`.

- Only read tools are called. Nothing in T3 is changed.
- The token is sent only to a loopback, private, tailnet or `*.ts.net` host (`--allow-remote`
  lifts that) and is never printed, logged or written anywhere. Errors name the failure, never
  a body or a header.
- A thread is read only when it changed. The thread list gives every thread's update time, status
  and item count; when all three are as in the last `t3-digest.json`, the branch and summary are
  taken from there. A running thread is always read (its latest message may still be growing), and
  so is one whose last read failed or gave no summary. The first run, and one after a deleted
  `t3-digest.json`, reads every thread.
- Linked environments are collected side by side, up to four at a time, so a slow one does not
  hold up the others.
- Thread reads are budgeted: the newest six threads per project (`--reads-per-project`), 80 per
  environment (`--max-reads`), stopping after 120 seconds (`--deadline`). A summary that was kept
  counts for its project's six but not for the 80, so an account with more threads than that is
  filled in over the next runs.

## Spoken names

The alias table is built from every project's title and folder name (the words spaced and
run together: `billing-api` is heard as "billing api"), plus the manual table.
Misheard spellings cannot be guessed, so they are added by hand:

- `aliases.json` next to this file is a small example with made-up projects, not a list for any
  real setup (`deploy/voice/install.sh t3-digest` copies it to
  `~/.local/share/iris/t3-digest/aliases.json`, and an install overwrites that copy).
- `~/.config/iris/t3-aliases.json` is where the owner keeps their own project names, aliases,
  hotwords and `work_terms`, in the same format. An install never touches it. The alias files
  that exist are merged in file order: the installed table first, then this one.

```json
{
  "projects": {"billing-api": ["billing epi", "billing ep"], "iris": ["irus"]},
  "hotwords": {"billing-api": ["Billing API"]}
}
```

`projects` keys match a project title or folder name by its letters and digits only
(`Billing-Epi` matches `billingepi`). `hotwords` lists the spoken forms worth boosting.

A phrase may belong to several projects: "billing epi" can map to both `billing-api` and
`billing-portal`, and `t3-aliases.json` lists every environment that holds either. Because a
project named `billing-api` may also exist in a non-work environment, those shared phrases are
not work terms unless `work_terms` names them (the `=> work` line covers the rest).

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
deploy/voice/install.sh --dry-run t3-digest
deploy/voice/install.sh t3-digest
deploy/voice/install.sh hermes-skills
systemctl --user enable --now t3-digest.timer
```

The `t3-digest` component (one drop-in in `deploy/voice/components/`) copies `t3-digest` to
`~/.local/bin/`, the alias table to `~/.local/share/iris/t3-digest/`, and `t3-digest.service` and
`t3-digest.timer` (from `deploy/hermes/`) to `~/.config/systemd/user/`. The `hermes-skills`
component copies the `t3-status` skill to `~/.hermes/skills/t3-status/`. The installer never
enables a unit, so the last line is yours, and it restarts nothing unless `--restart` is given
(the timer is never restarted): Hermes rebuilds its skills index for every gateway run, so the
skill needs no gateway restart (see docs/hermes-t3code.md). `deploy/hermes/install-t3-digest.sh`,
which used to do this, only prints this replacement and exits non-zero.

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
file is older than 15 minutes or the question needs detail. An answer about a work
environment begins with a `=> work` line.

## Tests

The test file in this job's `tests` folder runs the collector against fake T3 answers (an unreachable
environment, a thread with no messages, pagination, the read budget, rendering and the size
cap, file modes, the alias, hotword and work-term rules) and against a small MCP server on 127.0.0.1
(JSON and event-stream replies, sessions, a 401, a server that is gone, a full run and a later
outage). No real network. CI runs it in the `python` job; locally:

```
python3 -I hermes/jobs/t3-digest/tests/test_t3_digest.py
```

---
name: iris-background
description: Use when the user asks for something to run in the background, to look into, investigate, check why or find a fix for something, or for any job that would take more than about a minute or several tool calls (installs, deployments, downloads, benchmarks, long research). A helper does the work in its own detached run, so the turn ends at once, and the result is sent to the owner (the Hermes app by default, or its deliver target) when the helper finishes; nothing is spoken when it ends, and he asks to hear it.
---

# Background helpers

A voice turn must end quickly: the user cannot talk to Iris while a turn is running.
`delegate_task` holds the turn open until its subagent finishes: use it only for a short
subtask whose result the current answer needs. Anything longer goes to a helper.

A helper is one Hermes run, on Haiku (`claude-haiku-5-5`) unless you ask for another model.
It has about 10 minutes and 60 steps, works without asking questions, and ends done, or
stopped with how far it got. Run the script below with the `terminal` tool.

```bash
python3 ~/.hermes/skills/iris-background/bg_task.py start --title "the TTS deployment" [--model MODEL] [--provider PROVIDER] [--deliver TARGET] [--work] --goal - <<'EOF'
...the goal, any characters...
EOF
python3 ~/.hermes/skills/iris-background/bg_task.py list
python3 ~/.hermes/skills/iris-background/bg_task.py show JOB_ID [--steps N]
python3 ~/.hermes/skills/iris-background/bg_task.py cancel JOB_ID
```

## Starting one

1. Write a self-contained goal. The helper starts with no memory of this conversation, so
   include names, hosts, paths, versions, dates and what "done" means. Resolve references
   like "that task" first.
2. Give the goal on stdin with the quoted heredoc shown above (`--goal -`, `<<'EOF'`). The
   shell then leaves its text alone, so it may hold backticks, `$(...)`, `$VARS`, quotes
   and newlines; only a line that is just `EOF` ends it. Never put a goal in double quotes
   after `--goal`: the shell would expand it before the script sees it.
3. `--title` is a few words, like "the TTS deployment", with no backticks, dollar signs or quotes.
4. Pick the model. The default, `claude-haiku-5-5`, suits waiting on a T3 thread, a lookup, a
   check or a report; `--model claude-sonnet-5-5 --provider anthropic` suits work needing judgment.
   Development work (code, a repo, a build, a test, a deploy) is a T3 thread (`t3-code`), never a helper.
5. Run `start` once, in the same turn; it returns at once with a job id. Never wait, poll,
   start it twice or ask first: pick the most likely meaning and have the helper say which.
6. Reply with one plain sentence, with no "if", "but", "not sure" or question: "On it; the
   result will come to your phone." (in a Matrix thread, "... posted here."). End the turn.
7. `--deliver TARGET`: from voice or the Hermes app use `--deliver push` (the app; the Matrix
   home room is its fallback). `--deliver matrix:!room[:server][:$thread]` only when the
   request came from that Matrix room or thread (`a2a-handoff` adds it); never by voice.
   Without it the result goes to the owner target (`IRIS_OWNER_TARGET`, `push` by default).
8. Add `--work` when the job is about his work (the content that earns the `=> work` line: a
   T3 environment flagged work in the T3 digest, work mail or calendar). Its result
   is posted to the work room, never the app or the voice notes room, and nowhere with no work room. A job
   whose title, goal or answer has a work term or a `=> work` line counts too; do not rely on it.
9. A helper stops before a critical action (deleting or overwriting data, pushes, restarts,
   infrastructure or security changes, messages to people, spending) and ends with the exact
   action it would take. Relay that and ask yes or no; nothing is applied before a yes.

## While it runs

Every step (tool call, failed tool, note between tools) is logged automatically. The relay
attaches a bracketed `[Background jobs ...]` note to a request while jobs are running and
when one has just ended: running jobs with their latest step, finished jobs with their
result. Use it to answer "what's running?" or "how is it going?" without a tool call:
describe the latest step in plain words, and say if it has been quiet for a long time. For
more, run `show JOB_ID` (model, recent steps and the result). Do not read the note aloud
unprompted: a result is posted, not spoken, when a job ends; say it when he asks.

## Ending and stopping
- A **done** helper's result is sent once to its `--deliver` target, else the owner target
  (`push`, the app) as `Done: <sentence>`, then its fuller answer (capped); nothing is spoken,
  and `show` has the answer too. A missing work room or voice notes room (`IRIS_OWNER_TARGET=matrix`) goes
  to the job's `.stderr`. A dead worker's post is started by `bg_task.py deliver JOB_ID`.
- A **stopped** helper ran out of steps or time: posted as `Stopped:` with the reason, its
  partial result in `show`. Offer to continue with a new helper whose goal says what is done.
- A helper whose process disappeared is posted as `Lost:`, without a result.
- A helper cannot be given new instructions: to change direction, cancel it and start a
  new one. To stop a job, run `cancel JOB_ID` and confirm in one sentence.

## Limits and settings

At most 3 jobs run at once; `start` answers "busy" at the limit. A helper cannot ask
questions, so the goal must settle anything it would need to ask. Settings come from the
environment, and the `IRIS_BG_` ones also from `$HERMES_HOME/.env` (`~/.hermes` by default):

- `IRIS_BG_DIR`: where the job records live (`$HERMES_HOME/background`).
- `IRIS_DATA_DIR`: Iris's data directory (`~/.local/share/iris`): its `voice-notes-room` file
  names the room, its `voice-spool` takes `speak` announcements. Process environment only.
- `IRIS_BG_RESULT`: `matrix` (default) posts the result, speaks nothing; `speak` is the
  rollback, the old spoken announcement. Stored in the record by `start`.
- `IRIS_BG_MAX_RUNNING`: jobs running at once (3).
- `IRIS_BG_BUDGET_S`: a helper's time limit in seconds (600).
- `IRIS_BG_STEPS`: a helper's step limit (60).
- `IRIS_BG_MODEL`, `IRIS_BG_PROVIDER`: the helper's model when `start` gets no `--model` or
  `--provider` (`claude-haiku-5-5` on `anthropic`). The first source that names either one
  is used as it stands: a lone `--provider` does not borrow the default model. Hermes's
  `delegation` config is not read.
- `IRIS_BG_TOOLSETS`: the helper's `-t` list (`a2a,file,memory,skills,terminal,web,t3code`);
  empty means no `-t`, Hermes's default set. It names built-in toolsets and, by their
  `mcp_servers` key, the MCP servers a helper may use (`t3code` is how it waits on T3
  threads; `open-memory` is left out). Measured on 2026-10-22 with the turn running in
  the gateway, a list naming no MCP server left every server on (`-t terminal` still
  reached the t3code and open-memory tools through tool_search); Hermes's client-side
  rule says such a list spawns none, so name `t3code` in any custom list.

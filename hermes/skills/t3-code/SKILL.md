---
name: t3-code
description: Use when the user asks for coding work in a repository, a build, a test run, a code review, a refactor or a pull request. T3 Code runs a coding agent in a project checkout on this box; start a thread there, follow it and report, instead of editing code in this turn.
---

# Coding work goes to T3 Code

T3 Code runs on this box and is connected as the MCP server `t3code`; its tools are the
`t3_*` tools (listed as `mcp__t3code__t3_*`). It runs a coding agent (Claude Code) in a
project checkout, with worktrees, pull request links and a preview browser of its own. You
do not edit repository code yourself: you start a T3 thread, follow it and report.

## Steps

1. `t3_project_list`: the registered projects and their ids. The iris repository is the
   project named `iris`.
2. `t3_thread_launch` with `projectId`, a short `title`, `message` and `modelSelection`
   (see [Model per task](#model-per-task)). The message is the whole brief: the goal, what
   done looks like, how to verify it, and that the thread must finish without asking
   questions. Leave `workspaceStrategy` out for the project root;
   give `{"type": "worktree", "baseRef": "<branch>", "branch": "<new-branch>",
   "startFromOrigin": false}` for a change that must not touch the main checkout (a
   feature, a pull request). Never set `runtimeMode`: the thread runs with the mode this
   connection was approved with. For a one-off that needs no repository, set `scratch`
   to true instead of `projectId`.
3. `t3_thread_wait` with the `threadId` and `timeoutMs` up to 600000. When it reports
   `timedOut`, the thread is still working: say so, or wait again.
4. `t3_thread_read` (view `messages`): the agent's last message is the result. Report it
   in your own words and link the thread as `[title](t3-thread://v1/<threadId>)`.
5. A follow-up on the same work goes to the same thread with `t3_thread_send` (mode
   `auto`), then wait and read again. When the thread asks a question, answer it with
   `t3_pending_request_list` and `t3_pending_request_respond`.

## Model per task

Every launch names its model in `modelSelection`; the project has no default, so a launch
without one is refused. The provider instance is `claudeAgent` (`orchestrator_capabilities`
lists it with the models). Two classes, nothing else:

| Task | `modelSelection` |
|---|---|
| Coding of any size: a feature, a fix, a refactor, a script, a build or test run, docs, a pull request | `{"instanceId": "claudeAgent", "model": "claude-sonnet-5-5", "options": [{"id": "effort", "value": "medium"}]}` |
| A code review, an architecture or design question, a plan or a diff to be judged | `{"instanceId": "claudeAgent", "model": "claude-opus-5-5", "options": [{"id": "effort", "value": "high"}]}` |

There is no cheaper class for small tasks, and Opus writes no code here: a review that
finds work to do gets its own Sonnet thread. A follow-up with `t3_thread_send` keeps the
thread's model.

## By voice

A voice turn must end quickly, so never wait for a thread inside a voice turn. Launch the
thread, then start an iris-background helper (see that skill) whose goal is to wait for
the thread with `t3_thread_wait`, read its result with `t3_thread_read`, and end with a
one-sentence outcome; the helper's result is announced aloud. Then answer in one sentence
that T3 is on it. "How is the build going" is answered from `t3_thread_list` and
`t3_thread_read`.

## Rules

- One thread per task. Do not launch a second thread for the same request; send to the
  first.
- Do not stop, archive or reconfigure threads you did not start.
- The thread cannot have broader permissions than this connection; if a launch is refused
  for that reason, say so instead of retrying with another mode.

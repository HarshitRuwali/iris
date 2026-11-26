---
name: t3-code
description: Use when the user asks for coding work in a repository, a build, a test run, a code review, a refactor or a pull request, or for any task on another machine (ubuntu-dev and the other machines linked to T3, for example "check ubuntu-dev" or "how much disk is left on ubuntu-dev"). T3 Code runs a coding agent in a project checkout on this box or on a linked machine; start a thread there, follow it and report, instead of doing the work in this turn.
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
one-sentence outcome; the helper's result is posted to the voice notes room, not spoken. For a thread on a linked
machine, put the `environmentId` and the thread id in the helper's goal, so it can wait and
read on that machine. Then answer in one sentence that T3 is on it, naming the machine
("On it, on ubuntu-dev."). "How is the build going" is answered from `t3_thread_list` and
`t3_thread_read`.

## Which machine

The T3 server you are connected to runs on skullsaints, the desk box. Other machines are
linked to it, and a thread on a linked machine runs there, in that machine's checkouts.
Every `t3_*` call about such a thread (`t3_project_list`, `t3_thread_launch`,
`t3_thread_wait`, `t3_thread_read`, `t3_thread_send`, `t3_thread_list`) takes that machine's
`environmentId`; without it the call goes to skullsaints.

Direct or through T3:

- **A question or a quick look** (one or two read-only commands: disk, load, failed
  services, a log tail, reading a file in a checkout): do it yourself, with the terminal,
  `ssh ubuntu-dev` for ubuntu-dev. It answers in seconds, which a voice turn needs.
- **Real work on any machine** (a code change, a build, a test run, a deploy, a playbook
  run, an install, anything with several steps or longer than a minute): a T3 thread on
  that machine, as below.

1. `t3_environment_links` lists the linked machines: `label`, `environmentId`, `status`.
   Leave `environmentId` out for skullsaints itself.
2. Pick the machine:
   - **Named in the request** ("on ubuntu-dev", "check ubuntu-dev"): that machine, matched
     by its label.
   - **A repository named:** list projects on skullsaints and on each linked machine
     (`t3_project_list`, with the `environmentId`), matching the project title or a tracked
     folder's name. `iris` and the voice loop always run on skullsaints. Any other repository
     that exists on ubuntu-dev runs there: ubuntu-dev is the build and infrastructure machine.
   - **A machine task with no repository** (disk space, failed services, logs, a package):
     a `scratch` thread on that machine.
   - **Nothing points elsewhere:** skullsaints.
3. If the machine is not linked or its `status` is not `reachable`, say so in one sentence
   ("ubuntu-dev isn't reachable right now") and do not run the task on another machine.

What each machine is for:

| Machine | Linked as | What runs there |
|---|---|---|
| skullsaints | this server (no `environmentId`) | Iris and the voice loop, Hermes, the `iris` repository, the security practice repositories |
| ubuntu-dev | `ubuntu-dev` | Builds, containers and model training jobs; `homelab-infra` and the Ansible fleet; the vault; the model-queue proxy; Argus; most other repositories |
| ubuntu-ai | not linked | The GPU box (qwen on `llama-server`, Immich). Reach it from a ubuntu-dev thread over SSH (`ssh sp00f@100.111.142.118`) |

Put the machine in the brief: "You are on ubuntu-dev." The thread reads that machine's own
`CLAUDE.md`, so do not restate its rules; do state the result you want back, in three
short lines.

## Before acting on any machine

These hold on every machine, by voice or in chat:

- **Ask first for anything destructive:** deleting files, data, branches, containers or
  volumes; uninstalling; stopping or disabling a service; a force push; dropping a
  database; a reboot; anything that cannot be undone. Ask one yes/no question first and
  launch only after his yes. The yes must come from him: in Matrix, his account is him.
  By voice, nothing yet tells his voice from anyone else's, so a destructive request that
  arrives by voice is not run and not asked about: answer "That one needs your go-ahead in
  Matrix." and stop. Reversible work (reading, building, testing, a branch, a pull
  request, restarting a crashed service) needs no question, by voice or in Matrix.
- **Never** reboot t7920. Never stop `llama-server` on ubuntu-ai. Never restart
  `hermes-gateway`, `iris-listen`, `iris-tts` or `iris-voice-relay` from a voice turn.
- **"Update the fleet"** is the runbook "Fleet updates and the full reboot" in the vault
  (Ansible on ubuntu-dev, `homelab-infra`). It needs his go-ahead after the check run, and
  it never reboots. Launch it on ubuntu-dev in the `homelab-infra` project with that runbook
  named in the brief.
- No secrets in a brief: name the file or the command that holds one, never its value.

## Rules

- One thread per task. Do not launch a second thread for the same request; send to the
  first.
- Do not stop, archive or reconfigure threads you did not start.
- The thread cannot have broader permissions than this connection; if a launch is refused
  for that reason, say so instead of retrying with another mode.

## Work content (voice turns)

In a voice turn only (the request starts with "Voice request"), a reply that reports on a
project, thread or pull request on the `optimuslabs` environment (the T3 digest flags those
projects `work: true`) starts with a first line holding only `=> work`. The voice relay never
reads that line out and posts the session to the work room instead of the voice notes room.
Other projects get no such line. In Matrix or any other chat, never write it.

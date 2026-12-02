---
name: t3-status
description: Use when the user asks where things stand on a project or what T3 Code is doing, for example "where are we on ardia", "is the iris build complete", "what's pending on skills patrol", "what is running", "did that thread finish". Answers from a digest file refreshed every five minutes instead of walking T3 live.
---

# Project status from the T3 digest

A timer writes `~/.local/share/iris/context/t3-digest.md` every five minutes: one section per
T3 project on this box and every linked machine, newest first, with what is running, what
finished last, what failed and the open pull requests. Read that one file first. It is much
faster than calling the `t3_*` tools, which a voice turn cannot afford.

## Steps

1. Read the file (one `read_file` or `cat`). Its second line says when it was generated; compare
   with `date -u`.
2. Find the project. Each section is `## <title> @<machine>` and a `heard as:` line lists the
   spellings speech recognition may produce ("aria" and "arya" for ardia). The same table, with
   every project, is `~/.local/share/iris/context/t3-aliases.json`. A name on several machines:
   take the section with the newest activity, and say which machine. No match: say you do not
   see that project and name the closest one.
3. Answer in one or two spoken sentences: the state first ("Ardia is running, the Linux port
   is on the review step"), then the one thing that is pending or failed. No lists, links,
   ids, branch names or markdown unless asked. `done` or `idle` means the thread has finished
   its turn.
4. Go to the live thread only when the file is older than 15 minutes, or the question needs
   detail the digest lacks (what exactly failed, what a pull request check says). Use
   `t3_thread_list` and `t3_thread_read` with the machine's `environmentId` from
   `t3_environment_links`. Pull request checks are not in the digest; for a pull request on
   this box `gh pr checks <number> -R <repo>` is read-only.
5. A machine marked `UNREACHABLE` is shown with its last data and its date. Give the answer
   with that date ("ubuntu-dev is not answering; as of this morning ...").

## Work environments

An answer about a project from a section marked `WORK` (an environment with `work: true` in
the digest) must begin with a line `=> work` on its own. The voice relay strips that line
before speaking and sends the post to the work room, never the personal one. Never paste work
details into a Matrix message yourself, and never put them in memory or a note.

## Rules

- This skill only reads. It starts no thread and changes nothing in T3.
- Never read `~/.hermes/mcp-tokens` or print any token.

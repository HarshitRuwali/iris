# The T3 Code path for Iris (A0-S5)

Question: can Iris, an MCP client T3 did not spawn, open and steer T3 threads
so coding tasks appear as threads Harshit can watch?

Answer from the T3 binary (`~/.t3/runtime/versions/0.0.46-nightly.20261008.2849/t3`),
read-only probes against `http://100.88.214.113:3773`, and the official doc
the upstream guide https://github.com/pingdotgg/t3code/blob/main/docs/user/outside-agents.md (fetched 2026-10-09):
**yes, by design, over OAuth.** End-to-end not yet run (needs an approval
step that is Harshit's).

## How it works

- T3 serves MCP over HTTP at `/mcp` on its bound address (here the tailnet
  IP, port 3773). Spawned agents get a per-thread bearer token; outside
  clients get an OAuth session.
- Unauthenticated `GET /mcp` returns `401 invalid_mcp_credential` with a
  `www-authenticate` pointing at `/.well-known/oauth-protected-resource/mcp`
  (scopes `orchestration:read`, `orchestration:operate`). The authorization
  server advertises `/oauth/mcp/{register,authorize,token}`, authorization
  code with PKCE S256, dynamic client registration.
- Approval happens in a browser at `/oauth/mcp/authorize`, with a pairing
  code (`t3 auth pairing create`, or Settings, Connections) or an admin
  session. The approver picks an access level: read-only, approval-required,
  auto-accept-edits, auto, full-access. Levels above read-only add
  `orchestration:operate`. The session lasts 30 days.
- From outside a thread: `t3_project_list` and `t3_project_read` work;
  `t3_thread_launch` and `schedule_task` work when `projectId` is passed; the
  launched thread's mode is capped at the approved access level.
  `task_status`, `task_cancel`, worktree handoff and `html_render` need a
  calling thread and fail with `thread_credential_required`.
- The official doc's client flow: `claude mcp add --transport http t3 <URL>`
  then `claude mcp login t3` (`--no-browser` on a headless box). For Iris the
  client will be Hermes's MCP support (or `irisd` directly); it must do the
  OAuth code flow once and keep the session.

## Webhook tasks (the alternative)

`/api/hooks/:hookId/:token` is served by T3 itself and is reachable directly
over the tailnet. But the MCP `schedule_task` result includes the URL only
when T3 Connect is linked (relay); without it the task is created and the
path is not returned by the tool, and no other way to read it was found
(UNVERIFIED). T3 Connect is disabled here. So the webhook route is second
choice, and only if the path can be read from the UI.

## The experiment to run (A0-T3), on Harshit's go

1. From the box: `curl -s -i http://100.88.214.113:3773/mcp | head -5` expects
   `401 invalid_mcp_credential`.
2. Harshit mints a pairing code (`t3 auth pairing create`) and, in a browser on
   the tailnet, approves a client registration at **read-only** first.
3. With that session: MCP `initialize`, `tools/list`, `t3_project_list` over
   POST with the bearer. Expect 200 and the project list.
4. Re-approve at an operate level; `t3_thread_launch` with a worktree
   strategy on a scratch repo, `projectId` given. Expect the thread in the T3
   UI, and a message sent to it from the box to appear there.

Possible shortcut, UNVERIFIED and not run: `t3 auth session issue --subject
mcp-client --scope orchestration:read --scope orchestration:operate
--token-only` mints a bearer that the middleware would accept; long-lived,
no browser. Harshit's call whether a standing credential like that is
acceptable; the OAuth session with its 30-day life is the documented route.

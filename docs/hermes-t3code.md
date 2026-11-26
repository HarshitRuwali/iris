# Hermes and T3 Code

Hermes, the agent behind Iris on the box, sends coding work to T3 Code: a build, a test
run, a review, a refactor, a pull request. T3 Code runs on the same box (`t3code.service`,
bound to `100.71.146.71:3773`) and exposes its orchestration tools over MCP; Hermes connects
to that endpoint as an OAuth client and gets the `t3_*` tools (`t3_project_list`,
`t3_thread_launch`, `t3_thread_wait`, `t3_thread_read`, `t3_thread_send`, ...). This page
is the canonical walkthrough: the pieces, the sign-in, how to check it, and how to renew or
revoke it. The study that found this path is [docs/t3-path.md](t3-path.md); the voice side
is in [docs/voice-loop.md](voice-loop.md), section Hermes configuration.

Two files in this repo carry it:

- `deploy/hermes/t3-mcp-login.sh` signs Hermes in without a browser (see Sign in).
- `hermes/skills/t3-code/SKILL.md` tells Hermes when a request is coding work and how to
  run it through T3 (see The skill). `deploy/voice/install.sh` installs it to
  `~/.hermes/skills/t3-code/`.

## The pieces

**T3's MCP endpoint.** `http://100.71.146.71:3773/mcp`, Streamable HTTP. An
unauthenticated request gets `401` with a `www-authenticate` header pointing at
`/.well-known/oauth-protected-resource/mcp`. The authorization server is T3 itself, at
`/oauth/mcp/register`, `/oauth/mcp/authorize` and `/oauth/mcp/token`: authorization code
with PKCE (S256), dynamic client registration, loopback redirect URIs only, scopes
`orchestration:read` and `orchestration:operate`. A bearer token from
`t3 auth session issue` is not accepted at `/mcp`; only an OAuth session is.

**The approval.** The authorize request is approved by whoever can sign in to T3: in a
browser at `/oauth/mcp/authorize`, or by `POST /oauth/mcp/decision` with a one-time pairing
token (`t3 auth pairing create`). The approver picks an access level for the threads
Hermes starts: `read-only`, `approval-required`, `auto-accept-edits`, `auto` or
`full-access`. A thread cannot run with a broader mode than its connection was approved
with. The connection on the box was approved as `auto`. T3 keeps the session for 30 days
and lists it as `Hermes Agent | bot` in `t3 auth session list`.

**Hermes's side.** The entry in `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  t3code:
    url: http://100.71.146.71:3773/mcp
    auth: oauth
    enabled: true
```

The gateway reconciles `mcp_servers` within a minute of a config change, so the entry needs
no restart. The tokens live in `~/.hermes/mcp-tokens/` as `t3code.json`,
`t3code.client.json` and `t3code.meta.json` (mode 0600, never copied anywhere). In a run the
tools are named `mcp__t3code__<tool>`; `hermes tools list --platform api_server` lists the
server under "MCP servers".

## Sign in

The sign-in is a browser flow, and the box has no browser. The script does what the sign-in
page would, from the box, as `sp00f`, with `t3code.service` running and `hermes`, `t3`,
`python3` and `curl` on `PATH`:

```sh
deploy/hermes/t3-mcp-login.sh
```

It takes four steps (`deploy/hermes/t3-mcp-login.sh --dry-run` prints them and does nothing
else):

1. Mints a pairing token that lasts ten minutes, labelled `hermes-mcp`, with the scopes the
   access level needs (`orchestration:read` only for `read-only`, both otherwise).
2. Starts `hermes mcp login t3code --flow browser` in the background. Hermes registers
   its OAuth client, prints the authorize URL and waits on a loopback port for the
   callback.
3. Approves that authorize request through `POST /oauth/mcp/decision`: the request's query
   parameters plus `{"_tag": "pairing-code", "access": <level>, "code": <token>}`. T3
   answers with the redirect that carries the authorization code.
4. Fetches the redirect, which delivers the code to Hermes's callback. Hermes exchanges
   it for tokens, writes them and exits; the script reports the sign-in and the access.

Nothing secret is printed: the pairing token and the redirect stay in a private temporary
directory that is removed at exit, and the login's output is redacted when it is shown on
failure. If the approval is refused, the unused pairing token is revoked and the waiting
login is stopped. Flags:

- `--access LEVEL`: the access level to approve (default `auto`).
- `--server NAME`: the `mcp_servers` entry to sign in (default `t3code`). The T3 URL is read
  from that entry's `url`, without `/mcp`.
- `--t3-url URL`: the T3 server, when the entry has no `url` or another server is meant.
- `--dry-run`: print the steps, mint nothing, sign in to nothing.

`tests/hermes-t3-login-test.sh` runs the script against stubs (a fake `t3`, a fake
`hermes`, a fake T3 server) and is part of CI.

## Check it

- `hermes mcp test t3code` connects and prints the number of tools discovered. A `401` or an
  OAuth error here means the sign-in has lapsed or was revoked (see Renew).
- A Hermes run through the API server that is told to use `t3_project_list` answers with the
  registered projects (`iris` on the box). The gateway log (`~/.hermes/logs/gateway.log`)
  shows the run's tool calls.
- `t3 auth session list` shows the session `Hermes Agent | bot` with its expiry.

## Renew

The session lasts 30 days. When it lapses, or after a revocation, the gateway logs

    MCP server 't3code' failed initial authentication, parking until credentials change; re-authenticate with `hermes mcp login t3code`

and parks the server: its tools disappear from runs until the tokens change. Run
`deploy/hermes/t3-mcp-login.sh` again. If a run started afterwards still has no `t3_*`
tools, restart the gateway (`systemctl --user restart hermes-gateway`), but only when no
voice run is active: a restart kills the run, and a voice run must never do it itself
(`docs/voice-loop.md`).

## Revoke

1. `t3 auth session list`, then `t3 auth session revoke <session-id>` for the
   `Hermes Agent | bot` session. T3 refuses the next request from Hermes and the gateway
   parks the server.
2. Remove `~/.hermes/mcp-tokens/t3code.json`, `t3code.client.json` and `t3code.meta.json`
   so Hermes stops presenting the dead token.
3. To disconnect for good, set `enabled: false` on the entry (or remove it); the gateway
   drops the server on its next reconcile.

## The skill

`hermes/skills/t3-code/SKILL.md` is loaded by Hermes when a request is coding work in a
repository, a build, a test run, a review, a refactor or a pull request. It makes Hermes
start one T3 thread per task (`t3_project_list`, then `t3_thread_launch` with the whole
brief in the message; a worktree for a change that must not touch the main checkout;
`scratch` for work that needs no repository), wait for it (`t3_thread_wait`), read the
result (`t3_thread_read`) and report it with a `t3-thread://v1/<threadId>` link.
Follow-ups go to the same thread with `t3_thread_send`; a question from the thread is
answered through `t3_pending_request_list` and `t3_pending_request_respond`.

By voice the turn must end quickly, so the skill tells Hermes to launch the thread, hand the
waiting to an `iris-background` helper that announces the outcome, and answer in one
sentence. The thread runs with the mode the connection was approved with; the skill never
sets `runtimeMode`.

Hermes rebuilds its skills index for every gateway run and tells the model about a skill
that appeared after a conversation's prompt was built, so installing the skill needs no
gateway restart; `hermes skills list` shows it as `t3-code`, source `local`.

## Status questions

"Where are we on <project>" is not coding work and is not answered through the tools above:
`hermes/skills/t3-status/SKILL.md` makes Hermes read `~/.local/share/iris/context/t3-digest.md`,
which `hermes/jobs/t3-digest/` refreshes every five minutes from this same MCP endpoint and
sign-in. Setup, the files it writes and its limits are in
[../hermes/jobs/t3-digest/README.md](../hermes/jobs/t3-digest/README.md).

## Limits

- The approval needs a pairing token or a T3 sign-in, so the script runs where `t3` is
  signed in: the box.
- Hermes's callback listens on `127.0.0.1`, and T3 allows loopback redirects only, so the
  login and the script run on the same host as Hermes.
- Nothing in this repo writes `~/.hermes/config.yaml`; the `mcp_servers.t3code` entry is set
  by hand, like the rest of the Hermes configuration.

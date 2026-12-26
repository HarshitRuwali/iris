# iris-app

Iris on the owner's phone: a Home Screen web page with one chat, a card for everything that
waits for the owner's approval, and notifications. Python 3 standard library and the `openssl`
command only.

It listens on `127.0.0.1:8664` and is published inside the tailnet by `tailscale serve`, on a
port of its own (its own web origin). It is a client of the runs API of Iris's agent
([iris-claude-runs](../iris-claude-runs/README.md)) and keeps what the page shows in SQLite, so
a restart of either side loses no message and no card.

## Set up

`deploy/app/install.sh` copies the program, its launcher and its unit; it enables, starts and
publishes nothing. After an update, `--restart` restarts the running service. It prints the steps that follow:

1. `iris-app --check` says `ok` when the agent answers. The agent needs `IRIS_RUNS_PLANS=1`, or
   it refuses changes instead of asking.
2. `systemctl --user enable --now iris-app`
3. `tailscale serve --bg --https=8443 http://127.0.0.1:8664`. Never `tailscale funnel`.
4. On the phone, with Tailscale on, open `https://<machine>.<tailnet>.ts.net:8443`, choose
   Share, then Add to Home Screen, and open Iris from there. iOS gives notifications only to a
   page opened from the Home Screen (iOS 16.4 or later).
5. `iris-app --pair` prints a code; type it into the page, then press Turn on notifications.

| Command | Does |
|---|---|
| `iris-app` | Serves (what the unit runs). |
| `iris-app --check` | Checks the settings, `openssl` and that the agent answers. |
| `iris-app --pair` | Prints a code that pairs one phone, once, within ten minutes. |
| `iris-app --devices` | Lists the paired phones and whether they ring. |
| `iris-app --revoke NAME` | Removes a phone; its next request is refused. |
| `iris-app --post` | Shows the text on stdin in the app, without ringing. |

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_APP_PORT` | `8664` | The port on 127.0.0.1. |
| `IRIS_APP_DIR` | `~/.local/share/iris/app` | The database and the push key (mode 0700). Set it for the agent too: it hides this folder from the commands it runs. |
| `IRIS_APP_AGENT_URL` | `http://127.0.0.1:8644` | The agent's runs API. |
| `IRIS_APP_AGENT_TOKEN_FILE` | `~/.config/iris/claude-runs.env` | The file with the agent's token. |
| `IRIS_APP_PUSH_CONTACT` | `mailto:push@example.com` | The contact address push services ask for. The default is nobody's. |

## What the page does

- **Chat.** One conversation until New chat. A reply shows what Iris is doing while she works and
  has a Stop button. A message that was sent twice (a bad connection) starts one job. When an answer
  of the agent is lost, the app looks for the job, and says so when it cannot be sure.
- **Approvals.** Every question of the agent becomes a card, whoever's job it is: the phone's, the
  desk's or another agent's. It shows all the commands, with characters that would not show written
  out. Yes is a press held with one finger, possible once the end of the commands has been on the
  screen; no is a tap. A yes
  covers exactly the commands on the card, once; an answered or lapsed card cannot be answered.
- **Notifications.** The phone rings when an approval is asked, once more ten minutes before a
  long one lapses, and when a job from the phone that took over two minutes is done.
- **Quick.** The agent tells the app when something waits, so a card is there at once and nothing
  is asked for in vain. The page opens from the phone's own copy; a new version replaces it by
  itself.
- **Off the tailnet** the page still opens and says that the box cannot be reached. A yes is
  never kept for later: it goes out now or not at all.

## What protects it

- The bind to 127.0.0.1 and `tailscale serve`: nothing outside the tailnet reaches it. Serve adds
  the login of who asks; a request without one is refused.
- A paired device. Its token is a cookie that scripts and other sites cannot use
  (`HttpOnly`, `Secure`, `SameSite=Strict`). Browsers do send it to other ports of the same host,
  so what is published there must be trusted. It works only for the login that paired it, and is stored as a hash.
  A code is void after five wrong tries.
- A process on the box can reach the port and invent the login, but has no token. The agent hides
  this folder and its own token from the commands it runs, so a command cannot approve itself.
  Another program of the same user is not kept out.
- A push has no text. The push service (Apple's for an iPhone) learns that something happened,
  and when; the phone asks for the words over the tailnet. Only the browsers' own push services
  are accepted as a destination.

## API

Every request needs a paired device (the cookie, or `Authorization: Bearer <token>`), but for
`/v1/pair`. Bodies are JSON objects; a request with an `Origin` must come from the page.

| Request | Body | Reply |
|---|---|---|
| `POST /v1/pair` | `{"code", "name"}` | `{"device"}` and the cookie; 403 for a wrong or old code, 409 for a name that is taken |
| `GET /v1/me` | | `{"device", "push_key", "push", "push_ok", "agent_up"}` |
| `GET /v1/feed?after=N&wait=S` | | `{"seq", "items", "agent_up"}`: the items changed after `N` (0: the newest 200), waiting up to `S` (25 at most) seconds for one |
| `POST /v1/messages` | `{"client_id", "text", "new_chat"}` | 202 and the message; the same `client_id` never starts a second job |
| `POST /v1/approvals/<request_id>` | `{"choice": "once"}` or `"deny"` | `{"state"}`; 409 with the `state` when it is no longer open; 502 when the agent did not confirm it (the card then shows whether it still waits) |
| `POST /v1/runs/<run_id>/stop` | `{}` | `{}`; 404 for a job that is not the app's |
| `PUT /v1/push`, `DELETE /v1/push` | `{"endpoint"}`, `{}` | `{"push"}` |
| `POST /v1/push/test` | `{}` | 202; the phones ring |
| `GET /v1/notice` | | `{"title", "tag", "waiting"}`: what the last ring was about, and how many approvals wait |

An item has `id`, `seq`, `at`, `kind` and:

| `kind` | Fields |
|---|---|
| `me` | `text`, `session`, `state` (`sending`, `sent`, `failed`), `error` |
| `iris` | `text`, `doing`, `run_id`, `session`, `state` (`running`, `done`, `failed`, `stopped`), `error` |
| `approval` | `request_id`, `run_id`, `from`, `summary`, `commands`, `expires_at`, `state` (`pending`, `answering`, `approved`, `denied`, `closed`, `unsure`), `choice` |
| `note` | `text` |

## Files and tests

`store.py` is the feed and the devices, `hub.py` joins it to the agent (`agent.py`), `push.py`
rings, `server.py` is the HTTP side, `page/` is the page.

    python3 -I services/iris-app/tests/test_app.py

`tests/app-agent-contract-test.py` in the repository's own tests runs the app against the real
agent.

## Not there

Voice (the phone's own dictation works in the text field), pictures and files, Grafana alerts,
and more than one conversation at a time.

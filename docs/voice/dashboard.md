# Dashboard

`iris-dashboard` (`services/iris-dashboard/iris_dashboard.py` and the `iris_dash_*.py` modules
beside it, stdlib only) is the owner's web page for the loop: status and stats to look at, a
few controls to press, from a phone or a laptop on the tailnet. It runs as the user unit
`iris-dashboard.service` and listens on `127.0.0.1:8660`, nothing else. Its own README is
`services/iris-dashboard/README.md`.

## Access and what protects it

- **Boundary.** The bind to 127.0.0.1 plus `tailscale serve` is the boundary. Serve adds the
  `Tailscale-User-Login` header to every request it proxies and replaces any value a client
  sent; the dashboard answers only when that header names the owner in
  `~/.config/iris/dashboard.json` (mode 0600, refused otherwise), and every other request,
  with no header or another login, is 403 before any route is looked at. A process on the box
  can connect to port 8660 directly and send any header it likes, so anything that runs as a
  local user is inside the boundary; nothing outside the box reaches the port.
- **Controls** are `POST` with `Content-Type: application/json` and an `Origin` (or, failing
  that, a `Referer`) equal to the serve URL in the config. A look-alike host, `null` or a missing
  header is 403.
- **Never shown:** environment, `~/.hermes/.env`, `~/.config/iris/*`, key files. The tools it
  runs get a small environment (`PATH`, `HOME`, the runtime directory), not the unit's own.
  Log lines pass through a redactor for bearer tokens, JWTs, vendor key prefixes, `key=value`
  pairs whose key names a secret, hex digests and long mixed-case strings.
- **Transcripts are private.** The Logs tab sends a line that holds speech (`text=`, `command=`,
  `msg=` and similar, and Hermes gateway message lines) with the words replaced by a block. The
  words stay on the server until the owner presses `reveal` on that one line, which is a `POST`
  and is itself logged. The filter box matches the masked text only. Stats are counts and
  numbers; no transcript is read for them.

## Install (once)

`deploy/voice/install.sh dashboard` installs the program, its modules and the unit and never
enables or restarts them, so the live relay and listener are not touched. Then:

1. `iris-dashboard --init` writes `~/.config/iris/dashboard.json` from `tailscale status
   --json`: the login of the user who owns this node and its HTTPS name. It refuses a node
   with no owning user and an existing file (`--force` replaces it). `iris-dashboard --check`
   reads the file and prints the address.
2. `systemctl --user enable --now iris-dashboard`
3. `tailscale serve --bg --set-path /dash http://127.0.0.1:8660` adds the path to the HTTPS
   serve of this machine; other paths (`/`, `/iris`) are not touched. Check with
   `tailscale serve status`. The page is then at `https://<machine>.<tailnet>.ts.net/dash`.
   The dashboard accepts the path with or without the `/dash` prefix and its page uses
   relative URLs, so it does not matter whether serve strips the mount point.

To take it down: `systemctl --user disable --now iris-dashboard`, and remove the path by
running the same `tailscale serve` command with `off` appended (the form recent releases
document; check with `tailscale serve status` afterwards). Never `tailscale serve reset`: it
clears every path, T3 Code's included.

## The tabs

- **Overview** (refreshes every 10 s while visible): the state of the `iris*`, `hermes*`,
  `soloist*`, `cua*` and `t3-*` user services and timers (`systemctl --user list-units`, one
  `show` for the times; a failed unit is red, a one-shot that is not running is "idle");
  presence (`~/.local/share/iris/presence.json`, "not installed" when absent; only the fields
  `state`, `reason`, `since`, `checked`, `last_voice` and `last_seen_lan` are shown); the lamp
  (`iris-lamp status`); now playing (`soloist ctl now --json`); the microphone (the listener's
  last `MIC SILENT` or `MIC OK` line in 24 h; the durable `.mic-state` in the spool says the same, with the time since); the speech model (the directory name in the
  running `iris-listen`'s own arguments); the speech corpus today (clip count and seconds from
  `~/.local/share/iris/corpus/index.jsonl`, and whether it is paused).
- **Stats**, 24 hours (hourly) or 7 days (daily), from the journals of `iris-listen`,
  `iris-voice-relay`, `iris-lamp` and `iris-dashboard`, read once per 60 s:

  | Figure | Line it comes from |
  |---|---|
  | wakes, name and weak | the listener's `SHADOW name wake` and `SHADOW weak wake` (`KWS_MODE` `shadow` or `enforce`); `WAKE` lines not matched by one of those are "other" |
  | sessions answered, by path | the relay's `latency:` line, `path=` (`local`, `fast`, `lookup`, `hermes`) |
  | dropped | `ignored as background audio` and `heard session dropped` |
  | latency P50 and P95 | `first_audio=` of the `latency:` lines, per path (linear interpolation, `-` skipped) |
  | local intents | `local <name> (<n> ms)` |
  | ASR retries | listener lines with `retry=1` or more |
  | Hermes runs and failures | `run <id> (<n> in parallel)` and `event run.failed` |
  | fast tier | `fast: keepalive failed` and `fast: off for` |
  | lamp | reconnects, drops and failed connects from the `iris-lamp` journal; commands sent from this dashboard |
  | corpus | clips and seconds per bucket from `index.jsonl` |

  The lamp daemon does not log the commands it receives, so commands given by voice or from a
  shell are not counted; only the ones sent from this dashboard are.
  Charts are inline SVG with a legend, hover titles and a table view; a series keeps its colour
  in every chart.
- **Logs**: the last 200 lines of `iris-listen`, `iris-voice-relay`, `iris-tts`, `iris-lamp`,
  `iris-corpus`, `soloist`, `hermes-gateway` or `iris-dashboard`, newest first, with the
  masking above.
- **Controls**: each runs one existing command, shows its output and is recorded in the
  dashboard's journal (`journalctl --user -u iris-dashboard`) and in the Recent actions list.

  | Control | Command |
  |---|---|
  | lamp on, off | `iris-lamp on`, `iris-lamp off` |
  | lamp look, party mode | `iris-lamp preset <name>`, `iris-lamp party <name>` (`off` ends a mode); the names are read from `iris-lamp list` |
  | lamp music mode | `iris-lamp music [0-100]` |
  | lamp brightness | `iris-lamp brightness <0-100 or up or down>` |
  | music | `soloist ctl play`, `pause`, `next`, `prev`, `volume <0-100>` |
  | presence (only when `iris-presence` is installed) | `iris-presence away`, `home` or `auto` |
  | speech corpus | creates or removes the pause file (`CORPUS_PAUSE_FILE`, default `~/.config/iris/corpus-paused`) |
  | restart the lamp service | `systemctl --user restart iris-lamp.service` |

  Every argument must match an allowlist (a name from `iris-lamp list`, a whole number in
  range, a fixed verb); anything else is 400 and nothing runs. There is no restart button for
  `iris-listen`, `iris-voice-relay` or `hermes-gateway`, because a restart cuts the voice loop;
  the tab shows the command to run from a shell instead.

## Limits

The first Stats load after a cold start reads seven days of journal and can take a few
seconds. The unit's resource limits (`Nice`, `CPUWeight`, `MemoryMax`) keep it behind the
voice loop. Voice, shell and dashboard lamp commands all share one Bluetooth link, so a
control can wait while the lamp reconnects (30 s limit).
`python3 -I services/iris-dashboard/tests/test_dashboard.py` runs the tests against fake
`systemctl`, `journalctl`, `iris-lamp` and `soloist`.

---
name: iris-setup-dashboard
description: Sets up the Iris web dashboard (status, stats, logs and a few controls for the voice loop), reachable only from the person's own devices on their tailnet through `tailscale serve`. Use when the person wants a page on their phone or laptop to see and control Iris, or as one optional part of setting the whole project up.
---
# Set up the web dashboard

`iris-dashboard` is a small web page for the voice loop, served by the user unit `iris-dashboard.service` on `127.0.0.1:8660`. It shows the state of the Iris, Hermes, Soloist, Cua and T3 user services, presence, the lamp, now playing, the microphone, the speech model and the speech corpus; hourly and daily stats from the journals; the last 200 log lines of eight services (speech in them is hidden until the person presses `reveal`); and a few controls (lamp, music, presence, the corpus pause, a lamp-service restart). When it is done the person opens `https://<this machine's tailnet name>/dash` from a device on their own tailnet. It is optional. It needs a machine on a tailnet whose node is owned by a user (not a tagged node), and the services it shows (`iris-setup-voice` and the others) installed; the parts that are not installed show as "not installed" or are empty.

Follow the ground rules in `skills/iris-setup/RULES.md`.

In commands below, `<checkout>` is the directory of this repository's checkout (the one that holds `deploy/voice/install.sh`); `<name>`-style words in angle brackets are values to fill in.

It must not be exposed to the public internet. The documented access model (`docs/voice/dashboard.md`, "Access and what protects it") is: the server binds `127.0.0.1` only, `tailscale serve` proxies it inside the tailnet and adds a `Tailscale-User-Login` header, and the dashboard answers only when that header names the owner in `~/.config/iris/dashboard.json`; every other request is 403. Never use `tailscale funnel` for it, and never bind it to another address. A process running as any local user on the machine is inside the boundary (it can send any header to port 8660 itself); the dashboard assumes the machine's users are trusted.

## Ask the person

1. Whether they use Tailscale and want the dashboard. Without a tailnet, skip this part (the repo documents no other way to reach it). If they want it: that it is for their own devices on their tailnet only.
2. Only if `iris-dashboard --init` fails with `this node has no owning user in tailscale status; write the config by hand` (a tagged node, or no login): the Tailscale login of the person who should be let in (an email-like name, example `owner@example.org`) and this machine's tailnet name (example `deskbox.example.ts.net`, from `tailscale status`). Neither is secret. Both go into `~/.config/iris/dashboard.json`, mode 0600.
3. Their yes to the root command in "Needs root" if the `tailscale serve` command is refused without it.

## Needs root

Normally nothing: the program, the unit and the config are under the person's home. The one thing that can need root is publishing the page with `tailscale serve`. Try it as the person first (step 4). If Tailscale refuses it with a permission error that mentions `sudo` or the operator, list this to the person and run it only after their yes:
```bash
sudo tailscale serve --bg --set-path /dash http://127.0.0.1:8660
```
Alternatively, the person may let their own user manage Tailscale once, with `sudo tailscale set --operator="$USER"` (a standard Tailscale setting, not something this repo documents; it changes who may control Tailscale on this machine, so ask for a yes before doing it). The repo's docs do not say which of the two is needed; the first owner's setup needed `sudo` for the serve step.
Tailscale's HTTPS certificates must be enabled for the tailnet for `tailscale serve` to publish an HTTPS page; that is a setting in the person's Tailscale admin console and the repo does not document it (unverified: the serve command is expected to say so if it is off).

## Check first

```bash
cd <checkout>
deploy/voice/install.sh --check dashboard; echo "exit $?"
```
`same` for every file and exit 0 means the program and the unit are installed and current; `missing` or `differs` means step 1.

```bash
ls -l ~/.config/iris/dashboard.json
systemctl --user is-enabled iris-dashboard.service; systemctl --user is-active iris-dashboard.service
ss -ltn 'sport = :8660'
tailscale serve status
```
- The config must be `-rw-------`. If it exists, step 2 is done (do not overwrite it).
- `enabled` and `active` mean step 3 is done. `ss` shows the listener on `127.0.0.1:8660` and nothing else.
- `tailscale serve status` lists the published paths: a line `|-- /dash proxy http://127.0.0.1:8660` under a URL marked `(tailnet only)` means step 4 is done. A URL marked with Funnel on is wrong: see "When it goes wrong". Other paths in the list belong to other things (for example `/` for T3 Code, `/iris` for the phone endpoint); leave them alone.
- `tailscale status` showing the machine logged in (and, if it prints health warnings, what they are) is the precondition for steps 2 and 4.

## Steps

1. Install the program, its modules and the unit. Nothing is enabled or restarted.
   ```bash
   cd <checkout>
   deploy/voice/install.sh --dry-run dashboard
   deploy/voice/install.sh dashboard
   ```
   The dry run writes nothing: it prints `+ install ...` (or `unchanged`) for `~/.local/bin/iris-dashboard` (mode 0755), the `iris_dash_*.py` modules beside it in `~/.local/bin/` (`iris_dash_charts.py`, `iris_dash_controls.py`, `iris_dash_core.py`, `iris_dash_logs.py`, `iris_dash_page.py`, `iris_dash_stats.py`, `iris_dash_status.py`) and `~/.config/systemd/user/iris-dashboard.service`, then `+ systemctl --user daemon-reload` when the unit would change. The real run does the same. A real run needs a clean checkout of `master` (rules). Good result: exit 0 and `deploy/voice/install.sh --check dashboard` says `same`.

2. Write the config. It holds the one login that is let in and the page's address.
   ```bash
   iris-dashboard --init
   iris-dashboard --check
   ```
   `--init` reads `tailscale status --json` and writes `~/.config/iris/dashboard.json` (mode 0600; created with `O_EXCL`, so it refuses to overwrite: `... exists; --force replaces it`; do not use `--force` without the person's yes). It prints `wrote <path>`. `--check` prints `would serve http://127.0.0.1:8660 for <login> at https://<tailnet name>`; read that line to the person and confirm the login is theirs. The program refuses a config readable by group or others (`must be mode 0600`).
   If `--init` fails with `this node has no owning user in tailscale status; write the config by hand`, write it yourself with the two facts from "Ask the person", without echoing it back beyond the `--check` line:
   ```bash
   umask 077
   install -d -m 0700 ~/.config/iris
   [ -e ~/.config/iris/dashboard.json ] || printf '{\n  "owner_login": "%s",\n  "origin": "https://%s",\n  "port": 8660\n}\n' '<login>' '<tailnet name>' > ~/.config/iris/dashboard.json
   chmod 600 ~/.config/iris/dashboard.json
   iris-dashboard --check
   ```
   Format from the code: `owner_login` a non-empty string, `origin` of the form `https://host` (letters, digits, dots and dashes, optional `:port`), `port` an integer from 1024 to 65535 (default 8660; if it is changed, the `tailscale serve` target in step 4 must use the same port).

3. Start it.
   ```bash
   systemctl --user enable --now iris-dashboard.service
   sleep 2
   systemctl --user is-active iris-dashboard.service
   journalctl --user -u iris-dashboard.service -n 5 --no-pager
   ```
   Good result: `active` and a line `iris-dashboard up on 127.0.0.1:8660, owner <login>, origin https://<tailnet name>`. The unit has `Nice=10`, `CPUWeight=20`, `IOWeight=20`, `MemoryMax=256M`, so it stays behind the voice loop. It refuses to start without a valid config (`iris-dashboard: <reason>`, exit 2, and the unit restarts every 10 s until the config is right).

4. Publish it inside the tailnet at the path `/dash`:
   ```bash
   tailscale serve --bg --set-path /dash http://127.0.0.1:8660
   tailscale serve status
   ```
   The command adds the path to the machine's HTTPS serve; other paths are untouched. If it is refused for permission, see "Needs root". Good result: `tailscale serve status` lists `|-- /dash proxy http://127.0.0.1:8660` under an address marked `(tailnet only)`. The page is at `https://<machine>.<tailnet>.ts.net/dash` (the machine's own name is in the first line of the status output; give it to the person, it is theirs). The dashboard accepts the path with or without the `/dash` prefix, so it does not matter whether serve strips the mount point.
   Never run `tailscale serve reset`: it clears every path, including other services' (T3 Code's, the phone endpoint's).

## Verify

```bash
cd <checkout>
deploy/voice/install.sh --check dashboard; echo "exit $?"
systemctl --user is-active iris-dashboard.service
ss -ltn 'sport = :8660'
curl -s -o /dev/null -w '%{http_code}\n' -m 5 http://127.0.0.1:8660/
tailscale serve status
```
- `--check` exits 0 and the unit is `active`.
- `ss` shows only `127.0.0.1:8660` (never `0.0.0.0` or `*`).
- The `curl` with no login header must print `403` (the dashboard refuses anyone without the owner's header; its body is `{"error":"forbidden"}`). A `200` here means the boundary is not working: stop and report it.
- `tailscale serve status` shows `/dash` and `(tailnet only)`, and no Funnel marker.
- The owner is let in. Test it locally with the header the proxy would add, without printing the login (it is read from the config in Python, the status code is all that is printed):
  ```bash
  python3 -c 'import json,os,urllib.request as u; c=json.load(open(os.path.expanduser("~/.config/iris/dashboard.json"))); r=u.urlopen(u.Request("http://127.0.0.1:%d/api/overview"%c.get("port",8660),headers={"Tailscale-User-Login":c["owner_login"]}),timeout=15); print(r.status)'
  ```
  Good result: `200`. This is a read-only GET; the controls are `POST` only and are not exercised.
- From the person's phone or laptop on their tailnet, `https://<machine>.<tailnet>.ts.net/dash` shows the page. You cannot do this yourself from the machine; ask the person to open it and say what they see (the first Stats load after a cold start reads seven days of journal and can take a few seconds).

Done means: unit active, loopback-only, 403 without the header, 200 with it, published at `/dash` inside the tailnet only, and the person has opened it (or you have said that you could not check that).

## Tell the person

- The address to open, from their own devices on the tailnet: `https://<machine>.<tailnet>.ts.net/dash`, and that only the login in `~/.config/iris/dashboard.json` is let in; everyone else gets 403.
- What the four tabs are: Overview (refreshes every 10 s while visible), Stats (24 hours or 7 days), Logs (speech hidden until they press `reveal` on one line, and the press is logged), Controls (each runs one existing command and is recorded in the dashboard's journal). There is no restart button for the listener, the relay or the Hermes gateway on purpose; the tab shows the command to run from a shell.
- That it is tailnet-only and must stay that way (never `tailscale funnel`).
- How to take it down: `systemctl --user disable --now iris-dashboard`, and remove the path with the same `tailscale serve` command with `off` appended (`tailscale serve --bg --set-path /dash http://127.0.0.1:8660 off`, the form `docs/voice/dashboard.md` describes; check `tailscale serve status` afterwards). The removal was not run while this skill was written.
- What shows as empty or "not installed" because that part is not set up on this machine.

## When it goes wrong

- `iris-dashboard: <path> must be mode 0600 (it is ....)`: `chmod 600 ~/.config/iris/dashboard.json`.
- `iris-dashboard: ... owner_login must be a non-empty string`, `origin must look like https://host.tailnet.ts.net`, or `port must be an integer from 1024 to 65535`: fix that key in the config.
- `iris-dashboard: this node has no owning user in tailscale status; write the config by hand`: the node is tagged or has no login. Use the manual config in step 2.
- `iris-dashboard: tailscale status failed: ...` (`tailscale status failed: tailscale is not installed` when the command is missing): Tailscale is not installed, not running or not logged in. `tailscale status` shows why. Installing Tailscale is the person's own network setup and needs root: ask the person; this repo does not cover it.
- `... exists; --force replaces it`: the config is already there; keep it unless the person says otherwise.
- 403 for the person in the browser: the login Tailscale sends is not the one in the config (the `iris-dashboard` journal line names the refusal: `no login header` or `login <name>`). `no login header` means the request did not come through `tailscale serve` (for example a direct `http://` request). A different login means the config's `owner_login` is not the user signed in on that device.
- A control fails with 403 (body `{"error":"forbidden"}`) and the dashboard's journal says `denied 403: cross-origin POST`: the page was opened at an address other than the config's `origin` (a POST must carry an `Origin` or `Referer` equal to it). Open the page at the `origin` address.
- `tailscale serve status` shows a Funnel marker or a public address: remove the path (`... off` form) at once and tell the person; the dashboard is meant for the tailnet only.
- `tailscale serve` is refused for permission: see "Needs root". Never use `tailscale serve reset`.
- The page loads but a panel says "not installed" or is empty: the part it reads (presence, lamp, Soloist, the corpus) is not installed here, which is fine.
- The unit restarts every 10 s: the config is missing or invalid (`journalctl --user -u iris-dashboard.service -n 20 --no-pager` prints the reason), or port 8660 is taken.
- The port in the config is changed but the page is unreachable: `tailscale serve` still points at 8660; re-run step 4 with the new port.

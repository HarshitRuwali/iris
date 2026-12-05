---
name: iris-setup-t3
description: Connects Hermes to T3 Code so Iris can send coding work to it, keeps that connection and any linked machines renewed, and sets up the project status digest. Use when the person already runs T3 Code and wants "where are we on <project>" and "run this in T3" to work.
---
# Set up coding work through T3 Code

T3 Code is a program that runs coding agents in project checkouts, with worktrees and pull
request links (`docs/hermes-t3code.md`). It exposes its orchestration tools over MCP at
`<T3 address>/mcp`; Hermes signs in to that endpoint as an OAuth client and gets the `t3_*`
tools. When this part is done: the Hermes skill `t3-code` starts a T3 thread for coding work and
reports back; the skill `t3-status` answers "where are we on <project>" from a digest file that
a timer refreshes every five minutes; and a daily timer renews the 30 day sign-in (and the links
to other machines, if any) before it lapses. **The person must already run T3 Code** (this repo
does not install it and ships no unit for it): if they do not, skip this part and say so.
It runs after the core and needs from it: Hermes installed and its gateway running, and the
Hermes skills `t3-code` and `t3-status` (both copied by `iris-setup-hermes` step 7). This
skill writes no line of `~/.config/iris/env` (owned by `iris-setup-site`); it owns the T3 files
under `~/.config/iris/` (`t3-links`, `t3-aliases.json`, `machines.md`). For failure notices,
`iris-matrix-send` and a Matrix home room (`iris-setup-hermes`, `iris-setup-matrix`) are
useful but not required.

Follow the ground rules in `skills/iris-setup/RULES.md`.

## Ask the person

Collect all of this in one round.

1. **Do they run T3 Code, and at what address?** The URL where its server listens, for example
   `http://127.0.0.1:3773` (the default the scripts assume) or a tailnet address such as
   `http://100.64.0.1:3773`. The MCP endpoint is that address plus `/mcp`. Stored in
   `~/.hermes/config.yaml` (step 2). If T3 is not running, they start it; the repo does not
   say how, apart from `t3code.service`, which it names but does not ship.
2. **The access level for threads Hermes starts:** one of `read-only`, `approval-required`,
   `auto-accept-edits`, `auto`, `full-access` (from `docs/hermes-t3code.md`). A thread cannot
   run with a broader mode than the connection was approved with. The documented setup uses
   `auto`, which is also the script's default. Note for the person: the daily renewal always
   signs in again with `auto` (the renewal program calls `t3-mcp-login` with no arguments), so
   a different level lasts only until the first renewal (see "When it goes wrong").
3. **Other machines to link (optional).** For each: the HTTPS (Tailscale Serve) address of its
   T3, for example `https://devbox.example.ts.net`, the ssh host name that reaches it with a key
   and no prompt, and optionally an access level (default `full-access`). T3 refuses plain
   `http://` addresses for a link. The linked machine must have `~/.local/bin/t3` (the renewal
   runs `~/.local/bin/t3 pair` there over ssh). Stored in `~/.config/iris/t3-links`.
4. **Their project names as speech recognition writes them** (optional): project names that
   are often misheard ("billing epi" for `billing-api`), and, only when they keep work apart
   (asked in `iris-setup-matrix`), which T3 environments are for work. Stored in
   `~/.config/iris/t3-aliases.json` and, for work environment labels, added to
   `~/.config/iris/work-terms` (the file `iris-setup-site` creates).
5. **What each machine is for** (optional): one or two sentences per machine, and anything that
   must never be done on one. Stored in `~/.config/iris/machines.md`.
6. **Whether T3 has the provider and models the `t3-code` skill names.** The skill launches
   threads with provider instance `claudeAgent` and the models `claude-sonnet-5-5` (coding) and
   `claude-opus-5-5` (reviews), and refuses a launch without a `modelSelection`. Ask which
   providers their T3 has (`orchestrator_capabilities` in T3 lists them) and whether they want
   the skill's model table changed (see "When it goes wrong").

## Needs root

Nothing. Everything goes under `~/.local`, `~/.config`, `~/.hermes`. The timers only fire while
the person is logged in unless lingering is on; `iris-setup-machine` owns that step (its step
3). Check it with `loginctl show-user "$(id -un)" -p Linger --value` and report `no`.

## Check first

None of these prints a secret. Do not read `~/.hermes/mcp-tokens/` files (the `t3-status`
skill forbids it too); only list them.

```
command -v t3 hermes t3-mcp-login t3-links-renew t3-digest
hermes mcp list
ls -l ~/.hermes/mcp-tokens/
ls -l ~/.config/iris/
systemctl --user is-enabled t3-links-renew.timer t3-digest.timer
systemctl --user list-timers 't3-*' --all
ls -l ~/.local/share/iris/context/
ls -d ~/.hermes/skills/t3-code ~/.hermes/skills/t3-status
```

- `command -v` shows which commands exist: `t3` and `hermes` must (step 1). `t3-mcp-login`,
  `t3-links-renew` and `t3-digest` appear after step 3.
- `hermes mcp list` shows whether a `t3code` server is configured (step 2) and its state.
- `t3code.json`, `t3code.client.json`, `t3code.meta.json` in `~/.hermes/mcp-tokens/` mean a
  sign-in was done; `hermes mcp test t3code` (step 5) says whether it still works.
- `is-enabled` printing `enabled` means that timer is done.
- `t3-digest.md` in `~/.local/share/iris/context/` that is less than ten minutes old means the
  digest works.
- Both skill directories present: step 3 is done.
- Anything already working: skip it and say so.

## Steps

1. **Confirm `t3`, `hermes` and a running T3 server.**

   ```
   t3 --version
   hermes --version
   curl -s -i --max-time 5 http://127.0.0.1:3773/mcp | head -5
   ```

   Use the person's address in the URL. Good: `t3` and `hermes` print versions, and the curl
   prints `401` with `invalid_mcp_credential` and a `www-authenticate` header pointing at
   `/.well-known/oauth-protected-resource/mcp` (`docs/t3-path.md`). Nothing back: T3 is not
   running or the address is wrong. Do not go on until it answers.

2. **Add the MCP server entry to Hermes's configuration.** Nothing in this repo writes it
   (`docs/hermes-t3code.md`, "Limits"). Keep a copy first, then add this block under
   `mcp_servers:` in `~/.hermes/config.yaml` (create the `mcp_servers:` key if it is absent; if
   a `t3code` entry exists, compare and ask before changing it). Use the person's address:

   ```
   cp -p ~/.hermes/config.yaml ~/.hermes/config.yaml.bak-pre-t3
   ```

   ```yaml
   mcp_servers:
     t3code:
       url: http://127.0.0.1:3773/mcp
       auth: oauth
       enabled: true
   ```

   The gateway reconciles `mcp_servers` within a minute of a config change; no restart is
   needed. The script in step 4 reads the URL from the entry named by `--server` (default
   `t3code`) by looking for a `url:` line after a line that is exactly `  t3code:` (two
   spaces), so keep that indentation. `hermes mcp add --help` shows an `add` subcommand with
   `--url` and `--auth oauth`, but the repo does not use it and whether it starts a login on
   its own is unverified here; the file edit is the documented way. Check:

   ```
   hermes mcp list
   ```

   Good: `t3code` is listed.

3. **Install the commands, units and alias table** (copies files, enables nothing):

   ```
   deploy/voice/install.sh --dry-run t3 t3-digest
   deploy/voice/install.sh t3 t3-digest
   ls -d ~/.hermes/skills/t3-code ~/.hermes/skills/t3-status
   ```

   Good: the dry run lists `+ install -m 0755 ... t3-mcp-login`, `... t3-links-renew`,
   `... t3-digest`, the alias table `~/.local/share/iris/t3-digest/aliases.json`, and the
   four units `t3-links-renew.service`, `t3-links-renew.timer`, `t3-digest.service`,
   `t3-digest.timer` in `~/.config/systemd/user/`. The component `t3` installs the sign-in
   helper and the renewal; `t3-digest` installs the collector and its timer. The two Hermes
   skills come from `iris-setup-hermes` (step 7, `hermes-skills`); if the `ls` finds them
   missing, run `deploy/voice/install.sh hermes-skills` (it only copies files; Hermes reads a
   skill on its next session). A real run on a branch other than `master` or with local
   changes stops; use `--force-branch` only if the person asked for that branch. The
   installer never enables a unit.

4. **Sign Hermes in.** The sign-in is a browser flow, and the script does what the sign-in
   page would, from this machine, with no browser: it mints a one-time pairing token with the
   local `t3` (ten minutes, label `hermes-mcp`), starts `hermes mcp login t3code --flow
   browser` in the background, approves that request itself through T3's decision route, and
   delivers the redirect to Hermes's loopback callback. So the approver is whoever can run
   `t3` as this user on this machine (the person, through you): nothing is clicked in a
   browser. Tell the person what access level you are approving and why before you run it
   (ask 2). Dry run first, then the real run:

   ```
   t3-mcp-login --dry-run --access auto
   t3-mcp-login --access auto
   ```

   (`deploy/hermes/t3-mcp-login.sh` is the same file before it is installed.) Flags, all of
   them: `--server NAME` (the `mcp_servers` entry, default `t3code`), `--access LEVEL`
   (default `auto`), `--t3-url URL` (overrides the entry; without it the address is the
   entry's `url` without `/mcp`, else `http://127.0.0.1:3773`), `--dry-run`, `-h`/`--help`. It needs `hermes`, `t3`, `python3` and
   `curl` on `PATH` and the T3 server running. Good: it ends with a line `Hermes is signed in
   to <url> as the MCP server t3code with access auto; the sign-in lasts 30 days.` Nothing
   secret is printed. If it prints `hermes mcp login t3code printed no authorize URL for
   <url>`, the entry's URL and `--t3-url` disagree or the URL in the entry is wrong (step 2).
   `T3 refused the approval: HTTP ...` means T3 rejected the pairing token or the level; the
   unused token is revoked. The sign-in runs on the same host as Hermes because the callback
   is on `127.0.0.1` and T3 allows loopback redirects only.

5. **Check the connection.**

   ```
   hermes mcp test t3code
   t3 auth session list
   ```

   Good: the first prints the number of tools discovered (a `401` or an OAuth error means the
   sign-in lapsed or was revoked); the second lists a session `Hermes Agent | bot` with its
   expiry about 30 days away.

6. **Link other machines (optional).** For each machine, one line in
   `~/.config/iris/t3-links`: `<https-url> <ssh-host> [access]`, blank lines and `#` comments
   allowed, access one of the five levels (default `full-access`), the URL must start with
   `https://`. Example with made-up names:

   ```
   # machines that Hermes's T3 keeps linked
   https://devbox.example.ts.net devbox full-access
   ```

   Make sure `ssh devbox` works without a prompt (`BatchMode=yes` is used) and that T3 there
   has an HTTPS (Tailscale Serve) address: T3 refuses an `http://` link, and a machine can
   advertise only an `http://` address (`docs/hermes-t3code.md`). Then:

   ```
   t3-links-renew --dry-run --days 31
   t3-links-renew --days 31
   t3 environment list
   ```

   The dry run prints, per line, `would renew (not linked)` or `ok, expires ...`. The real run
   mints a pairing code on the other machine over ssh (`t3 pair --ttl 3m`), links with the code
   on stdin (never printed), and prints `renewed ... now expires <time>`. With `--days 31` it
   renews everything that has less than 31 days left, which is every link and also Hermes's own
   session (it signs Hermes in again with `auto` and revokes the older Hermes sessions): fine on
   a first run, but say so. If the person chose a level other than `auto` (question 2), run
   `t3-mcp-login --access LEVEL` once more after this step, or the level is `auto` from here
   on. Without a `t3-links` file the renewal only handles Hermes's session.

7. **Enable the daily renewal.** `t3-links-renew.timer` runs every day at 04:30 local time
   (plus up to 20 minutes of random delay, `Persistent=true`) and renews whatever has less than
   7 days left (`--days`, default 7). A failure is posted to Matrix with `iris-matrix-send`
   and the run exits 1.

   ```
   systemctl --user enable --now t3-links-renew.timer
   systemctl --user list-timers t3-links-renew.timer
   ```

   Good: a `NEXT` time around 04:30 tomorrow. The units set `PATH` to
   `%h/.local/bin:/usr/local/bin:/usr/bin:/bin`, where `t3`, `hermes`, `t3-mcp-login` and
   `iris-matrix-send` must be found. A machine whose clock is in another zone than the
   person's pins a zone with a drop-in (the pattern is in
   `deploy/fleet/hermes-autoupdate/README.md`, which `docs/site-settings.md` points to;
   `iris-setup-updates` step 5 shows it for its own timer). After changing a timer's time, run
   `systemctl --user daemon-reload` only, never restart the timer (RULES.md).

8. **The owner's files** (all optional; keep a copy of one that exists before changing it, and
   never overwrite the person's own file without their yes):

   `~/.config/iris/t3-aliases.json`: their own project names, alias spellings, hotwords and
   `work_terms`. The shipped `hermes/jobs/t3-digest/aliases.json` is the example table, and
   `deploy/voice/install.sh t3-digest` copies it to `~/.local/share/iris/t3-digest/aliases.json`
   (overwritten at every install, so never edit that copy). The two files are merged in
   that order. Format, with made-up names:

   ```json
   {
     "projects": {"billing-api": ["billing epi", "billing ep"], "iris": ["irus"]},
     "hotwords": {"billing-api": ["Billing API"]},
     "work_terms": ["billing epi"]
   }
   ```

   `projects` keys match a project title or folder name by its letters and digits only;
   values are spellings speech recognition may produce (lowercased). `hotwords` lists spoken
   forms worth boosting in the listener (the digest never edits the hotwords file itself;
   `t3-digest --print-hotwords` prints candidates, see the README). `work_terms` always count
   as work. Keep it mode 0600 anyway (it names their projects):

   ```
   install -d -m 0700 ~/.config/iris
   chmod 600 ~/.config/iris/t3-aliases.json
   ```

   `~/.config/iris/work-terms`: one label per line (an organisation, a T3 environment label);
   blank lines and `#` lines ignored; a term shorter than five characters is ignored. A T3
   environment whose label is listed is a work environment: the digest marks it `work`, and
   the skills begin voice answers about it with a `=> work` line. The label of this machine's
   own environment is the host name (`--local-label` or `T3_DIGEST_LOCAL` changes it). The
   file is created by `iris-setup-site` (step 8); add a work environment's label to it with
   `printf '%s\n' '<label>' >> ~/.config/iris/work-terms`, never overwrite it.

   `~/.config/iris/machines.md`: free-form Markdown that the `t3-code` skill reads before it
   picks a machine or acts on one (the repo gives no format; the skill says it holds what each
   machine is for and the rules that hold for one machine only, including which machine
   comes first when several have a repository). Example with made-up names:

   ```markdown
   # Machines
   - deskbox: the desk machine. Runs the voice loop. Never restart the voice services.
   - devbox: the build machine. Runs builds and tests for every repository except iris.
     Never delete volumes or images there.
   - For a repository on both, use devbox.
   ```

9. **The project digest.** `t3-digest` asks T3 (the local server and every linked machine that
   answers) for each project's threads updated in the last 14 days and writes, in
   `~/.local/share/iris/context/` (directory 0700, files 0600): `t3-digest.json`, `t3-digest.md`
   (capped near 6 KB, what `t3-status` reads), `t3-aliases.json`, `t3-hotwords.txt` (never
   applied) and `work-terms.json`. It signs its calls with Hermes's own access token
   (`~/.hermes/mcp-tokens/t3code.json`), so step 4 must be done, and only reads. Dry run, then
   enable:

   ```
   t3-digest --dry-run
   systemctl --user enable --now t3-digest.timer
   ```

   Good: `--dry-run` prints one line of counts (environments, projects, threads, summaries)
   and writes nothing; an unreachable environment gets one stderr line. The timer fires on
   every five-minute mark and two minutes after boot (`Persistent=false`, so missed runs are
   not replayed) at `Nice=15`, `CPUWeight=20`. The MCP URL is the issuer recorded beside the
   token (`t3code.meta.json`), so `T3_DIGEST_URL` is normally not needed. Set it only when
   Hermes has no recorded sign-in to take it from: it can also be given as `--url URL`. The
   unit `t3-digest.service` has no `EnvironmentFile=`, so a line in `~/.config/iris/env` does
   not reach it; the way to set it for the timer is a drop-in, written without an editor
   (`systemctl --user edit` opens one), then `systemctl --user daemon-reload`:

   ```
   install -d -m 0700 ~/.config/systemd/user/t3-digest.service.d
   printf '[Service]\nEnvironment=T3_DIGEST_URL=%s\n' 'http://100.64.0.1:3773/mcp' > ~/.config/systemd/user/t3-digest.service.d/url.conf
   systemctl --user daemon-reload
   ```

   The repo does not describe the drop-in; it is the standard systemd mechanism, and it was
   not run here. The token is sent only to a loopback,
   private, tailnet or `*.ts.net` host unless `--allow-remote` is given: leave that alone.

## Verify

Done means each passes:

```
hermes mcp test t3code
t3 auth session list
systemctl --user is-enabled t3-links-renew.timer t3-digest.timer
t3-links-renew --dry-run; echo "exit=$?"
t3-digest; echo "exit=$?"
ls -l ~/.local/share/iris/context/t3-digest.md
head -3 ~/.local/share/iris/context/t3-digest.md
ls -d ~/.hermes/skills/t3-code ~/.hermes/skills/t3-status
```

- `hermes mcp test` discovers tools; the session list shows `Hermes Agent | bot`.
- `t3-links-renew --dry-run` prints `Hermes: ok, expires ...` (and `ok` per linked machine) and
  exits 0. `FAILED ...` lines and exit 1 mean a link or the sign-in needs attention.
- `t3-digest` (a real run, writes the digest) prints a counts line, exit 0; exit 1 means the
  local T3 is unreachable or the sign-in lapsed (last good data is kept, dated).
- The second line of `t3-digest.md` says when it was generated (the skill compares it with
  `date -u`); it must be recent.
- Ask Iris or Hermes, in Matrix, "where are we on <a project name>"; the answer should come
  from the digest. A coding request ("run the tests in <project>") should start a T3 thread
  and answer with a `t3-thread://v1/<threadId>` link. Ask the person before launching a real
  thread.

## Tell the person

- What works: Hermes is signed in to T3 with the access level chosen; coding requests become T3
  threads; "where are we on X" is answered from a digest refreshed every five minutes; a daily
  timer at 04:30 local time renews the 30 day sign-in and the machine links.
- What they can try: "where are we on <project>", "run the tests for <project> in T3".
- What was skipped: linked machines, aliases, `machines.md`, whichever they did not give.
- What still needs them: the aliases for names that get misheard (the digest cannot guess
  spellings), and that the renewal signs in with `auto` whatever level they picked.
- Destructive requests (deleting, stopping a service, force push, reboot) need their go-ahead
  in Matrix; by voice they are declined, as the `t3-code` skill says.
- Revoke any time: `t3 auth session list`, then `t3 auth session revoke <session-id>` for the
  `Hermes Agent | bot` session, then remove the three `t3code*.json` files in
  `~/.hermes/mcp-tokens/`, and set `enabled: false` on the entry (their yes first).

## When it goes wrong

- Gateway log says `MCP server 't3code' failed initial authentication, parking until
  credentials change; re-authenticate with hermes mcp login t3code`: the 30 day sign-in lapsed
  or was revoked. Run `t3-mcp-login` again. If a later run still has no `t3_*` tools, restart
  the gateway (`systemctl --user restart hermes-gateway`) but only when no voice run is
  active, and never from a voice turn.
- `t3-digest` prints `no T3 sign-in token (run t3-mcp-login)` or `the T3 sign-in token has
  expired (run t3-mcp-login)`: sign in (step 4); the renewal timer prevents this.
- `t3-digest` prints `refusing to send the T3 token to a public host`: the MCP URL is not
  loopback, private, tailnet or `*.ts.net`. Fix the URL; do not use `--allow-remote` without
  the person's yes.
- `t3-links-renew` prints `<file>:<n>: want '<https-url> <ssh-host> [access]'` or `unknown
  access`: fix that line of `~/.config/iris/t3-links`. `ssh -o BatchMode=yes exited 127: ...`:
  the remote `~/.local/bin/t3` is missing (`T3_REMOTE_BIN` can name another path, but the
  unit does not set it). `<host>: t3 pair printed no Token line`: the remote `t3` ran but its
  output changed. An unreachable machine keeps its old
  link until it expires, because the code is minted before the old link is removed.
- Linking fails for an `http://` address: use the machine's HTTPS (Tailscale Serve) address.
- The renewal changed the access level to `auto`: `t3-links-renew` calls `t3-mcp-login`
  with no arguments (default `auto`) and has no flag for the level. It runs the program named
  by `T3_MCP_LOGIN` (default `t3-mcp-login`), so a small wrapper script that runs
  `t3-mcp-login --access LEVEL`, named by `T3_MCP_LOGIN` in a drop-in for
  `t3-links-renew.service`, would keep another level; the repo does not describe that, and it
  was not tried. Otherwise the person runs `t3-mcp-login --access LEVEL` by hand after each
  renewal, or accepts `auto`.
- A launch is refused with no `modelSelection` or for an unknown provider: the `t3-code`
  skill names provider instance `claudeAgent` and the models `claude-sonnet-5-5` and
  `claude-opus-5-5` for every launch. A T3 without those needs the table in
  `hermes/skills/t3-code/SKILL.md` ("Model per task") edited in the person's installed copy
  `~/.hermes/skills/t3-code/SKILL.md` (a later `hermes-skills` install overwrites it) or in a
  repo change. The skill also assumes a project named `iris` for this repository.
- `T3_DIGEST_URL` set in `~/.config/iris/env` has no effect on the timer (no `EnvironmentFile=`
  in `t3-digest.service`): use `--url` or a drop-in (step 9).
- The Matrix failure text of `t3-links-renew` ends with "Run t3-links-renew on the box
  (docs/hermes-t3code.md)": it means this machine. It goes to the Matrix home room
  (`iris-setup-matrix` step 5).
- Unverified in this skill: the end-to-end run of a real launch, the behaviour of
  `hermes mcp add`, and the exact wording `t3-links-renew --dry-run` prints for each case
  beyond what the program's code shows (read, not run).

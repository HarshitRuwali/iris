# iris-dashboard

The owner's web dashboard for the desk voice assistant: status, stats, logs and a few controls,
for a phone or a laptop on the tailnet. Python 3 standard library only, no CDN, no npm.

It listens on `127.0.0.1:8660` and is reached through `tailscale serve` at `/dash`. Only the
login in `~/.config/iris/dashboard.json` (mode 0600) is let in; everything else is 403.

Files:

- `iris_dashboard.py`: the server and the command line (`--init` writes the config).
- `iris_dash_core.py`: config, the login and same-origin checks, redaction, running commands.
- `iris_dash_status.py`: the Overview data. `iris_dash_stats.py`: journal parsers and counts.
  `iris_dash_logs.py`: log tail with transcripts hidden. `iris_dash_controls.py`: the controls
  and their allowlists. `iris_dash_charts.py`: inline SVG charts. `iris_dash_page.py`: the page.
- `services/iris-dashboard/tests/test_dashboard.py`: unit and HTTP tests with fake `systemctl`, `journalctl`,
  `iris-lamp` and `soloist`.

Run the tests from the repository root:

    python3 -I services/iris-dashboard/tests/test_dashboard.py

Install, access model, what each tab shows and what each control runs are in the
"Dashboard" section of [docs/voice-loop.md](../../docs/voice-loop.md). The unit is
`deploy/voice/iris-dashboard.service`; `deploy/voice/install.sh` installs it and enables nothing.

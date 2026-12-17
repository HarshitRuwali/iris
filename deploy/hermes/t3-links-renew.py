#!/usr/bin/env python3
"""Keep Iris's T3 Code access from lapsing. T3 links to other machines and Hermes's own
sign-in to T3 both last 30 days. Run daily by t3-links-renew.timer, this renews each one that
has less than --days left (default 7), or that is missing:

- Every machine in the config file (default ~/.config/iris/t3-links; one
  `<url> <ssh-host> [access]` per line, # comments): mint a pairing code there over SSH
  (`t3 pair`), forget the old link here (`t3 environment unlink`), and link again
  (`t3 environment link --from -`, the code on stdin), then check the new expiry.
- Hermes's session (client "Hermes Agent" in `t3 auth session list`): run t3-mcp-login, then
  revoke the older Hermes sessions.

A pairing code is never printed, logged or put on a command line. Any failure is sent to the
owner target (IRIS_OWNER_TARGET, `matrix` by default: the Matrix home room; or `push`, the
Hermes app, or another gateway platform) with iris-matrix-send and the exit status is 1. See docs/hermes-t3code.md.

usage: t3-links-renew [--days N] [--config PATH] [--dry-run]
"""

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import socket
import subprocess
import sys

T3 = os.environ.get("T3_BIN", "t3")
SSH = os.environ.get("T3_RENEW_SSH", "ssh")
REMOTE_T3 = os.environ.get("T3_REMOTE_BIN", "~/.local/bin/t3")
LOGIN = os.environ.get("T3_MCP_LOGIN", "t3-mcp-login")
MATRIX_SEND = os.environ.get("IRIS_MATRIX_SEND", "iris-matrix-send")
HERMES_CLIENT = "Hermes Agent"
ACCESS = ("read-only", "approval-required", "auto-accept-edits", "auto", "full-access")


class RenewError(Exception):
    """One renewal failed; the message is safe to show (it never holds a code)."""


def run(cmd, stdin=None, timeout=120):
    """Run cmd and return stdout; a failure raises RenewError with the command's first word
    and its stderr tail (no stdin is ever echoed)."""
    try:
        p = subprocess.run(
            cmd,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RenewError(
            f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''}: {type(e).__name__}"
        ) from e
    if p.returncode != 0:
        tail = (p.stderr or p.stdout).strip().splitlines()[-1:] or [""]
        raise RenewError(f"{' '.join(cmd[:3])} exited {p.returncode}: {tail[0][:200]}")
    return p.stdout


def parse_time(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def days_left(expires, now):
    return (parse_time(expires) - now).total_seconds() / 86400


def read_config(path):
    """[(url, ssh_host, access)] from the config file; a bad line raises RenewError."""
    out = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) not in (2, 3) or not parts[0].startswith("https://"):
            raise RenewError(f"{path}:{n}: want '<https-url> <ssh-host> [access]'")
        access = parts[2] if len(parts) == 3 else "full-access"
        if access not in ACCESS:
            raise RenewError(f"{path}:{n}: unknown access {access!r}")
        out.append((parts[0].rstrip("/"), parts[1], access))
    return out


def links():
    return json.loads(run([T3, "environment", "list", "--json"]))


def link_for(url, current):
    return next(
        (x for x in current if url in [u.rstrip("/") for u in x.get("urls", [])]), None
    )


def mint_code(host):
    """A pairing code from the T3 server on host, read from the `Token:` line of `t3 pair`."""
    label = f"{socket.gethostname()}-iris-renew"
    out = run(
        [
            SSH,
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            host,
            f"{REMOTE_T3} pair --ttl 3m --label {label}",
        ],
        timeout=60,
    )
    code = next(
        (
            ln.split(":", 1)[1].strip()
            for ln in out.splitlines()
            if ln.startswith("Token:")
        ),
        "",
    )
    if not code:
        raise RenewError(f"{host}: t3 pair printed no Token line")
    return code


def renew_link(url, host, access, now, days, dry):
    """Renew one machine link when due; returns a line for the log."""
    old = link_for(url, links())
    if old and days_left(old["expiresAt"], now) >= days:
        return f"{url}: ok, expires {old['expiresAt']}"
    why = f"expires {old['expiresAt']}" if old else "not linked"
    if dry:
        return f"{url}: would renew ({why})"
    code = mint_code(host)  # first, so an unreachable machine keeps its old link
    if old:
        run([T3, "environment", "unlink", old["environmentId"]])
    out = run(
        [T3, "environment", "link", "--from", "-", "--access", access],
        stdin=f"{url} {code}\n",
    )
    del code
    new = link_for(url, links())
    if not new or "linked" not in out or (old and new["expiresAt"] <= old["expiresAt"]):
        raise RenewError(f"{url}: link did not come back renewed ({why})")
    return f"{url}: renewed ({why}), now expires {new['expiresAt']}"


def hermes_sessions():
    data = json.loads(run([T3, "auth", "session", "list", "--json"]))
    return sorted(
        (s for s in data if (s.get("client") or {}).get("label") == HERMES_CLIENT),
        key=lambda s: s["expiresAt"],
    )


def renew_hermes(now, days, dry):
    """Sign Hermes in again when its session is due, then revoke the older sessions."""
    old = hermes_sessions()
    if old and days_left(old[-1]["expiresAt"], now) >= days:
        return f"Hermes: ok, expires {old[-1]['expiresAt']}"
    why = f"expires {old[-1]['expiresAt']}" if old else "no session"
    if dry:
        return f"Hermes: would sign in again ({why})"
    run([LOGIN], timeout=300)
    new = hermes_sessions()
    if not new or (old and new[-1]["expiresAt"] <= old[-1]["expiresAt"]):
        raise RenewError(f"Hermes: sign-in did not produce a newer session ({why})")
    for s in new[:-1]:
        run([T3, "auth", "session", "revoke", s["sessionId"]])
    return f"Hermes: signed in again ({why}), now expires {new[-1]['expiresAt']}"


def owner_target():
    """Where a notice for the owner goes: IRIS_OWNER_TARGET when it fits the outbox's target
    grammar (matrix, matrix:<room>[:<thread>], push, <platform>, <platform>:<chat_id>), else
    `matrix`, the Matrix home room (said once on stderr for an invalid value)."""
    value = os.environ.get("IRIS_OWNER_TARGET", "").strip()
    if not value:
        return "matrix"
    if re.fullmatch(r"[a-z][a-z0-9_]{0,31}(:[^\s\x00-\x1f\x7f]+)?", value):
        return value
    if not getattr(owner_target, "said", False):
        owner_target.said = True
        print("IRIS_OWNER_TARGET is not a valid target, using matrix", file=sys.stderr)
    return "matrix"


def notify(text):
    try:
        subprocess.run(
            [MATRIX_SEND, "-q", "-t", owner_target(), "--text-only", "--", text],
            timeout=130,
            check=False,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("notify: owner notice failed", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(
        description="Renew Iris's T3 links and Hermes's T3 sign-in before they lapse."
    )
    ap.add_argument(
        "--days",
        type=float,
        default=7,
        help="renew when fewer days are left (default 7)",
    )
    ap.add_argument(
        "--config",
        type=pathlib.Path,
        default=pathlib.Path.home() / ".config" / "iris" / "t3-links",
        help="machines to keep linked (default ~/.config/iris/t3-links)",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="report what is due, change nothing"
    )
    a = ap.parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    failed = []
    entries = []
    try:
        entries = read_config(a.config) if a.config.exists() else []
    except RenewError as e:
        print(f"FAILED {e}", flush=True)
        failed.append(str(e))
    jobs = [
        (lambda u=u, h=h, ac=ac: renew_link(u, h, ac, now, a.days, a.dry_run))
        for u, h, ac in entries
    ]
    jobs.append(lambda: renew_hermes(now, a.days, a.dry_run))
    for job in jobs:
        try:
            print(job(), flush=True)
        except (RenewError, ValueError, KeyError) as e:
            print(f"FAILED {e}", flush=True)
            failed.append(str(e))
    if failed and not a.dry_run:
        notify(
            "Iris could not renew her T3 Code access: "
            + "; ".join(failed)
            + ". Run t3-links-renew on the box (docs/hermes-t3code.md)."
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

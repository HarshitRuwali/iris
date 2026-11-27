#!/usr/bin/env python3
"""iris-dashboard: the owner's web dashboard for the desk voice assistant.

Serves status, stats, logs and a few controls on 127.0.0.1 only (default port 8660). It is
reached through `tailscale serve`, which adds the Tailscale-User-Login header; only the owner
login in ~/.config/iris/dashboard.json gets in, everything else is 403. Controls are POST with
a same-origin check. Standard library only. See docs/voice-loop.md, "Dashboard".

Usage: iris-dashboard [--config PATH] [--check | --init [--force]]
  --config PATH   the JSON config (default ~/.config/iris/dashboard.json, or $IRIS_DASH_CONFIG)
  --check         read the config, print the address it would serve and exit
  --init          write the config (mode 0600) from `tailscale status --json`: the login of the
                  user who owns this node and its HTTPS name; --force replaces an existing file
"""

import argparse
import json
import os
import pathlib
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import iris_dash_controls as controls
import iris_dash_logs as logs
import iris_dash_stats as stats
import iris_dash_status as status
from iris_dash_core import (
    BIND_HOST,
    CONFIG_DEFAULT,
    DEFAULT_PORT,
    LOGIN_HEADER,
    ActionLog,
    ConfigError,
    is_owner,
    load_config,
    log,
    run,
    same_origin,
)
from iris_dash_page import render_page, render_stats

PREFIX = "/dash"
MAX_BODY = 4096
REQUEST_TIMEOUT_S = 20
JSON_CSP = "default-src 'none'; frame-ancestors 'none'"


def page_csp(nonce):
    return (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


def strip_prefix(path):
    """tailscale serve may or may not strip the /dash mount point; accept both."""
    if path == PREFIX or path.startswith(PREFIX + "/"):
        path = path[len(PREFIX) :]
    return path or "/"


class Handler(BaseHTTPRequestHandler):
    server_version = "iris-dashboard"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_S

    # -- plumbing

    def log_message(
        self, fmt, *args
    ):  # the journal gets denials and actions, not every poll
        return

    def send_body(self, code, body, ctype, csp):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, code, obj):
        self.send_body(
            code,
            json.dumps(obj, separators=(",", ":")),
            "application/json; charset=utf-8",
            JSON_CSP,
        )

    def deny(self, code, why, message):
        print(f"denied {code}: {why}", flush=True)
        self.send_json(code, {"error": message})

    # -- dispatch

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def handle_request(self, method):
        cfg = self.server.cfg
        if not is_owner(self.headers, cfg):
            login = self.headers.get(LOGIN_HEADER)
            why = (
                "no login header"
                if not login
                else "login " + "".join(c for c in login[:64] if c.isprintable())
            )
            return self.deny(403, why, "forbidden")
        url = urlsplit(self.path)
        path = strip_prefix(url.path)
        if method == "GET":
            return self.route_get(path, parse_qs(url.query))
        if not same_origin(self.headers, cfg):
            return self.deny(403, "cross-origin POST", "forbidden")
        if (
            not self.headers.get("Content-Type", "")
            .lower()
            .startswith("application/json")
        ):
            return self.deny(
                415, "POST without JSON content type", "send application/json"
            )
        body = self.read_json()
        if body is not None:
            self.route_post(path, body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.deny(413, "bad or oversized body", "body too large")
            return None
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, UnicodeDecodeError):
            self.send_json(400, {"error": "body is not JSON"})
            return None
        if not isinstance(body, dict):
            self.send_json(400, {"error": "body must be an object"})
            return None
        return body

    def route_get(self, path, query):
        if path in ("/", "/index.html"):
            nonce = secrets.token_urlsafe(16)
            return self.send_body(
                200,
                render_page(nonce, logs.UNITS),
                "text/html; charset=utf-8",
                page_csp(nonce),
            )
        if path == "/api/overview":
            return self.send_json(200, status.overview())
        if path == "/api/stats":
            window = (query.get("window") or ["24h"])[0]
            if window not in stats.WINDOWS:
                return self.send_json(400, {"error": "window must be 24h or 7d"})
            return self.send_json(200, render_stats(stats.stats(window)))
        if path == "/api/logs":
            try:
                return self.send_json(200, logs.tail((query.get("unit") or [""])[0]))
            except logs.LogError as e:
                return self.send_json(e.status, {"error": str(e)})
        if path == "/api/controls":
            return self.send_json(
                200,
                {"options": controls.options(), "actions": self.server.actions.items()},
            )
        return self.send_json(404, {"error": "not found"})

    def route_post(self, path, body):
        if path == "/api/control":
            return self.post_control(body)
        if path == "/api/logs/reveal":
            return self.post_reveal(body)
        return self.send_json(404, {"error": "not found"})

    def post_control(self, body):
        action, args = body.get("action"), body.get("args", {})
        if (
            set(body) - {"action", "args"}
            or not isinstance(action, str)
            or len(action) > 32
        ):
            return self.send_json(
                400, {"ok": False, "error": "expected {action, args}"}
            )
        try:
            ok, detail = controls.execute(action, args)
        except controls.ControlError as e:
            print(f"refused {action[:32]!r}: {e}", flush=True)
            return self.send_json(e.status, {"ok": False, "error": str(e)})
        self.server.actions.add(
            action, controls.describe(action, args) + f" -> {detail}", ok
        )
        status.reset_caches()
        return self.send_json(200, {"ok": ok, "detail": detail})

    def post_reveal(self, body):
        try:
            result = logs.reveal(body.get("unit"), body.get("cursor"))
        except logs.LogError as e:
            return self.send_json(e.status, {"error": str(e)})
        self.server.actions.add("logs.reveal", f"one line of {body['unit']}", True)
        return self.send_json(200, result)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg, actions=None, host=BIND_HOST):
        self.cfg = cfg
        self.actions = actions or ActionLog()
        super().__init__((host, cfg.port), Handler)


NO_OWNER = "this node has no owning user in tailscale status; write the config by hand"


def node_identity():
    """(login, https host) of the user who owns this node, from `tailscale status --json`."""
    r = run(["tailscale", "status", "--json"], timeout=10)
    if not r.ok:
        raise ConfigError(f"tailscale status failed: {r.err.strip() or r.code}")
    try:
        data = json.loads(r.out)
        me = data["Self"]
        login = data["User"][str(me["UserID"])]["LoginName"]
        host = me["DNSName"].rstrip(".")
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise ConfigError(NO_OWNER) from e
    if not login or not host or "@" not in login or login.startswith("tagged-"):
        raise ConfigError(NO_OWNER)
    return login, host


def init_config(path, force=False):
    """Write the 0600 config from this machine's own tailnet identity. Returns the path
    written. Raises ConfigError."""
    target = pathlib.Path(
        os.path.expanduser(path or os.environ.get("IRIS_DASH_CONFIG") or CONFIG_DEFAULT)
    )
    login, host = node_identity()
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL)
    try:
        fd = os.open(target, flags, 0o600)  # nosafe: SAFE401
    except FileExistsError as e:
        raise ConfigError(f"{target} exists; --force replaces it") from e
    with os.fdopen(fd, "w") as fh:
        json.dump(
            {"owner_login": login, "origin": f"https://{host}", "port": DEFAULT_PORT},
            fh,
            indent=2,
        )
        fh.write("\n")
    target.chmod(0o600)
    return target


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Iris web dashboard (127.0.0.1 only, behind tailscale serve)"
    )
    ap.add_argument(
        "--config", help="JSON config, default ~/.config/iris/dashboard.json"
    )
    ap.add_argument(
        "--check",
        action="store_true",
        help="read the config, print the address and exit",
    )
    ap.add_argument(
        "--init",
        action="store_true",
        help="write the config from `tailscale status --json` and exit",
    )
    ap.add_argument(
        "--force", action="store_true", help="with --init, replace an existing config"
    )
    opts = ap.parse_args(argv)
    if opts.init:
        try:
            print(f"wrote {init_config(opts.config, opts.force)}")
        except ConfigError as e:
            print(f"iris-dashboard: {e}", file=sys.stderr)
            return 2
        return 0
    try:
        cfg = load_config(opts.config)
    except ConfigError as e:
        print(f"iris-dashboard: {e}", file=sys.stderr)
        return 2
    if opts.check:
        print(
            f"would serve http://{BIND_HOST}:{cfg.port} for {cfg.owner_login} at {cfg.origin}"
        )
        return 0
    server = Server(cfg)
    print(
        f"iris-dashboard up on {BIND_HOST}:{cfg.port}, owner {cfg.owner_login}, origin {cfg.origin}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("iris-dashboard stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

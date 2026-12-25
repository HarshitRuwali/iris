"""The `iris-app` command: the server, and the few things done on the box itself."""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import signal
import sys
import threading
import time
import uuid

from . import push, server
from .agent import Agent, AgentError
from .hub import Hub
from .server import MAX_TEXT
from .store import CODE_LIFE_S, Store

_log = logging.getLogger("iris_app")

HOME = pathlib.Path.home()
DEFAULT_PORT = 8664
DEFAULT_URL = "http://127.0.0.1:8644"
# A push service wants an address to complain to. This one is nobody's.
DEFAULT_CONTACT = "mailto:push@example.com"


def _setting(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def parser() -> argparse.ArgumentParser:
    text = argparse.ArgumentParser(
        prog="iris-app",
        description="Iris on the phone: chat, approvals and notifications. Without an "
        "option it serves on 127.0.0.1 (port IRIS_APP_PORT, 8664).",
    )
    only = text.add_mutually_exclusive_group()
    only.add_argument(
        "--pair", action="store_true", help="print a code to pair a phone"
    )
    only.add_argument("--devices", action="store_true", help="list the paired phones")
    only.add_argument("--revoke", metavar="NAME", help="remove a paired phone")
    only.add_argument(
        "--post",
        action="store_true",
        help="show the text on stdin in the app, silently",
    )
    only.add_argument(
        "--check", action="store_true", help="check the settings and agent"
    )
    return text


def folder() -> pathlib.Path:
    """Where the feed, the devices and the push key are kept."""
    default = str(HOME / ".local/share/iris/app")
    return pathlib.Path(_setting("IRIS_APP_DIR", default)).expanduser()


def agent() -> Agent:
    default = str(HOME / ".config/iris/claude-runs.env")
    token_file = pathlib.Path(_setting("IRIS_APP_AGENT_TOKEN_FILE", default))
    return Agent(_setting("IRIS_APP_AGENT_URL", DEFAULT_URL), token_file.expanduser())


def command(args: argparse.Namespace) -> int:
    """The options that do one thing and end."""
    store = Store(folder())
    if args.post:
        text = sys.stdin.read(MAX_TEXT + 1).strip()
        if not text or len(text) > MAX_TEXT:
            print("the text is empty or too long", file=sys.stderr)
            return 1
        store.add(f"note-{uuid.uuid4().hex}", "note", {"text": text})
    elif args.pair:
        print(f"Code: {store.new_code()} (for {CODE_LIFE_S // 60} minutes, once)")
    elif args.revoke:
        if not store.revoke(args.revoke):
            print(f"no device named {args.revoke}", file=sys.stderr)
            return 1
        print(f"removed {args.revoke}")
    else:
        for d in store.devices():
            when = time.strftime("%Y-%m-%d", time.localtime(d["created"]))
            rings = "rings" if d["push"] else "does not ring"
            print(f"{d['name']}  paired {when}  {rings}")
    return 0


def print_check() -> int:
    """Whether the server could do its work."""
    push.Vapid(folder(), "")
    try:
        agent().call("GET", "/v1/runs?status=waiting_for_approval")
    except AgentError as exc:
        print(f"the agent does not answer: {exc}", file=sys.stderr)
        return 1
    print("ok")
    return 0


def run() -> int:
    """Serve until told to stop."""
    store = Store(folder())
    vapid = push.Vapid(folder(), _setting("IRIS_APP_PUSH_CONTACT", DEFAULT_CONTACT))
    pusher = push.Pusher(store, vapid)
    hub = Hub(store, agent(), pusher.notify)
    port = int(_setting("IRIS_APP_PORT", str(DEFAULT_PORT)))
    httpd = server.serve(server.App(store, hub, pusher), port)

    def end(*_: object) -> None:
        hub.stopping.set()
        threading.Thread(target=httpd.shutdown).start()

    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    pusher.start()
    hub.start()
    _log.info("serving on 127.0.0.1:%s", httpd.server_address[1])
    httpd.serve_forever()
    return 0


def main() -> int:
    args = parser().parse_args()
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    if args.check:
        return print_check()
    if args.pair or args.devices or args.revoke or args.post:
        return command(args)
    return run()

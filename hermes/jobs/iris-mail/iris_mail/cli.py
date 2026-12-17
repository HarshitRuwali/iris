"""Command line for iris-mail. Every command is read-only with respect to mail."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import traceback
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import __version__
from .common import (
    DEFAULT_GMAIL_TODO_QUERY,
    DEFAULT_QUEUE_PORT,
    IrisMailError,
    Settings,
    load_settings,
    parse_since,
)
from .delivery import deliver
from .gmail_api import GmailClient, gmail_records
from .gmail_auth import (
    DEFAULT_REDIRECT_URI,
    finish_auth,
    load_client_secret,
    require_setup,
    start_auth,
    stored_scope_summary,
    valid_access_token,
)
from .jobs import TodosOptions, build_query, inbox_glance, run_digest, run_todos
from .mailparse import DEFAULT_BODY_CHARS
from .proton import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    connect_proton,
    load_proton_config,
    pin_certificate,
    proton_config_path,
    proton_records,
)
from .sinks import SINKS, drain_queue
from .sources import eml_records, gmail_newsletter_records
from .state import load_todo_state

log = logging.getLogger("iris_mail")

PROTON_NOTE = "needs a paid Proton plan (Bridge)"


def emit_json_lines(records: Iterable[dict[str, Any]]) -> int:
    """Print records as JSON lines; returns how many."""
    count = 0
    for record in records:
        sys.stdout.write(json.dumps(record, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        count += 1
    return count


def settings_from(args: argparse.Namespace) -> Settings:
    return load_settings(
        {
            "llm_base_url": getattr(args, "llm_base_url", None),
            "llm_model": getattr(args, "llm_model", None),
            "reminders_host": getattr(args, "ssh_host", None),
            "reminders_list": getattr(args, "reminders_list", None),
            "newsletter_label": getattr(args, "label", None),
        }
    )


def gmail_client() -> GmailClient:
    require_setup()
    client = load_client_secret()
    return GmailClient(lambda: valid_access_token(client))


# ---- gmail ---------------------------------------------------------------------


def cmd_gmail_auth_url(args: argparse.Namespace) -> int:
    print(start_auth(load_client_secret(), args.redirect_uri))
    print(
        "Open the URL above on your laptop and approve read-only access. The browser will "
        "then show a page that cannot load (localhost); copy that page's full address and "
        "pass it to `gmail auth-code -` on stdin.",
        file=sys.stderr,
    )
    return 0


def cmd_gmail_auth_code(args: argparse.Namespace) -> int:
    pasted = sys.stdin.read() if args.code == "-" else args.code
    print(finish_auth(load_client_secret(), pasted))
    return 0


def cmd_gmail_check(args: argparse.Namespace) -> int:
    profile = gmail_client().profile()
    print(
        f"OK: {profile.get('emailAddress')} messages={profile.get('messagesTotal')} "
        f"{stored_scope_summary()}"
    )
    return 0


# ---- proton --------------------------------------------------------------------


def cmd_proton_pin_cert(args: argparse.Namespace) -> int:
    host, port = args.host, args.port
    if (host is None or port is None) and proton_config_path().exists():
        config = load_proton_config()
        host, port = host or config.host, port or config.port
    print(pin_certificate(host or DEFAULT_HOST, port or DEFAULT_PORT, force=args.force))
    return 0


def cmd_proton_check(args: argparse.Namespace) -> int:
    mailbox = connect_proton()
    try:
        count = mailbox.select_readonly("INBOX")
    finally:
        mailbox.logout()
    print(f"OK: logged in, INBOX has {count} messages (opened read-only with EXAMINE)")
    return 0


# ---- fetch ---------------------------------------------------------------------


def print_fetched(records: Iterable[dict[str, Any]], output: str) -> None:
    """JSON lines for programs (Iris), or the no-model glance for people."""
    if output == "glance":
        print(inbox_glance(list(records)))
    else:
        emit_json_lines(records)


def cmd_fetch_gmail(args: argparse.Namespace) -> int:
    records = gmail_records(gmail_client(), args.query, args.max, args.body_chars)
    print_fetched(records, args.format)
    return 0


def cmd_fetch_proton(args: argparse.Namespace) -> int:
    mailbox = connect_proton()
    try:
        records = proton_records(
            mailbox,
            args.folder,
            parse_since(args.since),
            args.max,
            newsletters_only=args.newsletters_only,
            body_chars=args.body_chars,
        )
        print_fetched(records, args.format)
    finally:
        mailbox.logout()
    return 0


# ---- digest --------------------------------------------------------------------


def digest_records(
    args: argparse.Namespace, settings: Settings
) -> list[dict[str, Any]]:
    since = parse_since(args.since)
    if args.source == "eml":
        if not args.eml_dir:
            raise IrisMailError("--source eml needs --eml-dir")
        return list(eml_records(Path(args.eml_dir), since, args.max, 8000))
    if args.source == "gmail":
        label, query = settings.newsletter_label, args.query
        return list(
            gmail_newsletter_records(
                gmail_client(), label, query, since, args.max, 8000
            )
        )
    mailbox = connect_proton()
    try:
        return list(
            proton_records(
                mailbox,
                args.folder,
                since,
                args.max,
                newsletters_only=True,
                body_chars=8000,
            )
        )
    finally:
        mailbox.logout()


def cmd_digest_newsletters(args: argparse.Namespace) -> int:
    settings = settings_from(args)
    output = run_digest(digest_records(args, settings), settings, detail=args.detail)
    if output.newsletters == 0:
        print(f"No newsletters in the last {args.since}.", file=sys.stderr)
        return 0
    deliver(output.text, args.deliver, settings)
    return 1 if output.failed_batches else 0


# ---- todos ---------------------------------------------------------------------


def cmd_todos_gmail(args: argparse.Namespace) -> int:
    settings = settings_from(args)
    opts = TodosOptions(
        query=build_query(args.query, load_todo_state(), args.since_state),
        sink=args.sink,
        since_state=args.since_state,
        dry_run=args.dry_run,
    )
    records = list(gmail_records(gmail_client(), opts.query, args.max, body_chars=3500))
    report = run_todos(records, opts, settings)
    text = report.summary(dry_run=args.dry_run)
    if not text:
        print(
            f"No new action items ({report.examined} message(s) examined).",
            file=sys.stderr,
        )
    elif args.dry_run:
        deliver(text, "stdout", settings)
    else:
        deliver(text, args.deliver, settings)
    return 1 if report.failed_batches else 0


def cmd_drain_queue(args: argparse.Namespace) -> int:
    result = drain_queue(settings_from(args))
    print(
        f"Reminders: {result.delivered} added, {result.failed} failed, "
        f"{result.remaining} still queued"
    )
    return 1 if result.failed else 0


# ---- queue pull server ---------------------------------------------------------


def cmd_queue_token(args: argparse.Namespace) -> int:
    from .queue_server import show_token

    token, created = show_token(rotate=args.action == "token-rotate")
    print(token)
    if created:
        print(
            "iris-mail: created a new queue token. It is stored (mode 0600) in the config "
            "directory; paste the line above into the Shortcut.",
            file=sys.stderr,
        )
    return 0


def cmd_serve_queue(args: argparse.Namespace) -> int:
    from .queue_server import serve

    serve(args.port)
    return 0


def port_number(text: str) -> int:
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise argparse.ArgumentTypeError("must be a port number from 1 to 65535")
    return int(text)


# ---- parser --------------------------------------------------------------------


def _add_llm_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--llm-base-url",
        help="OpenAI-compatible base URL (default: a model server on this machine)",
    )
    parser.add_argument("--llm-model", help="model name (default: qwen3.8-27b)")


def _add_reminder_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--ssh-host", help="ssh host that runs remindctl (or IRIS_MAIL_REMINDERS_HOST)"
    )
    parser.add_argument(
        "--reminders-list", help='Reminders list name (default: "Iris")'
    )


def _build_gmail(sub: Any) -> None:
    gmail = sub.add_parser(
        "gmail", help="Gmail OAuth (read-only scope)"
    ).add_subparsers(dest="action", required=True)
    url = gmail.add_parser("auth-url", help="print the URL to approve read-only access")
    url.add_argument("--redirect-uri", default=DEFAULT_REDIRECT_URI)
    url.set_defaults(func=cmd_gmail_auth_url)
    code = gmail.add_parser(
        "auth-code", help="exchange the pasted redirect URL or code"
    )
    code.add_argument("code", help="redirect URL or code; '-' reads it from stdin")
    code.set_defaults(func=cmd_gmail_auth_code)
    gmail.add_parser(
        "check", help="verify the stored token with users.getProfile"
    ).set_defaults(func=cmd_gmail_check)


def _build_proton(sub: Any) -> None:
    note = f"{PROTON_NOTE}. The free plan has no Bridge and no IMAP."
    proton = sub.add_parser(
        "proton", help=f"Proton Mail Bridge setup ({PROTON_NOTE})", description=note
    ).add_subparsers(dest="action", required=True)
    pin = proton.add_parser(
        "pin-cert",
        help=f"record Bridge's certificate fingerprint ({PROTON_NOTE})",
        description=f"Record Bridge's TLS certificate fingerprint. {note}",
    )
    pin.add_argument("--host")
    pin.add_argument("--port", type=int)
    pin.add_argument(
        "--force", action="store_true", help="replace an existing, different pin"
    )
    pin.set_defaults(func=cmd_proton_pin_cert)
    proton.add_parser(
        "check",
        help=f"log in and open INBOX read-only ({PROTON_NOTE})",
        description=f"Log in and open INBOX read-only. {note}",
    ).set_defaults(func=cmd_proton_check)


def _add_format_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        choices=("jsonl", "glance"),
        default="jsonl",
        help="jsonl: one JSON object per message (default); glance: headline, up to 5 bullets, counts",
    )


def _build_fetch(sub: Any) -> None:
    fetch = sub.add_parser("fetch", help="print messages as JSON lines").add_subparsers(
        dest="source", required=True
    )
    gm = fetch.add_parser("gmail", help="Gmail search")
    gm.add_argument(
        "--query", default="in:inbox newer_than:1d", help="Gmail search syntax"
    )
    gm.add_argument("--max", type=int, default=20)
    gm.add_argument("--body-chars", type=int, default=DEFAULT_BODY_CHARS)
    _add_format_option(gm)
    gm.set_defaults(func=cmd_fetch_gmail)
    pr = fetch.add_parser(
        "proton",
        help=f"Proton Mail over Bridge IMAP ({PROTON_NOTE})",
        description=f"Proton Mail over Bridge IMAP, {PROTON_NOTE}. The free plan has no Bridge and no IMAP.",
    )
    pr.add_argument("--folder", default="INBOX")
    pr.add_argument("--since", default="1d", help="6h, 1d, 2w or all")
    pr.add_argument("--max", type=int, default=20)
    pr.add_argument("--newsletters-only", action="store_true")
    pr.add_argument("--body-chars", type=int, default=DEFAULT_BODY_CHARS)
    _add_format_option(pr)
    pr.set_defaults(func=cmd_fetch_proton)


def _build_digest(sub: Any) -> None:
    digest = sub.add_parser("digest", help="summaries").add_subparsers(
        dest="kind", required=True
    )
    news = digest.add_parser(
        "newsletters", help="what is worth reading in the newsletters"
    )
    news.add_argument(
        "--source",
        choices=("gmail", "proton", "eml"),
        default="gmail",
        help=f"gmail (default): the newsletter label; proton: {PROTON_NOTE}; eml: a directory of .eml files",
    )
    news.add_argument(
        "--label", help="Gmail label holding the newsletters (default: Newsletters)"
    )
    news.add_argument("--query", help="Gmail search used instead of the label")
    news.add_argument("--eml-dir", help="directory of .eml files (with --source eml)")
    news.add_argument(
        "--folder", default="INBOX", help="IMAP folder (with --source proton)"
    )
    news.add_argument("--since", default="1d", help="6h, 1d, 2w or all")
    news.add_argument("--max", type=int, default=15)
    news.add_argument(
        "--detail",
        action="store_true",
        help="every newsletter's bullets, not just the top five",
    )
    news.add_argument(
        "--deliver",
        choices=("owner", "push", "matrix", "stdout"),
        default="stdout",
        help="owner: the owner target (IRIS_OWNER_TARGET, matrix by default; push is an alias); "
        "matrix: the Matrix home room; stdout: print",
    )
    _add_llm_options(news)
    news.set_defaults(func=cmd_digest_newsletters)


def _build_todos(sub: Any) -> None:
    todos = sub.add_parser("todos", help="action items").add_subparsers(
        dest="source", required=True
    )
    gm = todos.add_parser("gmail", help="turn new inbox mail into reminders")
    gm.add_argument(
        "--query", default=DEFAULT_GMAIL_TODO_QUERY, help="Gmail search syntax"
    )
    gm.add_argument("--max", type=int, default=40)
    gm.add_argument(
        "--since-state", action="store_true", help="only mail newer than the last run"
    )
    gm.add_argument("--sink", choices=SINKS, default="queue")
    gm.add_argument(
        "--deliver",
        choices=("owner", "push", "matrix", "stdout"),
        default="stdout",
        help="owner: the owner target (IRIS_OWNER_TARGET, matrix by default; push is an alias); "
        "matrix: the Matrix home room; stdout: print",
    )
    gm.add_argument(
        "--dry-run", action="store_true", help="extract and print; store nothing"
    )
    _add_llm_options(gm)
    _add_reminder_options(gm)
    gm.set_defaults(func=cmd_todos_gmail)
    drain = sub.add_parser("drain-queue", help="retry queued reminders")
    drain.add_argument("--sink", choices=("remindctl-ssh",), required=True)
    _add_reminder_options(drain)
    drain.set_defaults(func=cmd_drain_queue)
    serve = sub.add_parser(
        "serve-queue",
        help="serve the reminders queue to the iPhone Shortcut (127.0.0.1 only)",
    )
    serve.add_argument("--port", type=port_number, default=DEFAULT_QUEUE_PORT)
    serve.set_defaults(func=cmd_serve_queue)
    queue = sub.add_parser("queue", help="queue server token").add_subparsers(
        dest="action", required=True
    )
    queue.add_parser(
        "token-show", help="print the bearer token (created on first use)"
    ).set_defaults(func=cmd_queue_token)
    queue.add_parser(
        "token-rotate", help="replace the bearer token and print the new one"
    ).set_defaults(func=cmd_queue_token)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iris-mail",
        description="Read-only mail access for Iris: Gmail and Proton Mail.",
    )
    parser.add_argument(
        "--version", action="version", version=f"iris-mail {__version__}"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="debug logging to stderr"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _build_gmail(sub)
    _build_proton(sub)
    _build_fetch(sub)
    _build_digest(sub)
    _build_todos(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        stream=sys.stderr,
        format="iris-mail: %(levelname)s %(message)s",
    )
    try:
        return int(args.func(args))
    except IrisMailError as exc:
        print(f"iris-mail: error: {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
    except Exception as exc:  # noqa: BLE001  last resort: name the failure, never print its text
        log.error("unexpected %s; run with -v for the call sites", type(exc).__name__)
        log.debug("call sites:\n%s", "".join(traceback.format_tb(exc.__traceback__)))
        return 1

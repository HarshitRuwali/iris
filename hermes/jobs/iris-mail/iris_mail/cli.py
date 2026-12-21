"""Command line for iris-mail. Every command is read-only with respect to mail."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import traceback
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .calendar_api import PRIMARY, CalendarClient, CalendarError
from .calendar_events import (
    CalendarResult,
    NewEvent,
    build_event,
    collect_events,
    display_tz,
    forward_window,
    parse_when,
    render_events,
    today_window,
)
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
from .google_auth import (
    ALL_ACCOUNTS,
    DEFAULT_ACCOUNT,
    DEFAULT_REDIRECT_URI,
    calendar_granted,
    finish_auth,
    load_client_secret,
    require_calendar,
    require_setup,
    resolve_accounts,
    start_auth,
    stored_scope_summary,
    valid_access_token,
    validate_account,
)
from .important import important_query, render_important, split_important
from .jobs import TodosOptions, build_query, inbox_glance, run_digest, run_todos
from .mailparse import DEFAULT_BODY_CHARS
from .oauth_listener import (
    DEFAULT_LISTEN_PORT,
    open_in_browser,
    sign_in_listening,
)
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


def gmail_client(account: str = DEFAULT_ACCOUNT) -> GmailClient:
    require_setup(account)
    client = load_client_secret(account=account)
    return GmailClient(lambda: valid_access_token(client, account))


def calendar_client(account: str = DEFAULT_ACCOUNT) -> CalendarClient:
    require_calendar(account)
    client = load_client_secret(account=account)
    return CalendarClient(lambda: valid_access_token(client, account))


def _now() -> datetime:
    """The current moment (a seam for tests)."""
    return datetime.now(timezone.utc)


# ---- gmail ---------------------------------------------------------------------


def _announce_paste(url: str, account: str, opened: bool) -> None:
    print(url)
    print(
        (
            "Opened the URL in the browser. "
            if opened
            else "Open the URL above in a browser. "
        )
        + "Approve the access it asks for. The browser then shows a page that cannot load "
        "(localhost); copy that page's full address and pass it to "
        f"`iris-mail gmail auth-code --account {account} -` on stdin.",
        file=sys.stderr,
    )


def cmd_gmail_auth_url(args: argparse.Namespace) -> int:
    url = start_auth(
        load_client_secret(account=args.account),
        args.account,
        args.redirect_uri,
        calendar=not args.gmail_only,
        login_hint=args.login_hint,
    )
    _announce_paste(url, args.account, False)
    return 0


def cmd_gmail_auth_code(args: argparse.Namespace) -> int:
    pasted = sys.stdin.read() if args.code == "-" else args.code
    print(finish_auth(load_client_secret(account=args.account), pasted, args.account))
    return 0


def cmd_google_auth(args: argparse.Namespace) -> int:
    client = load_client_secret(account=args.account)
    calendar = not args.gmail_only

    def announce(url: str, redirect_uri: str) -> None:
        print(url)
        opened = not args.no_open and open_in_browser(url)
        print(
            f"{'Opened the URL in the browser' if opened else 'Open the URL above in the browser'}"
            f" and approve the access it asks for. Waiting on {redirect_uri} for up to 10 "
            "minutes.",
            file=sys.stderr,
        )

    if args.listen:
        print(
            sign_in_listening(
                client,
                args.account,
                port=args.port,
                calendar=calendar,
                login_hint=args.login_hint,
                announce=announce,
            )
        )
        return 0
    url = start_auth(
        client,
        args.account,
        args.redirect_uri,
        calendar=calendar,
        login_hint=args.login_hint,
    )
    _announce_paste(url, args.account, not args.no_open and open_in_browser(url))
    return 0


def _run_check(check: Any, name: str, strict: bool) -> int:
    """0 when `check(name)` passes, 1 when it fails and the failure is listed; strict raises."""
    try:
        check(name)
    except IrisMailError as exc:
        if strict:
            raise
        print(f"FAILED: [{name}] {exc}")
        return 1
    return 0


def _for_each_account(args: argparse.Namespace, check: Any) -> int:
    """Run `check(name)` for one account (errors raise) or every signed-in one (errors listed)."""
    strict = args.account != ALL_ACCOUNTS
    failed = sum(_run_check(check, n, strict) for n in resolve_accounts(args.account))
    return 1 if failed else 0


def cmd_gmail_check(args: argparse.Namespace) -> int:
    def print_gmail_status(name: str) -> None:
        profile = gmail_client(name).profile()
        print(
            f"OK: {profile.get('emailAddress')} messages={profile.get('messagesTotal')} "
            f"{stored_scope_summary(name)} account={name}"
        )

    return _for_each_account(args, print_gmail_status)


def cmd_google_check(args: argparse.Namespace) -> int:
    def print_google_status(name: str) -> None:
        cmd_gmail_check(argparse.Namespace(account=name))
        if not calendar_granted(name):
            print(f"calendar: not granted for {name} (signed in with Gmail only)")
            return
        count = len(calendar_client(name).calendars())
        print(f"calendar: OK account={name} calendars_read={count}")

    return _for_each_account(args, print_google_status)


# ---- gmail important -------------------------------------------------------------


def _important_for(
    name: str,
    query: str,
    args: argparse.Namespace,
    errors: list[dict[str, str]],
) -> list[dict[str, Any]] | None:
    """One account's candidate records, labelled; None (and an entry in `errors`) on failure."""
    try:
        return [
            {**r, "account": name}
            for r in gmail_records(gmail_client(name), query, args.max, args.body_chars)
        ]
    except IrisMailError as exc:
        if args.account != ALL_ACCOUNTS:
            raise
        errors.append({"account": name, "error": str(exc)})
        return None


def cmd_gmail_important(args: argparse.Namespace) -> int:
    query = important_query(args.days)
    records: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    counts = {"examined": 0, "automated": 0, "sensitive_skipped": 0}
    summaries = []
    for name in resolve_accounts(args.account):
        fetched = _important_for(name, query, args, errors)
        if fetched is None:
            continue
        kept, part = split_important(fetched)
        records += kept
        summaries.append(
            {"summary": {"account": name, "from_people": len(kept), **part}}
        )
        for key, value in part.items():
            counts[key] += value
    records.sort(key=lambda r: r.get("internal_date_ms", 0), reverse=True)
    if args.format == "glance":
        print(render_important(args.days, records, counts, errors))
    else:
        failures = ({"account": e["account"], "error": e["error"]} for e in errors)
        emit_json_lines([*records, *summaries, *failures])
    return 1 if errors else 0


# ---- calendar --------------------------------------------------------------------


def _calendar_output(
    args: argparse.Namespace,
    headline: str,
    result: CalendarResult,
    window: tuple[datetime, datetime],
    *,
    show_date: bool,
) -> int:
    if args.json:
        payload = {
            "accounts": result.accounts,
            "from": window[0].isoformat(),
            "to": window[1].isoformat(),
            "events": result.events,
            "notes": result.notes,
            "errors": result.errors,
        }
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(render_events(headline, result, display_tz(), show_date=show_date))
    return 1 if result.errors else 0


def _collect(
    args: argparse.Namespace,
    window: tuple[datetime, datetime],
    query: str | None = None,
) -> CalendarResult:
    return collect_events(
        resolve_accounts(args.account),
        calendar_client,
        window,
        display_tz(),
        query=query,
        limit=args.limit,
        strict=args.account != ALL_ACCOUNTS,
    )


def cmd_calendar_today(args: argparse.Namespace) -> int:
    window = today_window(_now(), display_tz())
    result = _collect(args, window)
    n = len(result.events)
    headline = (
        f"Calendar today: {n} event(s)" if n else "Calendar today: nothing scheduled"
    )
    return _calendar_output(args, headline, result, window, show_date=False)


def cmd_calendar_upcoming(args: argparse.Namespace) -> int:
    window = forward_window(_now(), timedelta(hours=args.hours), display_tz())
    result = _collect(args, window)
    n = len(result.events)
    headline = f"Calendar, next {args.hours} hour(s): " + (
        f"{n} event(s)" if n else "nothing scheduled"
    )
    return _calendar_output(args, headline, result, window, show_date=True)


def cmd_calendar_find(args: argparse.Namespace) -> int:
    window = forward_window(_now(), timedelta(days=args.days), display_tz())
    result = _collect(args, window, args.text)
    headline = f'Calendar matches for "{args.text}": {len(result.events)}'
    return _calendar_output(args, headline, result, window, show_date=True)


def cmd_calendar_add(args: argparse.Namespace) -> int:
    tz = display_tz()
    body = build_event(
        args.account,
        NewEvent(
            title=args.title,
            start=parse_when(args.start, tz, "--start"),
            end=parse_when(args.end, tz, "--end") if args.end else None,
            minutes=args.minutes,
            description=args.description,
            reminder_minutes=args.reminder_minutes,
        ),
        _now(),
        args.force,
    )
    if args.dry_run:
        if args.json:
            print(
                json.dumps(
                    {"dry_run": True, "account": args.account, "event": body},
                    ensure_ascii=False,
                )
            )
        else:
            print(
                f"Dry run, nothing sent. Would create on the {args.account} account's {PRIMARY} calendar:"
            )
            print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0
    try:
        created = calendar_client(args.account).insert(body)
    except CalendarError as exc:
        if exc.status == 409:
            raise IrisMailError(
                "an event with this title and time already exists (or was deleted earlier); "
                "nothing was created. Change the title or the time to add another."
            ) from exc
        raise
    result = {
        "account": args.account,
        "id": created.get("id"),
        "link": created.get("htmlLink"),
        "title": body["summary"],
        "start": body["start"]["dateTime"],
        "end": body["end"]["dateTime"],
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(
            f"Created on {args.account}: {body['summary']}, {body['start']['dateTime']} to {body['end']['dateTime']}"
        )
        print(f"id: {result['id']}")
        if result["link"]:
            print(f"link: {result['link']}")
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
    records = (
        {**record, "account": args.account}
        for record in gmail_records(
            gmail_client(args.account), args.query, args.max, args.body_chars
        )
    )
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


def _account_name(text: str) -> str:
    try:
        return validate_account(text)
    except IrisMailError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _account_or_all(text: str) -> str:
    return text if text == ALL_ACCOUNTS else _account_name(text)


def _add_account_option(
    parser: argparse.ArgumentParser, what: str, *, allow_all: bool = False
) -> None:
    parser.add_argument(
        "--account",
        default=DEFAULT_ACCOUNT,
        type=_account_or_all if allow_all else _account_name,
        metavar="NAME|all" if allow_all else "NAME",
        help=f"{what} (default: {DEFAULT_ACCOUNT}"
        + ("; 'all' merges every signed-in account)" if allow_all else ")"),
    )


def _add_consent_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--gmail-only",
        action="store_true",
        help="ask for Gmail read access only, no calendar",
    )
    parser.add_argument(
        "--login-hint", help="pre-select this Google account on the consent screen"
    )


def _positive_int(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return int(text)


def _bounded_int(low: int, high: int) -> Any:
    def parse(text: str) -> int:
        if not text.isdigit() or not low <= int(text) <= high:
            raise argparse.ArgumentTypeError(
                f"must be a whole number from {low} to {high}"
            )
        return int(text)

    return parse


def _build_gmail(sub: Any) -> None:
    gmail = sub.add_parser(
        "gmail", help="Gmail sign-in, check and important mail (read-only)"
    ).add_subparsers(dest="action", required=True)
    url = gmail.add_parser(
        "auth-url", help="print the URL to approve access (paste flow)"
    )
    url.add_argument("--redirect-uri", default=DEFAULT_REDIRECT_URI)
    _add_account_option(url, "account to sign in")
    _add_consent_options(url)
    url.set_defaults(func=cmd_gmail_auth_url)
    code = gmail.add_parser(
        "auth-code", help="exchange the pasted redirect URL or code (paste flow)"
    )
    code.add_argument("code", help="redirect URL or code; '-' reads it from stdin")
    _add_account_option(code, "account being signed in")
    code.set_defaults(func=cmd_gmail_auth_code)
    check = gmail.add_parser(
        "check", help="verify the stored token with users.getProfile"
    )
    _add_account_option(check, "account to check", allow_all=True)
    check.set_defaults(func=cmd_gmail_check)
    important = gmail.add_parser(
        "important",
        help="recent mail from real people (no newsletters, notifications or bots)",
    )
    important.add_argument("--days", type=_bounded_int(1, 90), default=3)
    important.add_argument(
        "--max", type=_positive_int, default=60, help="messages scanned per account"
    )
    important.add_argument("--body-chars", type=int, default=1500)
    _add_account_option(important, "account to read", allow_all=True)
    _add_format_option(important)
    important.set_defaults(func=cmd_gmail_important)


def _build_google(sub: Any) -> None:
    google = sub.add_parser(
        "google", help="sign in a Google account (Gmail and Calendar) and check it"
    ).add_subparsers(dest="action", required=True)
    auth = google.add_parser(
        "auth",
        help="sign an account in: print the consent URL, with --listen catch the redirect",
    )
    _add_account_option(auth, "account to sign in")
    _add_consent_options(auth)
    auth.add_argument(
        "--listen",
        action="store_true",
        help="wait on 127.0.0.1 for the redirect (10 minutes), then store the token",
    )
    auth.add_argument(
        "--port",
        type=port_number,
        default=DEFAULT_LISTEN_PORT,
        help=f"port for --listen (default {DEFAULT_LISTEN_PORT})",
    )
    auth.add_argument(
        "--redirect-uri",
        default=DEFAULT_REDIRECT_URI,
        help="redirect URI for the paste flow (without --listen)",
    )
    auth.add_argument(
        "--no-open",
        action="store_true",
        help="do not try to open the URL with xdg-open",
    )
    auth.set_defaults(func=cmd_google_auth)
    check = google.add_parser("check", help="verify Gmail and Calendar for an account")
    _add_account_option(check, "account to check", allow_all=True)
    check.set_defaults(func=cmd_google_check)


def _build_calendar(sub: Any) -> None:
    cal = sub.add_parser(
        "calendar", help="read the calendar, and create events (never edit or delete)"
    ).add_subparsers(dest="action", required=True)

    def read_options(parser: argparse.ArgumentParser) -> None:
        _add_account_option(parser, "account to read", allow_all=True)
        parser.add_argument(
            "--json", action="store_true", help="one JSON object instead of the glance"
        )
        parser.add_argument(
            "--limit", type=_positive_int, default=100, help="events read per calendar"
        )

    today = cal.add_parser("today", help="events today (Asia/Kolkata)")
    read_options(today)
    today.set_defaults(func=cmd_calendar_today)
    upcoming = cal.add_parser("upcoming", help="events starting in the next N hours")
    upcoming.add_argument("--hours", type=_bounded_int(1, 720), default=24)
    read_options(upcoming)
    upcoming.set_defaults(func=cmd_calendar_upcoming)
    find = cal.add_parser(
        "find", help="events whose title or place matches the text, with start times"
    )
    find.add_argument("text", help="words that must all appear in the title or place")
    find.add_argument("--days", type=_bounded_int(1, 365), default=14)
    read_options(find)
    find.set_defaults(func=cmd_calendar_find)
    add = cal.add_parser(
        "add",
        help="create one event on the account's primary calendar (--dry-run shows it first)",
        description="Create one event. Times are Asia/Kolkata unless they carry an offset. "
        "An event in the past or longer than 24 hours needs --force. Events cannot be "
        "edited or deleted with iris-mail.",
    )
    _add_account_option(add, "account to add the event to")
    add.add_argument("--title", required=True)
    add.add_argument(
        "--start", required=True, help="ISO date and time, e.g. 2026-12-04T17:00"
    )
    length = add.add_mutually_exclusive_group(required=True)
    length.add_argument("--end", help="ISO date and time")
    length.add_argument("--minutes", type=_positive_int, help="length in minutes")
    add.add_argument("--description")
    add.add_argument(
        "--reminder-minutes",
        type=_bounded_int(0, 40320),
        help="popup reminder this many minutes before (default: the calendar's own)",
    )
    add.add_argument(
        "--dry-run", action="store_true", help="print the event, create nothing"
    )
    add.add_argument(
        "--force", action="store_true", help="allow a past or longer-than-24-hour event"
    )
    add.add_argument("--json", action="store_true")
    add.set_defaults(func=cmd_calendar_add)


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
    _add_account_option(gm, "Google account to read")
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
    news.add_argument("--deliver", choices=("matrix", "stdout"), default="stdout")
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
    gm.add_argument("--deliver", choices=("matrix", "stdout"), default="stdout")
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
        description="Read-only mail access for Iris (Gmail, Proton Mail), calendar reading and event creation.",
    )
    parser.add_argument(
        "--version", action="version", version=f"iris-mail {__version__}"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="debug logging to stderr"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _build_gmail(sub)
    _build_google(sub)
    _build_calendar(sub)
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

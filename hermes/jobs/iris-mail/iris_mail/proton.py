"""Proton Mail via Proton Mail Bridge (IMAP on 127.0.0.1:1143), read-only by construction.

Three layers keep this read-only:

* `ReadOnlyIMAP4` refuses, at the wire, every IMAP command except the few reads
  below. `SELECT`, `STORE`, `COPY`, `MOVE`, `EXPUNGE`, `APPEND`, `DELETE`,
  `CREATE`, `RENAME` and friends cannot be sent.
* `ReadOnlyMailbox` is the only object the rest of iris-mail sees. It offers
  `EXAMINE` (via `select(..., readonly=True)`) and `FETCH ... BODY.PEEK[...]`,
  and raises `ForbiddenIMAPCommand` for any other attribute.
* Fetch specs are validated against an allowlist; a bare `BODY[]` or `RFC822`
  (which would set `\\Seen`) is rejected.

The Bridge certificate is self-signed. `proton pin-cert` records its SHA-256
fingerprint and PEM once; every later connection trusts only that PEM and also
compares the fingerprint. Verification is never switched off for a login.
"""

from __future__ import annotations

import hashlib
import hmac
import imaplib
import logging
import re
import ssl
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .common import IrisMailError, config_dir, read_secret_json, write_private_json
from .mailparse import (
    DEFAULT_BODY_CHARS,
    is_newsletter_headers,
    message_record,
    parse_raw,
)

log = logging.getLogger("iris_mail")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 1143
MAX_SCAN = 500
HEADER_BATCH = 50
_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

_WIRE_ALLOWED = frozenset(
    {"CAPABILITY", "STARTTLS", "LOGIN", "EXAMINE", "LIST", "LOGOUT", "NOOP"}
)
_UID_ALLOWED = frozenset({"SEARCH", "FETCH"})
_HEADER_SPEC = (
    "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (LIST-ID LIST-UNSUBSCRIBE PRECEDENCE)])"
)
_FULL_SPEC = "(UID BODY.PEEK[])"

_FETCH_ITEM = (
    r"UID|INTERNALDATE|FLAGS|RFC822\.SIZE"
    r"|BODY\.PEEK\[(?:HEADER(?:\.FIELDS(?:\.NOT)? \([A-Za-z0-9 -]+\))?|TEXT|[0-9.]*)\]"
)
_FETCH_SPEC = re.compile(rf"\((?:{_FETCH_ITEM})(?: (?:{_FETCH_ITEM}))*\)")
_MAILBOX = re.compile(r"[^\x00-\x1f\"\\]{1,200}")
_INTERNALDATE = re.compile(
    r'INTERNALDATE "\s?(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d\d):(\d\d):(\d\d) ([+-]\d{4})"'
)
_UID_FIELD = re.compile(r"UID (\d+)")


class ForbiddenIMAPCommand(IrisMailError):
    """A write, or a read that would change message flags, was attempted."""


class CertPinError(IrisMailError):
    """The Bridge certificate is missing, unpinned or does not match the pin."""


class ReadOnlyIMAP4(imaplib.IMAP4):
    """IMAP4 whose command choke point only lets read-only commands through."""

    def _command(self, name: str, *args: Any) -> Any:
        verb = name.upper()
        if verb == "UID":
            sub = str(args[0]).upper() if args else ""
            allowed = sub in _UID_ALLOWED
            verb = f"UID {sub}"
        else:
            allowed = verb in _WIRE_ALLOWED
        if not allowed:
            raise ForbiddenIMAPCommand(
                f"IMAP command {verb} is not allowed: iris-mail is read-only"
            )
        return super()._command(name, *args)


@dataclass
class Fetched:
    """One message from a FETCH response."""

    uid: str
    internal_date: datetime | None
    payload: bytes


def validate_fetch_spec(spec: str) -> str:
    """Allow only items that cannot set flags: BODY.PEEK[...] and metadata."""
    if not _FETCH_SPEC.fullmatch(spec):
        raise ForbiddenIMAPCommand(
            f"IMAP FETCH spec {spec!r} is not allowed (BODY.PEEK only)"
        )
    return spec


class ReadOnlyMailbox:
    """The only IMAP surface iris-mail uses. Anything not defined here raises."""

    def __init__(self, conn: Any) -> None:
        self.__conn = conn

    def __getattr__(self, name: str) -> Any:
        raise ForbiddenIMAPCommand(
            f"IMAP operation {name!r} is not allowed: iris-mail is read-only"
        )

    def select_readonly(self, mailbox: str) -> int:
        """EXAMINE a mailbox; returns the message count."""
        if not _MAILBOX.fullmatch(mailbox):
            raise ForbiddenIMAPCommand(f"mailbox name {mailbox!r} is not allowed")
        typ, data = self.__conn.select(f'"{mailbox}"', readonly=True)
        if typ != "OK":
            raise IrisMailError(f"cannot open mailbox {mailbox!r}: {_first_text(data)}")
        return int(data[0]) if data and data[0] else 0

    def search_since(self, since: datetime | None) -> list[str]:
        """UIDs of messages on or after `since`'s date (all when None)."""
        criteria = ["ALL"] if since is None else ["SINCE", imap_date(since)]
        typ, data = self.__conn.uid("SEARCH", *criteria)
        if typ != "OK":
            raise IrisMailError(f"IMAP search failed: {_first_text(data)}")
        return data[0].decode("ascii").split() if data and data[0] else []

    def fetch_peek(self, uids: str, spec: str) -> list[Fetched]:
        """UID FETCH with a validated PEEK-only spec. `uids` is e.g. "12" or "5,9,11"."""
        if not re.fullmatch(r"\d+(?:,\d+)*", uids):
            raise ForbiddenIMAPCommand(f"UID set {uids!r} is not allowed")
        typ, data = self.__conn.uid("FETCH", uids, validate_fetch_spec(spec))
        if typ != "OK":
            raise IrisMailError(f"IMAP fetch failed: {_first_text(data)}")
        return parse_fetch(data)

    def list_folders(self) -> list[str]:
        typ, data = self.__conn.list()
        if typ != "OK":
            raise IrisMailError("IMAP LIST failed")
        return [
            item.decode("utf-8", "replace") for item in data if isinstance(item, bytes)
        ]

    def logout(self) -> None:
        try:
            self.__conn.logout()
        except (imaplib.IMAP4.error, OSError) as exc:
            log.debug("IMAP logout: %s", exc)


def _first_text(data: Any) -> str:
    first = data[0] if data else b""
    return first.decode("utf-8", "replace") if isinstance(first, bytes) else str(first)


def imap_date(moment: datetime) -> str:
    """dd-Mon-yyyy with English month names regardless of locale."""
    return f"{moment.day:02d}-{_MONTHS[moment.month - 1]}-{moment.year}"


def parse_internal_date(text: str) -> datetime | None:
    """Parse `INTERNALDATE "12-Oct-2026 07:00:00 +0530"` to an aware datetime."""
    match = _INTERNALDATE.search(text)
    if not match or match.group(2).title() not in _MONTHS:
        return None
    day, mon, year, hh, mm, ss, zone = match.groups()
    sign = -1 if zone[0] == "-" else 1
    offset = timezone(sign * timedelta(hours=int(zone[1:3]), minutes=int(zone[3:5])))
    month = _MONTHS.index(mon.title()) + 1
    return datetime(
        int(year), month, int(day), int(hh), int(mm), int(ss), tzinfo=offset
    )


def parse_fetch(data: list[Any]) -> list[Fetched]:
    """Turn imaplib's FETCH data (tuples of metadata and literal, plus tails) into items."""
    metas: list[str] = []
    literals: list[bytes] = []
    for item in data:
        if isinstance(item, tuple):
            metas.append(item[0].decode("latin-1"))
            literals.append(item[1])
        elif isinstance(item, bytes) and metas:
            metas[-1] += " " + item.decode("latin-1")
    results = []
    for meta, literal in zip(metas, literals):
        uid = _UID_FIELD.search(meta)
        results.append(
            Fetched(uid.group(1) if uid else "", parse_internal_date(meta), literal)
        )
    return results


@dataclass(frozen=True)
class ProtonConfig:
    user: str
    password: str
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT


def proton_config_path() -> Path:
    return config_dir() / "proton.json"


def pin_path() -> Path:
    return config_dir() / "proton_pin.json"


def load_proton_config() -> ProtonConfig:
    """Read `proton.json`: user and password come from Bridge's account info."""
    data = read_secret_json(proton_config_path(), "Proton Bridge credentials")
    if not isinstance(data, dict) or not data.get("user") or not data.get("password"):
        raise IrisMailError(
            f"{proton_config_path()} needs 'user' and 'password' (the Bridge ones)"
        )
    return ProtonConfig(
        user=str(data["user"]),
        password=str(data["password"]),
        host=str(data.get("host", DEFAULT_HOST)),
        port=int(data.get("port", DEFAULT_PORT)),
    )


def load_pin() -> dict[str, str]:
    path = pin_path()
    if not path.exists():
        raise CertPinError("no certificate pinned yet: run `proton pin-cert` once")
    data = read_secret_json(path, "Proton certificate pin")
    if not isinstance(data, dict) or not data.get("sha256") or not data.get("pem"):
        raise CertPinError(f"{path} is malformed: run `proton pin-cert --force`")
    return data


def fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def format_fingerprint(hex_digest: str) -> str:
    return ":".join(hex_digest[i : i + 2] for i in range(0, len(hex_digest), 2)).upper()


def pinned_context(pem: str) -> ssl.SSLContext:
    """TLS context that trusts only the pinned certificate."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = (
        False  # the exact-certificate pin below replaces the name check
    )
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cadata=pem)
    return ctx


def _first_use_context() -> ssl.SSLContext:
    """Used by `pin-cert` only, to read the certificate. Never followed by a login."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _drop(conn: imaplib.IMAP4) -> None:
    """Close a connection that may already be half dead (e.g. after a failed handshake)."""
    try:
        conn.shutdown()
    except OSError as exc:
        log.debug("closing IMAP connection: %s", exc)


def read_server_cert(host: str, port: int, timeout: int = 15) -> bytes:
    """STARTTLS to Bridge and return its certificate (DER) without logging in."""
    conn = ReadOnlyIMAP4(host, port, timeout=timeout)
    try:
        conn.starttls(ssl_context=_first_use_context())
        return conn.sock.getpeercert(binary_form=True)
    finally:
        _drop(conn)


def pin_certificate(host: str, port: int, force: bool = False) -> str:
    """Record Bridge's current certificate. Returns a status line with the fingerprint."""
    der = read_server_cert(host, port)
    digest = fingerprint(der)
    existing = pin_path().exists() and load_pin()["sha256"]
    if existing and existing != digest and not force:
        raise CertPinError(
            f"Bridge now presents a different certificate ({format_fingerprint(digest)}) than "
            f"the pinned one ({format_fingerprint(str(existing))}). If you reinstalled or "
            "updated Bridge this is expected: re-run with --force. Otherwise investigate."
        )
    write_private_json(
        pin_path(),
        {
            "sha256": digest,
            "pem": ssl.DER_cert_to_PEM_cert(der),
            "host": host,
            "port": port,
            "pinned_at": time.time(),
        },
    )
    return f"pinned {format_fingerprint(digest)} for {host}:{port}"


def open_mailbox(
    config: ProtonConfig, pin: dict[str, str], timeout: int = 30
) -> ReadOnlyMailbox:
    """Connect, STARTTLS against the pinned certificate, log in, return the read-only view."""
    conn = ReadOnlyIMAP4(config.host, config.port, timeout=timeout)
    try:
        conn.starttls(ssl_context=pinned_context(pin["pem"]))
        presented = fingerprint(conn.sock.getpeercert(binary_form=True))
        if not hmac.compare_digest(presented, pin["sha256"]):
            raise CertPinError(
                "Bridge certificate does not match the pinned fingerprint"
            )
        conn.login(config.user, config.password)
    except ssl.SSLError as exc:
        _drop(conn)
        raise CertPinError(
            f"Bridge certificate was rejected ({exc.reason}); if Bridge regenerated it, "
            "run `proton pin-cert --force`"
        ) from exc
    except (CertPinError, imaplib.IMAP4.error, OSError):
        _drop(conn)
        raise
    return ReadOnlyMailbox(conn)


def connect_proton(timeout: int = 30) -> ReadOnlyMailbox:
    """Load config and pin from disk and open the mailbox."""
    try:
        return open_mailbox(load_proton_config(), load_pin(), timeout=timeout)
    except (TimeoutError, ConnectionRefusedError) as exc:
        raise IrisMailError(f"cannot reach Proton Mail Bridge: {exc}") from exc
    except imaplib.IMAP4.error as exc:
        raise IrisMailError(f"Bridge login failed: {exc}") from exc


# ---- fetching ----------------------------------------------------------------


def _header_verdict(literal: bytes) -> bool:
    msg = parse_raw(literal)
    return is_newsletter_headers(
        str(msg.get("List-Id") or ""),
        str(msg.get("List-Unsubscribe") or ""),
        str(msg.get("Precedence") or ""),
    )


def _accepted(item: Fetched, cutoff: datetime | None, newsletters_only: bool) -> bool:
    """Inside the time window and, if asked, carrying newsletter headers."""
    if cutoff and item.internal_date and item.internal_date < cutoff:
        return False
    return not newsletters_only or _header_verdict(item.payload)


def select_uids(
    mailbox: ReadOnlyMailbox,
    cutoff: datetime | None,
    limit: int,
    newsletters_only: bool,
) -> list[str]:
    """Newest-first UIDs within the window, filtered by newsletter headers if asked."""
    start = None if cutoff is None else cutoff - timedelta(days=1)
    uids = sorted(mailbox.search_since(start), key=int, reverse=True)[:MAX_SCAN]
    chosen: list[str] = []
    for i in range(0, len(uids), HEADER_BATCH):
        batch = ",".join(uids[i : i + HEADER_BATCH])
        fetched = sorted(
            mailbox.fetch_peek(batch, _HEADER_SPEC), key=lambda f: -int(f.uid or 0)
        )
        chosen.extend(f.uid for f in fetched if _accepted(f, cutoff, newsletters_only))
        if len(chosen) >= limit:
            break
    return chosen[:limit]


def proton_records(
    mailbox: ReadOnlyMailbox,
    folder: str,
    since: timedelta | None,
    limit: int,
    newsletters_only: bool = False,
    body_chars: int = DEFAULT_BODY_CHARS,
    now: datetime | None = None,
) -> Iterator[dict[str, Any]]:
    """Fetch messages from `folder` newest first, reading with EXAMINE and BODY.PEEK only."""
    mailbox.select_readonly(folder)
    cutoff = None if since is None else (now or datetime.now(timezone.utc)) - since
    for uid in select_uids(mailbox, cutoff, limit, newsletters_only):
        for item in mailbox.fetch_peek(uid, _FULL_SPEC)[:1]:
            record = message_record(
                item.payload,
                msg_id=f"proton:{folder}:{uid}",
                labels=[folder],
                body_chars=body_chars,
            )
            record["internal_date_ms"] = (
                int(item.internal_date.timestamp() * 1000) if item.internal_date else 0
            )
            yield record

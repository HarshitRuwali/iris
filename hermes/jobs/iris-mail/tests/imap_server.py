"""A small in-process IMAP server with STARTTLS, for wire-level tests of the Proton path.

It records every command it receives, and it models the one side effect that matters:
fetching a body without PEEK (or via RFC822) sets \\Seen on the message.
"""

from __future__ import annotations

import email
import email.policy
import re
import socketserver
import ssl
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from .helpers import eml_bytes


def make_cert(directory: Path, name: str) -> tuple[Path, Path]:
    """Generate a throwaway self-signed certificate for 127.0.0.1 with the openssl CLI."""
    cert, key = directory / f"{name}.pem", directory / f"{name}.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "2", "-subj", f"/CN={name}",
            "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return cert, key


@dataclass
class Mail:
    uid: int
    raw: bytes
    internal_date: str
    flags: set[str] = field(default_factory=set)


def default_mailbox() -> list[Mail]:
    return [
        Mail(1, eml_bytes("personal.eml"), "12-Oct-2026 05:10:00 +0000"),
        Mail(2, eml_bytes("tech-weekly.eml"), "12-Oct-2026 02:30:00 +0000"),
        Mail(3, eml_bytes("markets-daily.eml"), "12-Oct-2026 00:45:00 +0000"),
        Mail(4, eml_bytes("promo-bulk.eml"), "11-Oct-2026 18:00:00 +0000"),
        Mail(5, eml_bytes("invoice.eml"), "01-Sep-2026 03:05:00 +0000"),
    ]


class _Handler(socketserver.StreamRequestHandler):
    server: FakeIMAPServer
    # A reply is written in several small pieces; with Nagle's algorithm on, each piece after
    # the first waits for the client's ACK, which is a delayed one. Off, a command is one trip.
    disable_nagle_algorithm = True

    def reply(self, text: str) -> None:
        self.wfile.write(text.encode("utf-8") + b"\r\n")
        self.wfile.flush()

    def setup(self) -> None:
        super().setup()
        self.tls = False
        self.logged_in = False

    def finish(self) -> None:
        try:
            super().finish()
        except OSError:
            pass  # the client may already have dropped the connection
        self.connection.close()

    def handle(self) -> None:
        self.reply("* OK [CAPABILITY IMAP4rev1 STARTTLS] fake bridge ready")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            tag, _, rest = line.decode("utf-8", "replace").rstrip("\r\n").partition(" ")
            self.server.commands.append(rest)
            if not self.dispatch(tag, rest):
                return

    def dispatch(self, tag: str, rest: str) -> bool:
        verb = rest.split(" ", 1)[0].upper()
        handler = getattr(self, "cmd_" + verb.lower(), None)
        if handler is None:
            self.reply(f"{tag} NO command {verb} not permitted by the fake bridge")
            return True
        return handler(tag, rest) is not False

    def cmd_capability(self, tag: str, rest: str) -> None:
        caps = "IMAP4rev1 AUTH=PLAIN" if self.tls else "IMAP4rev1 STARTTLS"
        self.reply(f"* CAPABILITY {caps}")
        self.reply(f"{tag} OK CAPABILITY completed")

    def cmd_starttls(self, tag: str, rest: str) -> None:
        self.reply(f"{tag} OK Begin TLS negotiation now")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.server.cert, self.server.key)
        self.connection = context.wrap_socket(self.connection, server_side=True)
        self.rfile = self.connection.makefile("rb")
        self.wfile = self.connection.makefile("wb", 0)
        self.tls = True

    def cmd_login(self, tag: str, rest: str) -> None:
        creds = rest.split(" ", 1)[1].replace('"', "").split(" ")
        if creds == [self.server.user, self.server.password]:
            self.logged_in = True
            self.reply(f"{tag} OK LOGIN completed")
        else:
            self.reply(f"{tag} NO [AUTHENTICATIONFAILED] bad credentials")

    def cmd_examine(self, tag: str, rest: str) -> None:
        self.reply(f"* {len(self.server.mails)} EXISTS")
        self.reply("* OK [READ-ONLY] examined")
        self.reply(f"{tag} OK [READ-ONLY] EXAMINE completed")

    def cmd_select(self, tag: str, rest: str) -> None:
        self.reply(f"{tag} NO SELECT is refused by the fake bridge")

    def cmd_list(self, tag: str, rest: str) -> None:
        self.reply('* LIST (\\HasNoChildren) "/" "INBOX"')
        self.reply(f"{tag} OK LIST completed")

    def cmd_logout(self, tag: str, rest: str) -> bool:
        self.reply("* BYE bye")
        self.reply(f"{tag} OK LOGOUT completed")
        return False

    def cmd_uid(self, tag: str, rest: str) -> None:
        parts = rest.split(" ", 3)
        sub = parts[1].upper()
        if sub == "SEARCH":
            uids = " ".join(str(m.uid) for m in self.server.mails)
            self.reply(f"* SEARCH {uids}")
            self.reply(f"{tag} OK SEARCH completed")
        elif sub == "FETCH":
            self.fetch(tag, parts[2], parts[3])
        else:
            self.reply(f"{tag} NO UID {sub} not permitted by the fake bridge")

    def fetch(self, tag: str, uid_set: str, spec: str) -> None:
        wanted = {int(u) for u in uid_set.split(",")}
        for position, mail in enumerate(self.server.mails, 1):
            if mail.uid not in wanted:
                continue
            body_spec, payload = self.render(mail, spec)
            head = f'* {position} FETCH (UID {mail.uid} INTERNALDATE "{mail.internal_date}" {body_spec} {{{len(payload)}}}'
            self.wfile.write(head.encode() + b"\r\n" + payload + b")\r\n")
        self.wfile.flush()
        self.reply(f"{tag} OK FETCH completed")

    def render(self, mail: Mail, spec: str) -> tuple[str, bytes]:
        fields = re.search(r"BODY\.PEEK\[HEADER\.FIELDS \(([^)]*)\)\]", spec)
        if re.search(r"\bBODY\[|RFC822(?!\.SIZE)", spec):
            mail.flags.add("\\Seen")  # a non-PEEK fetch marks the message read
        if fields:
            names = {n.lower() for n in fields.group(1).split()}
            parsed = email.message_from_bytes(mail.raw, policy=email.policy.compat32)
            lines = (
                "".join(
                    f"{k}: {v}\r\n" for k, v in parsed.items() if k.lower() in names
                )
                + "\r\n"
            )
            return f"BODY[HEADER.FIELDS ({fields.group(1)})]", lines.encode()
        return "BODY[]", mail.raw.replace(b"\n", b"\r\n")


class FakeIMAPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, cert: Path, key: Path, mails: list[Mail] | None = None) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.cert, self.key = cert, key
        self.mails = mails if mails is not None else default_mailbox()
        self.user, self.password = "iris@proton.example", "bridge-password-123"
        self.commands: list[str] = []
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    def handle_error(self, request: object, client_address: object) -> None:
        """A client that rejects our certificate aborts the handshake; that is expected."""

    @property
    def port(self) -> int:
        return self.server_address[1]

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5)

    def verbs(self) -> list[str]:
        """Upper-cased command names, with the UID subcommand folded in."""
        out = []
        for command in self.commands:
            words = command.split(" ")
            out.append(
                " ".join(words[:2]).upper()
                if words[0].upper() == "UID"
                else words[0].upper()
            )
        return out

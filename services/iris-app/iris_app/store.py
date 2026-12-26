"""What the phone page shows, in SQLite, so a restart loses nothing.

`items` is the feed: chat messages, Iris's replies, approvals and posts from the box. Every change gives the item
the next `seq`, so a client that asks for "after seq N" gets each new or changed item once, in
its latest form. `devices` holds the paired phones; a token is kept as its hash only.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import pathlib
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from typing import Any

KEEP_ITEMS = 2000
PAGE = 200
CODE_LIFE_S = 600
CODE_TRIES = 5
LOOK_S = 2.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE, kind TEXT, at REAL, body TEXT);
CREATE TABLE IF NOT EXISTS devices(
  name TEXT PRIMARY KEY, token TEXT, login TEXT, created REAL, push TEXT, push_ok REAL);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


class NameTaken(Exception):
    """A phone with that name is paired already."""


def digest(text: str) -> str:
    """How a token or a code is stored."""
    return hashlib.sha256(text.encode()).hexdigest()


class Store:
    """The database, shared by the server's threads. `changed` wakes the waiting feeds."""

    def __init__(self, folder: pathlib.Path) -> None:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / "app.db"
        path.touch(mode=0o600)
        self.db = sqlite3.connect(  # nosafe: SAFE401
            path, check_same_thread=False, timeout=10
        )
        self.db.row_factory = sqlite3.Row
        # A write need not wait for the disk: a power cut may take the last moments, no more.
        for _ in range(
            50
        ):  # the one time it is switched, no other program may be writing
            try:
                self.db.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                time.sleep(0.1)
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.changed = threading.Condition(threading.RLock())  # nosafe: SAFE401
        with self.change() as db:
            db.executescript(SCHEMA)

    @contextlib.contextmanager
    def change(self) -> Iterator[sqlite3.Connection]:
        """One transaction, alone; the `iris-app` command may write at the same time, so the
        write lock is taken at the start."""
        with self.changed, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield self.db

    def close(self) -> None:
        with self.changed:
            self.db.close()

    # ---- the feed ----------------------------------------------------------------------

    def add(self, item: str, kind: str, body: dict[str, Any]) -> bool:
        """Add an item; False (and nothing changed) when its id is already there."""
        with self.change() as db:
            if db.execute("SELECT 1 FROM items WHERE id=?", (item,)).fetchone():
                return False
            db.execute(
                "INSERT INTO items VALUES(?,?,?,?,?)",
                (item, self._next(db), kind, time.time(), json.dumps(body)),
            )
            db.execute(
                "DELETE FROM items WHERE id IN (SELECT id FROM items ORDER BY at DESC "
                "LIMIT -1 OFFSET ?)",
                (KEEP_ITEMS,),
            )
            self.changed.notify_all()
        return True

    def update(self, item: str, only_if: str = "", **fields: Any) -> bool:
        """Change some fields of an item. With `only_if` the change is made only while its
        `state` is that one; False when nothing was changed."""
        with self.change() as db:
            row = db.execute("SELECT body FROM items WHERE id=?", (item,)).fetchone()
            body = json.loads(row["body"]) if row else {}
            if row is None or (only_if and body.get("state") != only_if):
                return False
            db.execute(
                "UPDATE items SET seq=?, body=? WHERE id=?",
                (self._next(db), json.dumps({**body, **fields}), item),
            )
            self.changed.notify_all()
        return True

    @staticmethod
    def _next(db: sqlite3.Connection) -> int:
        """The next seq. It never goes back, also when the newest item is deleted."""
        db.execute(
            "INSERT INTO meta VALUES('seq','1') ON CONFLICT(key) "
            "DO UPDATE SET value=CAST(value AS INTEGER)+1"
        )
        row = db.execute("SELECT value FROM meta WHERE key='seq'").fetchone()
        return int(row["value"])

    def get(self, item: str) -> dict[str, Any] | None:
        with self.changed:
            row = self.db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone()
        return _item(row) if row else None

    def find(self, kind: str, state: str) -> list[dict[str, Any]]:
        """The items of a kind in a state, oldest first."""
        query = (
            "SELECT * FROM items WHERE kind=? AND json_extract(body,'$.state')=? "
            "ORDER BY at"
        )
        with self.changed:
            rows = self.db.execute(query, (kind, state)).fetchall()
        return list(map(_item, rows))

    def feed(self, after: int, wait: float) -> tuple[int, list[dict[str, Any]]]:
        """The items changed after `after` (0: the newest ones), waiting up to `wait` seconds
        for one; and the seq to ask after next."""
        query = "SELECT * FROM items WHERE seq>? ORDER BY seq"
        if after <= 0:
            query = f"SELECT * FROM items WHERE seq>? ORDER BY at DESC LIMIT {PAGE}"
        end = time.monotonic() + wait
        with self.changed:
            while True:
                rows = self.db.execute(query, (after,)).fetchall()
                left = end - time.monotonic()
                if rows or left <= 0:
                    break
                self.changed.wait(min(left, LOOK_S))  # `iris-app --post` cannot wake us
        items = sorted(map(_item, rows), key=lambda i: i["at"])
        return max([after, *(i["seq"] for i in items)]), items

    # ---- small values --------------------------------------------------------------------

    def meta(self, key: str) -> str:
        with self.changed:
            row = self.db.execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone()
        return str(row["value"]) if row else ""

    def set_meta(self, key: str, value: str) -> None:
        with self.change() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))

    # ---- devices -------------------------------------------------------------------------

    def new_code(self) -> str:
        """A one-time code that pairs one phone within ten minutes; it replaces the last."""
        code = f"{secrets.randbelow(10**8):08d}"
        value = {"hash": digest(code), "until": time.time() + CODE_LIFE_S, "tries": 0}
        self.set_meta("code", json.dumps(value))
        return code

    def pair(self, code: str, name: str, login: str) -> str | None:
        """The new device's token, or None when the code is wrong, used or too old. A code
        is void after a few wrong tries. NameTaken, and the code stays good, when a device
        has that name."""
        with self.change() as db:
            row = db.execute("SELECT value FROM meta WHERE key='code'").fetchone()
            now = json.loads(row["value"]) if row else {}
            if not now or now["until"] < time.time() or now["tries"] >= CODE_TRIES:
                return None
            if not hmac.compare_digest(now["hash"], digest(code)):
                now["tries"] += 1
                db.execute(
                    "UPDATE meta SET value=? WHERE key='code'", (json.dumps(now),)
                )
                return None
            if db.execute("SELECT 1 FROM devices WHERE name=?", (name,)).fetchone():
                raise NameTaken
            db.execute("DELETE FROM meta WHERE key='code'")
            token = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO devices VALUES(?,?,?,?,NULL,NULL)",
                (name, digest(token), login, time.time()),
            )
        return token

    def device(self, token: str, login: str) -> str | None:
        """The name of the device with this token, paired by this login."""
        with self.changed:
            row = self.db.execute(
                "SELECT name, login FROM devices WHERE token=?", (digest(token),)
            ).fetchone()
        if row is None or not hmac.compare_digest(
            row["login"].encode(), login.encode()
        ):
            return None
        return str(row["name"])

    def devices(self) -> list[dict[str, Any]]:
        with self.changed:
            rows = self.db.execute("SELECT * FROM devices ORDER BY name").fetchall()
        return [dict(r) for r in rows]

    def revoke(self, name: str) -> bool:
        with self.change() as db:
            return db.execute("DELETE FROM devices WHERE name=?", (name,)).rowcount > 0

    def set_push(self, name: str, subscription: dict[str, Any] | None) -> None:
        """Keep where to send a device's notifications (None: nowhere)."""
        value = json.dumps(subscription) if subscription else None
        with self.change() as db:
            db.execute("UPDATE devices SET push=? WHERE name=?", (value, name))

    def push_worked(self, name: str) -> None:
        with self.change() as db:
            db.execute("UPDATE devices SET push_ok=? WHERE name=?", (time.time(), name))


def _item(row: sqlite3.Row) -> dict[str, Any]:
    return {
        **json.loads(row["body"]),
        "id": row["id"],
        "seq": row["seq"],
        "kind": row["kind"],
        "at": row["at"],
    }

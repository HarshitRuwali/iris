"""The SQLite layer: facts, episodes, daily summaries and their FTS5 indexes.

The file lives at ~/.local/share/iris/memory/memory.db (the directory 0700, the file 0600, WAL
mode). This module knows nothing about models or the network.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .scope import PERSONAL, check_scope

TYPES = ("user", "preference", "project", "device", "reference")
DEFAULT_DB = "~/.local/share/iris/memory/memory.db"
MAX_NAME = 80
MAX_DESCRIPTION = 200
MAX_BODY = 4000

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL CHECK (type IN ('user','preference','project','device','reference')),
  scope TEXT NOT NULL DEFAULT 'personal' CHECK (scope IN ('personal','work')),
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  body TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  created TEXT NOT NULL,
  updated TEXT NOT NULL,
  superseded_by INTEGER REFERENCES facts(id) ON DELETE SET NULL,
  active INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS facts_active_scope_name ON facts(scope, name) WHERE active = 1;
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
  name, description, body, content='facts', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
  INSERT INTO facts_fts(rowid, name, description, body)
  VALUES (new.id, new.name, new.description, new.body);
END;
CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, name, description, body)
  VALUES ('delete', old.id, old.name, old.description, old.body);
END;
CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, name, description, body)
  VALUES ('delete', old.id, old.name, old.description, old.body);
  INSERT INTO facts_fts(rowid, name, description, body)
  VALUES (new.id, new.name, new.description, new.body);
END;
CREATE TABLE IF NOT EXISTS episodes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'personal' CHECK (scope IN ('personal','work')),
  origin TEXT NOT NULL,
  said TEXT NOT NULL,
  reply TEXT NOT NULL,
  actions TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS episodes_ts ON episodes(ts);
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
  said, reply, content='episodes', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
  INSERT INTO episodes_fts(rowid, said, reply) VALUES (new.id, new.said, new.reply);
END;
CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
  INSERT INTO episodes_fts(episodes_fts, rowid, said, reply)
  VALUES ('delete', old.id, old.said, old.reply);
END;
CREATE TABLE IF NOT EXISTS daily_summaries (
  date TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'personal' CHECK (scope IN ('personal','work')),
  summary TEXT NOT NULL,
  created TEXT NOT NULL,
  episodes INTEGER NOT NULL DEFAULT 0,
  model TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (date, scope)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_WORD = re.compile(r"[^\W_]{2,}")
STOPWORDS = frozenset(
    [
        "the",
        "and",
        "for",
        "are",
        "but",
        "not",
        "you",
        "your",
        "was",
        "were",
        "this",
        "that",
        "with",
        "from",
        "have",
        "has",
        "had",
        "what",
        "when",
        "where",
        "which",
        "who",
        "how",
        "why",
        "can",
        "could",
        "would",
        "should",
        "will",
        "shall",
        "about",
        "into",
        "over",
        "then",
        "than",
        "there",
        "their",
        "them",
        "they",
        "its",
        "it's",
        "his",
        "her",
        "him",
        "she",
        "our",
        "out",
        "any",
        "all",
        "one",
    ]
)


class ValidationError(ValueError):
    """A field is missing, empty or out of range."""


@dataclass
class Fact:
    id: int
    type: str
    name: str
    description: str
    body: str
    source: str
    created: str
    updated: str
    superseded_by: int | None
    active: bool
    scope: str = PERSONAL
    score: float = 0.0

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("score")
        return data


@dataclass
class Episode:
    id: int
    ts: str
    origin: str
    said: str
    reply: str
    actions: list
    scope: str = PERSONAL


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(text: str) -> datetime:
    """An ISO time as written by `utc_now`; a bare date is midnight UTC."""
    value = text.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def slug(name: str) -> str:
    """A fact name: lower case words joined by dashes."""
    text = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not text:
        raise ValidationError("name is empty")
    return text[:MAX_NAME].strip("-")


def one_line(text: str) -> str:
    return " ".join(str(text).split())


def clean_fact_fields(name: str, description: str, body: str) -> tuple[str, str, str]:
    """Validated and normalised name, description and body."""
    name = slug(name)
    description = one_line(description)
    body = str(body).strip()
    if not description:
        raise ValidationError("description is empty")
    if len(description) > MAX_DESCRIPTION:
        raise ValidationError(
            f"description is longer than {MAX_DESCRIPTION} characters"
        )
    if not body:
        raise ValidationError("body is empty")
    if len(body) > MAX_BODY:
        raise ValidationError(f"body is longer than {MAX_BODY} characters")
    return name, description, body


def fts_query(text: str, limit: int = 12) -> str | None:
    """An OR query over the content words of `text`, or None when there are none."""
    words: list[str] = []
    for word in _WORD.findall(text.lower()):
        if word not in STOPWORDS and word not in words:
            words.append(word)
        if len(words) >= limit:
            break
    return " OR ".join(f'"{word}"' for word in words) or None


def _fact(row: sqlite3.Row) -> Fact:
    return Fact(
        id=row["id"],
        type=row["type"],
        name=row["name"],
        description=row["description"],
        body=row["body"],
        source=row["source"],
        created=row["created"],
        updated=row["updated"],
        superseded_by=row["superseded_by"],
        active=bool(row["active"]),
        scope=row["scope"],
    )


def _episode(row: sqlite3.Row) -> Episode:
    try:
        actions = json.loads(row["actions"])
    except ValueError:
        actions = []
    return Episode(
        row["id"],
        row["ts"],
        row["origin"],
        row["said"],
        row["reply"],
        actions,
        row["scope"],
    )


def _marks(scopes: Iterable[str]) -> tuple[str, tuple[str, ...]]:
    """An SQL `IN` list and its arguments for the given scopes."""
    wanted = tuple(dict.fromkeys(check_scope(s) for s in scopes))
    return ",".join("?" * len(wanted)), wanted


def prepare_path(path: Path) -> None:
    """Create the directory 0700 and the file 0600 before SQLite sees them."""
    default_dir = Path(DEFAULT_DB).expanduser().parent
    existed = path.parent.exists()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not existed or path.parent == default_dir:
        os.chmod(path.parent, 0o700)
    path.touch(mode=0o600, exist_ok=True)
    os.chmod(path, 0o600)


class Store:
    """Facts, episodes, summaries and meta values in one SQLite file."""

    def __init__(
        self, path: str | os.PathLike | None = None, now: Callable[[], str] = utc_now
    ):
        self.path = Path(
            path or os.environ.get("IRIS_MEMORY_DB") or DEFAULT_DB
        ).expanduser()
        self.now = now
        self._lock = threading.RLock()  # nosafe: SAFE401
        prepare_path(self.path)
        self._db = sqlite3.connect(  # nosafe: SAFE401
            self.path, check_same_thread=False, isolation_level=None
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._migrate_before()
        self._db.executescript(SCHEMA)
        self._migrate_after()
        self._tighten()

    def _columns(self, table: str) -> set[str]:
        return {row["name"] for row in self._db.execute(f"PRAGMA table_info({table})")}

    def _migrate_before(self) -> None:
        """Give a database written before scopes the scope columns (all `personal`).

        The unique index on active names becomes one per scope, and the summaries table, whose
        key was the date alone, is set aside to be rebuilt with a (date, scope) key.
        """
        add = (
            "ALTER TABLE {} ADD COLUMN scope TEXT NOT NULL DEFAULT 'personal'"
            " CHECK (scope IN ('personal','work'))"
        )
        steps: list[str] = []
        with self._lock:
            if self._lacks_scope("facts"):
                steps += [add.format("facts"), "DROP INDEX IF EXISTS facts_active_name"]
            if self._lacks_scope("episodes"):
                steps.append(add.format("episodes"))
            if self._lacks_scope("daily_summaries"):
                steps.append(
                    "ALTER TABLE daily_summaries RENAME TO daily_summaries_old"
                )
            self._run_steps(steps)

    def _lacks_scope(self, table: str) -> bool:
        """The table exists (a database from before scopes) and has no scope column."""
        columns = self._columns(table)
        return bool(columns) and "scope" not in columns

    def _run_steps(self, steps: list[str]) -> None:
        """The statements in one transaction, all or none."""
        if not steps:
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            for step in steps:
                self._db.execute(step)
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _migrate_after(self) -> None:
        with self._lock:
            if self._columns("daily_summaries_old"):
                self._run_steps(
                    [
                        (
                            "INSERT OR IGNORE INTO daily_summaries"
                            "(date,summary,created,episodes,model)"
                            " SELECT date,summary,created,episodes,model"
                            " FROM daily_summaries_old"
                        ),
                        "DROP TABLE daily_summaries_old",
                    ]
                )

    def _tighten(self) -> None:
        """The WAL and shared-memory files hold the same data: 0600 as well."""
        for suffix in ("-wal", "-shm"):
            side = Path(f"{self.path}{suffix}")
            if side.exists():
                os.chmod(side, 0o600)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            self._tighten()

    def _query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # facts

    def add_fact(
        self,
        type: str,
        name: str,
        description: str,
        body: str,
        source: str = "",
        scope: str = PERSONAL,
    ) -> Fact:
        """Insert an active fact. The name must not be taken by another active fact of the scope."""
        if type not in TYPES:
            raise ValidationError(f"type must be one of {', '.join(TYPES)}")
        name, description, body = clean_fact_fields(name, description, body)
        with self._tx() as db:
            return self._insert(
                db, type, name, description, body, source, check_scope(scope)
            )

    def _insert(self, db, type, name, description, body, source, scope) -> Fact:
        stamp = self.now()
        try:
            cursor = db.execute(
                "INSERT INTO facts(type,scope,name,description,body,source,created,updated)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    type,
                    scope,
                    name,
                    description,
                    body,
                    one_line(source)[:240],
                    stamp,
                    stamp,
                ),
            )
        except sqlite3.IntegrityError:
            raise ValidationError(
                f"an active fact named {name!r} already exists in the {scope} scope"
            ) from None
        return _fact(
            db.execute("SELECT * FROM facts WHERE id=?", (cursor.lastrowid,)).fetchone()
        )

    def get_fact(self, fact_id: int) -> Fact | None:
        rows = self._query("SELECT * FROM facts WHERE id=?", (int(fact_id),))
        return _fact(rows[0]) if rows else None

    def active_by_name(self, name: str, scope: str = PERSONAL) -> Fact | None:
        rows = self._query(
            "SELECT * FROM facts WHERE name=? AND scope=? AND active=1",
            (slug(name), check_scope(scope)),
        )
        return _fact(rows[0]) if rows else None

    def list_facts(
        self, include_inactive: bool = False, scopes: Iterable[str] = (PERSONAL,)
    ) -> list[Fact]:
        """Facts of the given scopes (personal only unless asked), oldest first."""
        marks, wanted = _marks(scopes)
        active = "" if include_inactive else " AND active=1"
        rows = self._query(
            f"SELECT * FROM facts WHERE scope IN ({marks}){active} ORDER BY id", wanted
        )
        return [_fact(row) for row in rows]

    def update_fact(self, fact_id: int, **fields: str) -> Fact:
        """Edit description, body, source, type or scope of an active fact in place."""
        current = self.get_fact(fact_id)
        if current is None or not current.active:
            raise ValidationError(f"no active fact with id {fact_id}")
        unknown = set(fields) - {"type", "description", "body", "source", "scope"}
        if unknown:
            raise ValidationError(f"cannot update {', '.join(sorted(unknown))}")
        new_type = fields.get("type", current.type)
        if new_type not in TYPES:
            raise ValidationError(f"type must be one of {', '.join(TYPES)}")
        _, description, body = clean_fact_fields(
            current.name,
            fields.get("description", current.description),
            fields.get("body", current.body),
        )
        source = one_line(fields.get("source", current.source))[:240]
        scope = check_scope(fields.get("scope", current.scope))
        try:
            with self._tx() as db:
                db.execute(
                    "UPDATE facts SET type=?, scope=?, description=?, body=?, source=?, updated=?"
                    " WHERE id=?",
                    (
                        new_type,
                        scope,
                        description,
                        body,
                        source,
                        self.now(),
                        current.id,
                    ),
                )
        except sqlite3.IntegrityError:
            raise ValidationError(
                f"an active fact named {current.name!r} already exists in the {scope} scope"
            ) from None
        return self.get_fact(current.id)

    def supersede_fact(
        self,
        old_id: int,
        type: str,
        name: str,
        description: str,
        body: str,
        source: str = "",
        scope: str | None = None,
    ) -> Fact:
        """Replace an active fact by a new one; the old one stays as history, inactive.

        The new fact takes `scope`, by default the scope of the one it replaces.
        """
        old = self.get_fact(old_id)
        if old is None or not old.active:
            raise ValidationError(f"no active fact with id {old_id}")
        if type not in TYPES:
            raise ValidationError(f"type must be one of {', '.join(TYPES)}")
        name, description, body = clean_fact_fields(name, description, body)
        scope = check_scope(scope or old.scope)
        with self._tx() as db:
            db.execute(
                "UPDATE facts SET active=0, updated=? WHERE id=?", (self.now(), old.id)
            )
            new = self._insert(db, type, name, description, body, source, scope)
            db.execute("UPDATE facts SET superseded_by=? WHERE id=?", (new.id, old.id))
        return new

    def delete_fact(self, fact_id: int) -> bool:
        with self._tx() as db:
            cursor = db.execute("DELETE FROM facts WHERE id=?", (int(fact_id),))
        return cursor.rowcount > 0

    def search_facts(
        self, text: str, limit: int = 15, scopes: Iterable[str] = (PERSONAL,)
    ) -> list[Fact]:
        """Active facts of the scopes matching the content words of `text`, best bm25 first."""
        query = fts_query(text)
        if query is None:
            return []
        marks, wanted = _marks(scopes)
        rows = self._query(
            "SELECT facts.* FROM facts_fts JOIN facts ON facts.id = facts_fts.rowid"
            f" WHERE facts_fts MATCH ? AND facts.active = 1 AND facts.scope IN ({marks})"
            " ORDER BY bm25(facts_fts, 4.0, 2.0, 1.0) LIMIT ?",
            (query, *wanted, limit),
        )
        return [_fact(row) for row in rows]

    # episodes

    def add_episode(
        self,
        origin: str,
        said: str,
        reply: str = "",
        actions: list | None = None,
        scope: str = PERSONAL,
    ) -> int:
        with self._tx() as db:
            cursor = db.execute(
                "INSERT INTO episodes(ts,scope,origin,said,reply,actions) VALUES (?,?,?,?,?,?)",
                (
                    self.now(),
                    check_scope(scope),
                    origin,
                    said,
                    reply,
                    json.dumps(actions or []),
                ),
            )
        return int(cursor.lastrowid)

    def recent_episodes(
        self, n: int = 10, scopes: Iterable[str] = (PERSONAL,)
    ) -> list[Episode]:
        marks, wanted = _marks(scopes)
        rows = self._query(
            f"SELECT * FROM episodes WHERE scope IN ({marks}) ORDER BY id DESC LIMIT ?",
            (*wanted, int(n)),
        )
        return [_episode(row) for row in reversed(rows)]

    def episodes_between(
        self, start: str, end: str, scopes: Iterable[str] = (PERSONAL,)
    ) -> list[Episode]:
        """Episodes of the scopes with start <= ts < end, oldest first."""
        marks, wanted = _marks(scopes)
        rows = self._query(
            f"SELECT * FROM episodes WHERE ts>=? AND ts<? AND scope IN ({marks}) ORDER BY id",
            (start, end, *wanted),
        )
        return [_episode(row) for row in rows]

    def episodes_since(
        self, since: str, limit: int = 500, scopes: Iterable[str] = (PERSONAL,)
    ) -> list[Episode]:
        marks, wanted = _marks(scopes)
        rows = self._query(
            f"SELECT * FROM episodes WHERE ts>? AND scope IN ({marks}) ORDER BY id DESC LIMIT ?",
            (since, *wanted, int(limit)),
        )
        return [_episode(row) for row in reversed(rows)]

    def episodes_after(
        self, last_id: int, limit: int = 500, scopes: Iterable[str] = (PERSONAL,)
    ) -> list[Episode]:
        """The oldest `limit` episodes of the scopes with id > last_id, oldest first."""
        marks, wanted = _marks(scopes)
        rows = self._query(
            f"SELECT * FROM episodes WHERE id>? AND scope IN ({marks}) ORDER BY id LIMIT ?",
            (int(last_id), *wanted, int(limit)),
        )
        return [_episode(row) for row in rows]

    def episode_id_before(self, ts: str, scopes: Iterable[str] = (PERSONAL,)) -> int:
        """The id just before the first episode of the scopes with ts >= `ts`.

        Turns a timestamp into an id watermark, erring on the side of re-reading: an episode
        logged in the same second as `ts` is after it. With no such episode, the newest id of
        the scopes (0 when there are none), so what is logged later is after it.
        """
        marks, wanted = _marks(scopes)
        first = self._query(
            f"SELECT MIN(id) AS id FROM episodes WHERE ts>=? AND scope IN ({marks})",
            (ts, *wanted),
        )[0]["id"]
        if first is not None:
            return int(first) - 1
        newest = self._query(
            f"SELECT MAX(id) AS id FROM episodes WHERE scope IN ({marks})", wanted
        )[0]["id"]
        return int(newest or 0)

    def search_episodes(
        self,
        text: str,
        since: str | None = None,
        limit: int = 10,
        scopes: Iterable[str] = (PERSONAL,),
    ) -> list[Episode]:
        query = fts_query(text)
        if query is None:
            return []
        marks, wanted = _marks(scopes)
        rows = self._query(
            "SELECT episodes.* FROM episodes_fts JOIN episodes ON episodes.id = episodes_fts.rowid"
            f" WHERE episodes_fts MATCH ? AND episodes.ts >= ? AND episodes.scope IN ({marks})"
            " ORDER BY bm25(episodes_fts) LIMIT ?",
            (query, since or "", *wanted, int(limit)),
        )
        return [_episode(row) for row in rows]

    # summaries and meta

    def put_summary(
        self,
        date: str,
        summary: str,
        episodes: int,
        model: str = "",
        scope: str = PERSONAL,
    ) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO daily_summaries(date,scope,summary,created,episodes,model)"
                " VALUES (?,?,?,?,?,?)",
                (date, check_scope(scope), summary, self.now(), episodes, model),
            )

    def get_summary(self, date: str, scope: str = PERSONAL) -> str | None:
        rows = self._query(
            "SELECT summary FROM daily_summaries WHERE date=? AND scope=?",
            (date, check_scope(scope)),
        )
        return rows[0]["summary"] if rows else None

    def list_summaries(
        self, scopes: Iterable[str] = (PERSONAL,)
    ) -> list[tuple[str, str]]:
        marks, wanted = _marks(scopes)
        rows = self._query(
            f"SELECT date, summary FROM daily_summaries WHERE scope IN ({marks})"
            " ORDER BY date, scope",
            wanted,
        )
        return [(row["date"], row["summary"]) for row in rows]

    def get_meta(self, key: str) -> str | None:
        rows = self._query("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key: str, value: str) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, value)
            )

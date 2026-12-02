"""The memory API: what the router, the CLI and the MCP server call.

`profile()` is the small always-loaded index. `recall()` finds facts by keyword (SQLite FTS5)
and, when the open-memory service answers, by meaning, merged and weighted by recency. The
writers refuse secrets (`guard`), and a correction supersedes the old fact instead of
overwriting it.
"""

from __future__ import annotations

import json
import math
from datetime import date as Date
from datetime import datetime, time, timedelta, timezone

from . import guard
from .models import ModelClient, default_client
from .scope import PERSONAL, SCOPES, WORK, WorkSignals, check_scope, scopes_for
from .semantic import Semantic
from .store import Episode, Fact, Store, ValidationError, clean_fact_fields, parse_ts

PROFILE_CAP = 1500
PROFILE_ORDER = ("preference", "user", "device", "project", "reference")
RRF_K = 60.0
RECENCY_HALF_LIFE_DAYS = 60.0
TRANSCRIPT_CHARS = 12000
SUMMARY_SYSTEM = (
    "You write the daily log of a voice assistant. From the exchanges below write one short "
    "paragraph (at most 120 words) saying what the owner asked for and what was done. Facts "
    "only, nothing invented, no secrets, no mail or calendar contents. Plain text, no list."
)
SUMMARY_LABEL = {PERSONAL: "", WORK: "work "}


def _same(fact: Fact, description: str, body: str) -> bool:
    return fact.description == description and fact.body == body


class Memory:
    """Facts, episodes and summaries over one `Store`, with optional semantic search."""

    def __init__(
        self,
        store: Store | None = None,
        semantic: Semantic | None = None,
        client: ModelClient | None = None,
        signals: WorkSignals | None = None,
    ):
        self.store = store or Store()
        self.semantic = semantic
        self._client = client
        self.signals = signals or WorkSignals()

    @property
    def client(self) -> ModelClient:
        if self._client is None:
            self._client = default_client()
        return self._client

    # profile and recall

    def profile(
        self, cap: int = PROFILE_CAP, scope: str = PERSONAL, include_work: bool = False
    ) -> str:
        """One line per active fact, preferences and standing facts first, at most `cap` bytes.

        Personal facts only; `scope="work"` gives the work facts instead and
        `include_work=True` both, work lines marked `[work]`.
        """
        scopes = scopes_for(scope, include_work)
        rank = {kind: index for index, kind in enumerate(PROFILE_ORDER)}
        facts = sorted(
            self.store.list_facts(scopes=scopes),
            key=lambda f: (rank.get(f.type, len(rank)), _neg_ts(f.updated), f.id),
        )
        label = "work " if scopes == (WORK,) else ""
        header = f"Iris {label}memory profile ({len(facts)} facts; recall(query) gives the detail)"
        lines = [
            f"- [{f.type}] {f.name}: {f.description}"
            if f.scope == PERSONAL or scopes == (WORK,)
            else f"- [work] [{f.type}] {f.name}: {f.description}"
            for f in facts
        ]
        if len("\n".join([header, *lines]).encode()) <= cap:
            return "\n".join([header, *lines])
        kept: list[str] = []
        used = len(header.encode())
        for index, line in enumerate(lines):
            tail = f"- ... {len(lines) - index} more, use recall"
            if used + len(line.encode()) + len(tail.encode()) + 2 > cap:
                return "\n".join([header, *kept, tail])
            kept.append(line)
            used += len(line.encode()) + 1
        return "\n".join([header, *kept])

    def recall(
        self,
        query: str,
        k: int = 5,
        scope: str = PERSONAL,
        include_work: bool = False,
    ) -> list[Fact]:
        """The best `k` active facts for `query`: keyword and semantic ranks fused, newer first.

        Personal facts only; `scope="work"` searches the work facts instead and
        `include_work=True` both. The local record decides the scope of a semantic hit.
        """
        k = max(1, int(k))
        scopes = scopes_for(scope, include_work)
        ranked: dict[int, float] = {}
        facts: dict[int, Fact] = {}
        found = self.store.search_facts(query, limit=k * 3, scopes=scopes)
        for rank, fact in enumerate(found):
            facts[fact.id] = fact
            ranked[fact.id] = ranked.get(fact.id, 0.0) + 1.0 / (RRF_K + rank + 1)
        for rank, (fact_id, _score) in enumerate(
            self._semantic_hits(query, k * 3, scopes)
        ):
            fact = facts.get(fact_id) or self.store.get_fact(fact_id)
            if fact is None or not fact.active or fact.scope not in scopes:
                continue
            facts[fact.id] = fact
            ranked[fact.id] = ranked.get(fact.id, 0.0) + 1.0 / (RRF_K + rank + 1)
        now = parse_ts(self.store.now())
        for fact_id, value in ranked.items():
            facts[fact_id].score = value * (0.7 + 0.3 * _recency(facts[fact_id], now))
        ordered = sorted(facts.values(), key=lambda f: (-f.score, -f.id))
        return ordered[:k]

    def _semantic_hits(
        self, query: str, k: int, scopes: tuple[str, ...]
    ) -> list[tuple[int, float]]:
        """Hits from each scope's own index, never one search across both."""
        if not self.semantic:
            return []
        return [
            hit for scope in scopes for hit in self.semantic.search(query, k, scope)
        ]

    def scope_of(self, requested: str, *texts: str) -> str:
        """The scope a write lands in: `work` when asked for or when a work signal matches."""
        return self.signals.resolve(requested, *texts)

    # writing facts

    def remember(
        self,
        type: str,
        name: str,
        description: str,
        body: str,
        source: str = "",
        scope: str = PERSONAL,
    ) -> Fact:
        """Save a fact. An active fact of the same name is superseded unless nothing changed.

        The fact lands in `scope`, or in `work` whatever was asked when its text has a work
        signal (see `scope.py`). Names are unique per scope.
        """
        guard.assert_clean(name, description, body)
        scope = self.scope_of(scope, name, description, body)
        name, description, body = clean_fact_fields(name, description, body)
        current = self.store.active_by_name(name, scope)
        if current is None:
            fact = self.store.add_fact(type, name, description, body, source, scope)
        elif _same(current, description, body) and current.type == type:
            return current
        else:
            fact = self.store.supersede_fact(
                current.id, type, name, description, body, source, scope
            )
            self._unsend(current)
        self._send(fact)
        return fact

    def supersede(
        self,
        old_id: int,
        type: str,
        name: str,
        description: str,
        body: str,
        source: str = "",
    ) -> Fact:
        """A correction: the new fact replaces `old_id`, which stays as inactive history.

        The new fact stays in the old one's scope; work text moves it into `work`.
        """
        guard.assert_clean(name, description, body)
        old = self.store.get_fact(old_id)
        if old is None:
            raise ValidationError(f"no active fact with id {old_id}")
        scope = self.scope_of(old.scope, name, description, body)
        fact = self.store.supersede_fact(
            old_id, type, name, description, body, source, scope
        )
        self._unsend(old)
        self._send(fact)
        return fact

    def update(self, fact_id: int, **fields: str) -> Fact:
        """Refine a fact in place (same record, new wording).

        New wording that has a work signal moves the fact into `work`; a work fact stays there.
        """
        guard.assert_clean(*[str(v) for v in fields.values()])
        old = self.store.get_fact(fact_id)
        if old is not None and old.scope == PERSONAL:
            fields["scope"] = self.scope_of(
                PERSONAL, *[str(v) for k, v in fields.items() if k != "scope"]
            )
        fact = self.store.update_fact(fact_id, **fields)
        if old is not None and old.scope != fact.scope:
            self._unsend(old)
        self._send(fact)
        return fact

    def forget(self, fact_id: int) -> bool:
        """Delete a fact for good, here and in the semantic index."""
        old = self.store.get_fact(fact_id)
        deleted = self.store.delete_fact(fact_id)
        if deleted and old is not None:
            self._unsend(old)
        return deleted

    def sync(self) -> tuple[int, int]:
        """Push every active fact to the semantic service, each into its scope's project."""
        pushed = skipped = 0
        for fact in self.store.list_facts(scopes=SCOPES):
            if self.semantic and self.semantic.upsert(fact):
                pushed += 1
            else:
                skipped += 1
        return pushed, skipped

    def _send(self, fact: Fact) -> None:
        if self.semantic:
            self.semantic.upsert(fact)

    def _unsend(self, fact: Fact) -> None:
        if self.semantic:
            self.semantic.delete(fact.id, fact.scope)

    # episodes and summaries

    def log_episode(
        self,
        origin: str,
        said: str,
        reply: str = "",
        actions: list | None = None,
        work: bool = False,
    ) -> int:
        """Record one exchange or local action. Sensitive text is replaced by a marker.

        `work=True` files it in the work scope; so does a `=> work` header or a work term in
        the origin, the words, the reply or the actions.
        """
        if not origin.strip():
            raise ValidationError("origin is empty")
        actions = _clean_actions(actions)
        scope = self.scope_of(
            WORK if work else PERSONAL,
            origin,
            said,
            reply,
            json.dumps(actions),
        )
        return self.store.add_episode(
            origin.strip(), guard.redact(said), guard.redact(reply), actions, scope
        )

    def recent(
        self, n: int = 10, scope: str = PERSONAL, include_work: bool = False
    ) -> list[Episode]:
        return self.store.recent_episodes(n, scopes_for(scope, include_work))

    def search_episodes(
        self,
        query: str,
        since: str | None = None,
        k: int = 10,
        scope: str = PERSONAL,
        include_work: bool = False,
    ) -> list[Episode]:
        return self.store.search_episodes(
            query, since, k, scopes_for(scope, include_work)
        )

    def summarise_day(
        self, day: Date | str, force: bool = False, scope: str | None = None
    ) -> str | None:
        """Summarise one local calendar day and keep it; the personal text, or None if nothing.

        Personal and work exchanges are summarised separately, each by its own model call and
        kept under its own scope; `scope` limits the run to one of them, and then the text
        returned is that scope's.
        """
        day = Date.fromisoformat(day) if isinstance(day, str) else day
        done = {
            s: self._summarise(day, force, s) for s in ([scope] if scope else SCOPES)
        }
        return done.get(scope or PERSONAL)

    def _summarise(self, day: Date, force: bool, scope: str) -> str | None:
        key = day.isoformat()
        check_scope(scope)
        if not force and self.store.get_summary(key, scope):
            return self.store.get_summary(key, scope)
        start = datetime.combine(day, time.min).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=1), time.min).astimezone(
            timezone.utc
        )
        episodes = [
            e
            for e in self.store.episodes_between(_iso(start), _iso(end), (scope,))
            if not guard.private_origin(e.origin, e.actions)
        ]
        if not episodes:
            return None
        system = SUMMARY_SYSTEM.replace("daily log", f"daily {SUMMARY_LABEL[scope]}log")
        text = guard.redact(self.client.complete(system, transcript(episodes), 400))
        self.store.put_summary(key, text, len(episodes), self.client.name, scope)
        return text


def transcript(episodes: list[Episode], limit: int = TRANSCRIPT_CHARS) -> str:
    """One line per exchange, newest kept when the text is too long."""
    lines = []
    for e in episodes:
        acts = ", ".join(_action_name(a) for a in e.actions)
        said, reply = e.said[:400], e.reply[:400]
        lines.append(
            f"[{e.ts[11:16]} {e.origin}] said: {said} | reply: {reply}"
            + (f" | did: {acts}" if acts else "")
        )
    out: list[str] = []
    size = 0
    for line in reversed(lines):
        size += len(line) + 1
        if size > limit:
            break
        out.append(line)
    return "\n".join(reversed(out))


def _action_name(action) -> str:
    if isinstance(action, dict):
        return str(
            action.get("skill") or action.get("name") or action.get("tool") or "action"
        )
    return str(action)


def _clean_actions(actions: list | None) -> list:
    """Actions as JSON-able values with sensitive strings redacted."""
    cleaned = []
    for action in actions or []:
        if isinstance(action, dict):
            cleaned.append({str(k): guard.redact(str(v)) for k, v in action.items()})
        else:
            cleaned.append(guard.redact(str(action)))
    return cleaned


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _neg_ts(ts: str) -> float:
    return -parse_ts(ts).timestamp()


def _recency(fact: Fact, now: datetime) -> float:
    """1.0 for a fact touched just now, 0.5 after the half-life, towards 0 after that."""
    age_days = max(0.0, (now - parse_ts(fact.updated)).total_seconds() / 86400)
    return math.pow(0.5, age_days / RECENCY_HALF_LIFE_DAYS)

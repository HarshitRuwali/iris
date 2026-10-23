"""The two scheduled jobs: newsletter digest and Gmail to-dos. The CLI calls these.

Sensitive messages arrive here only as stubs (id, sender name, category). They are
counted and mentioned, never read; the only to-do a stub can produce is a
content-free "Review statement from <sender>" for categories that imply an action.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .common import Settings
from .digest import newsletter_name, render_detail, render_glance, summarise_newsletters
from .glance import one_line, render, sensitive_counts
from .llm import LLMError
from .mailparse import is_sensitive
from .sensitive import action_title, mention
from .sinks import DrainResult, settle, validate_host
from .state import TodoState, append_queue, item_key, load_todo_state, save_todo_state
from .todos import (
    MAX_ITEMS_PER_RUN,
    ActionItem,
    extract_batch,
    filter_new,
    fresh_nonce,
    split_batches,
)

log = logging.getLogger("iris_mail")

_PROCESSED_OVERLAP_SECONDS = 60


def split_sensitive(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(ordinary records, sensitive stubs)."""
    stubs = [r for r in records if is_sensitive(r)]
    return [r for r in records if not is_sensitive(r)], stubs


# ---- newsletter digest ---------------------------------------------------------


@dataclass
class DigestOutput:
    text: str
    newsletters: int
    failed_batches: int


def run_digest(
    records: list[dict[str, Any]], settings: Settings, detail: bool = False
) -> DigestOutput:
    """Summarise newsletter records; sensitive stubs are counted, other mail is skipped."""
    ordinary, stubs = split_sensitive(records)
    newsletters = [r for r in ordinary if r.get("is_newsletter")]
    result = summarise_newsletters(newsletters, settings)
    categories = [str(s.get("category")) for s in stubs]
    skipped = len(ordinary) - len(newsletters)
    extra = [
        f"{skipped} without newsletter headers skipped" if skipped else "",
        sensitive_counts(categories),
    ]
    if detail:
        text = render_detail(result, extra, [mention(s) for s in stubs])
    else:
        text = render_glance(result, extra)
    return DigestOutput(text, result.newsletters, result.failed_batches)


# ---- inbox glance (fetch --format glance) -------------------------------------


def _attention(record: dict[str, Any]) -> tuple[int, int]:
    """Sort key: flagged or unread mail first, then newest."""
    labels = {str(label).upper() for label in record.get("labels", [])}
    flagged = 0 if labels & {"IMPORTANT", "STARRED"} else 1 if "UNREAD" in labels else 2
    return flagged, -int(record.get("internal_date_ms", 0))


def inbox_glance(records: list[dict[str, Any]]) -> str:
    """No-model summary of fetched mail in the glance shape: who wrote, what about."""
    ordinary, stubs = split_sensitive(records)
    letters = [r for r in ordinary if r.get("is_newsletter")]
    people = sorted((r for r in ordinary if not r.get("is_newsletter")), key=_attention)
    bullets = [
        f"{newsletter_name(r)}: {r.get('subject') or '(no subject)'}" for r in people
    ]
    also = [
        f"{len(letters)} newsletter(s)" if letters else "",
        sensitive_counts([str(s.get("category")) for s in stubs]),
    ]
    return render(
        f"Inbox: {len(records)} message(s), {len(people)} from people", bullets, also
    )


# ---- gmail to-dos --------------------------------------------------------------


@dataclass
class TodosOptions:
    query: str
    sink: str = "queue"
    since_state: bool = False
    dry_run: bool = False


@dataclass
class TodosReport:
    examined: int = 0
    added: list[ActionItem] = field(default_factory=list)
    senders: dict[str, str] = field(default_factory=dict)
    duplicates: int = 0
    dropped: int = 0
    failed_batches: int = 0
    sensitive: list[str] = field(default_factory=list)
    sink: str = "queue"
    settled: DrainResult = field(default_factory=lambda: DrainResult(0, 0, 0))

    def _headline(self, dry_run: bool) -> str:
        count = len(self.added)
        noun = "action" if count == 1 else "actions"
        where = {
            "queue": "queued for Reminders",
            "remindctl-ssh": "added to Reminders",
        }.get(self.sink, "found")
        dues = sorted(i.due for i in self.added if i.due)
        soonest = (
            f", next due {date.fromisoformat(dues[0]).strftime('%a %d %b')}"
            if dues
            else ""
        )
        prefix = "[dry run] " if dry_run else ""
        return f"{prefix}Inbox: {count} {noun} {where}{soonest}"

    def _bullet(self, item: ActionItem) -> str:
        due = (
            f" (due {date.fromisoformat(item.due).strftime('%a %d %b')})"
            if item.due
            else ""
        )
        sender = self.senders.get(item.source_id)
        return f"{item.title}{due}" + (f" - {sender}" if sender else "")

    def _ranked(self) -> list[ActionItem]:
        order = {"high": 0, "medium": 1, "low": 2}
        return sorted(
            self.added, key=lambda i: (order.get(i.priority, 1), i.due or "9999-99-99")
        )

    def _also(self, dry_run: bool) -> list[str]:
        with_actions = len({i.source_id for i in self.added})
        others = max(0, self.examined - with_actions - len(self.sensitive))
        failed = self.settled.failed
        retry = (
            f"{failed} reminder(s) failed, {self.settled.remaining} queued for retry"
            if failed and not dry_run
            else ""
        )
        return [
            f"{others} other email(s)" if others else "",
            sensitive_counts(self.sensitive),
            f"{self.duplicates} duplicate(s) skipped" if self.duplicates else "",
            f"{self.dropped} malformed item(s) dropped" if self.dropped else "",
            retry,
        ]

    def summary(self, dry_run: bool = False) -> str:
        """Glance-shaped text for Matrix or stdout. Empty when there is nothing to report."""
        if not self.added:
            return ""
        return render(
            self._headline(dry_run),
            [self._bullet(item) for item in self._ranked()],
            self._also(dry_run),
        )


def build_query(base: str, state: TodoState, since_state: bool) -> str:
    """Add `after:<epoch>` from the last run when asked, with a small overlap."""
    if since_state and state.last_internal_date_ms:
        cutoff = state.last_internal_date_ms // 1000 - _PROCESSED_OVERLAP_SECONDS
        return f"{base} after:{max(cutoff, 0)}"
    return base


def _commit_batch(
    state: TodoState,
    batch: list[dict[str, Any]],
    fresh: list[ActionItem],
    opts: TodosOptions,
) -> None:
    if opts.dry_run:
        return
    if fresh and opts.sink != "none":
        append_queue([item.to_json() for item in fresh])
    state.processed_ids.extend(str(r["id"]) for r in batch)
    state.item_keys.extend(item_key(i.source_id, i.title) for i in fresh)
    save_todo_state(state)


def _next_watermark(state: TodoState, done: list[int], failed: list[int]) -> int:
    """Advance the date watermark, but never past a message whose batch failed."""
    mark = max([state.last_internal_date_ms, *done])
    return min(mark, min(failed) - 1) if failed else mark


def _process_batch(
    batch: list[dict[str, Any]],
    state: TodoState,
    opts: TodosOptions,
    settings: Settings,
    report: TodosReport,
) -> None:
    today = datetime.now().astimezone().date()
    outcome = extract_batch(batch, settings, today, fresh_nonce())
    attribute_senders(outcome.items, batch)
    fresh, dup = filter_new(outcome.items, state, MAX_ITEMS_PER_RUN - len(report.added))
    report.duplicates += dup
    report.dropped += outcome.dropped
    _commit_batch(state, batch, fresh, opts)
    report.added.extend(fresh)
    report.senders.update({str(r["id"]): newsletter_name(r) for r in batch})


def attribute_senders(items: list[ActionItem], batch: list[dict[str, Any]]) -> None:
    """Prefix each item's notes with who sent the mail, taken from the header, not the model."""
    names = {str(r["id"]): newsletter_name(r) for r in batch}
    for item in items:
        sender = names.get(item.source_id)
        if sender:
            item.notes = one_line(f"From {sender}. {item.notes}", 200)


def stub_items(stubs: list[dict[str, Any]]) -> list[ActionItem]:
    """Content-free to-dos for sensitive mail whose category implies an action."""
    items = []
    for stub in stubs:
        title = action_title(stub)
        if title:
            items.append(
                ActionItem(
                    one_line(title, 120),
                    None,
                    "Sensitive mail: contents not read",
                    str(stub["id"]),
                    "medium",
                )
            )
    return items


def _process_stubs(
    stubs: list[dict[str, Any]],
    state: TodoState,
    opts: TodosOptions,
    report: TodosReport,
) -> None:
    """Record sensitive stubs as seen and add their content-free to-dos, if any."""
    if not stubs:
        return
    fresh, dup = filter_new(
        stub_items(stubs), state, MAX_ITEMS_PER_RUN - len(report.added)
    )
    report.duplicates += dup
    report.sensitive += [str(s.get("category")) for s in stubs]
    _commit_batch(state, stubs, fresh, opts)
    report.added.extend(fresh)
    report.senders.update({str(s["id"]): "" for s in stubs})


def run_todos(
    records: list[dict[str, Any]], opts: TodosOptions, settings: Settings
) -> TodosReport:
    """Extract, validate, dedupe and store action items from inbox records."""
    if opts.sink == "remindctl-ssh":
        validate_host(settings.reminders_host)
    state = load_todo_state()
    done = set(state.processed_ids) if opts.since_state else set()
    pending = sorted(
        (r for r in records if r["id"] not in done),
        key=lambda r: r.get("internal_date_ms", 0),
    )
    ordinary, stubs = split_sensitive(pending)
    report = TodosReport(examined=len(pending), sink=opts.sink)
    _process_stubs(stubs, state, opts, report)
    ok_dates = [int(s.get("internal_date_ms", 0)) for s in stubs]
    failed_dates: list[int] = []
    for batch in split_batches(ordinary):
        dates = [int(r.get("internal_date_ms", 0)) for r in batch]
        try:
            _process_batch(batch, state, opts, settings, report)
            ok_dates += dates
        except LLMError as exc:
            log.error("action-item extraction failed for a batch: %s", exc)
            report.failed_batches += 1
            failed_dates += dates
    if not opts.dry_run:
        state.last_internal_date_ms = _next_watermark(state, ok_dates, failed_dates)
        save_todo_state(state)
        if report.added or opts.sink == "remindctl-ssh":
            report.settled = settle(opts.sink, settings)
    return report

"""Action items: strict validation of model JSON, dedupe, state, and sinks."""

from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timedelta
from typing import Any
from unittest import mock

from iris_mail import llm
from iris_mail.common import IrisMailError, load_settings
from iris_mail.jobs import (
    TodosOptions,
    TodosReport,
    _next_watermark,
    build_query,
    run_todos,
)
from iris_mail.llm import LLMError
from iris_mail.mailparse import message_record
from iris_mail.sinks import DrainResult
from iris_mail.state import (
    TodoState,
    item_key,
    load_todo_state,
    queue_path,
    read_queue,
    todo_state_path,
)
from iris_mail.todos import (
    BODY_CHARS,
    MAX_ITEMS_PER_MESSAGE,
    MAX_ITEMS_PER_RUN,
    NOTES_MAX,
    SYSTEM_PROMPT,
    TITLE_MAX,
    ActionItem,
    bounded_priority,
    clean_item,
    filter_new,
    parse_model_json,
    render_email,
    validate_items,
)

from .helpers import FakeLLM, IsolatedCase, Reply, eml_bytes

TODAY = date(2026, 10, 12)
IDS = {"m1", "m2"}


def good(**changes: Any) -> dict[str, Any]:
    item = {
        "title": "Pay electricity bill",
        "due": "2026-10-20",
        "notes": "Rs 2,340 to City Power",
        "source_id": "m1",
        "priority": "high",
    }
    item.update(changes)
    return item


def reply_of(*items: Any) -> str:
    return json.dumps(list(items))


class ValidationTests(unittest.TestCase):
    def check(self, raw: Any) -> ActionItem | None:
        return clean_item(raw, IDS, TODAY)

    def test_a_good_item_passes_unchanged(self) -> None:
        item = self.check(good())
        self.assertEqual(
            item,
            ActionItem(
                "Pay electricity bill",
                "2026-10-20",
                "Rs 2,340 to City Power",
                "m1",
                "high",
            ),
        )

    def test_malformed_items_are_dropped(self) -> None:
        bad = {
            "not a dict": "pay the bill",
            "list": ["Pay"],
            "missing title": {k: v for k, v in good().items() if k != "title"},
            "empty title": good(title="   "),
            "numeric title": good(title=5),
            "punctuation-only title": good(title="---"),
            "unknown source id": good(source_id="m99"),
            "missing source id": {k: v for k, v in good().items() if k != "source_id"},
            "numeric source id": good(source_id=1),
            "relative due": good(due="tomorrow"),
            "slash due": good(due="2026/10/20"),
            "impossible due": good(due="2026-13-40"),
            "numeric due": good(due=20261020),
            "ancient due": good(due="1999-01-01"),
            "far future due": good(due="2099-01-01"),
            "bad priority": good(priority="urgent"),
            "numeric priority": good(priority=1),
            "missing priority": {k: v for k, v in good().items() if k != "priority"},
            "list notes": good(notes=["a"]),
        }
        for label, raw in bad.items():
            with self.subTest(label):
                self.assertIsNone(self.check(raw))

    def test_due_may_be_absent_null_or_empty(self) -> None:
        for due in (None, ""):
            self.assertIsNone(self.check(good(due=due)).due)
        self.assertIsNone(
            self.check({k: v for k, v in good().items() if k != "due"}).due
        )

    def test_priority_is_case_insensitive_and_notes_optional(self) -> None:
        item = self.check(good(priority=" High ", notes=None))
        self.assertEqual((item.priority, item.notes), ("high", ""))

    def test_title_is_cleaned_and_capped(self) -> None:
        item = self.check(
            good(
                title="- * Call https://evil.example/x  the\nplumber\t now " + "z" * 300
            )
        )
        self.assertTrue(item.title.startswith("Call the plumber now zzz"))
        self.assertLessEqual(len(item.title), TITLE_MAX)
        self.assertNotIn("http", item.title)
        self.assertNotIn("\n", item.title)

    def test_leading_dashes_cannot_become_options(self) -> None:
        self.assertEqual(
            self.check(good(title="--force delete everything")).title,
            "force delete everything",
        )

    def test_shell_metacharacters_survive_as_text(self) -> None:
        title = "Reply to Anika; $(touch x) `id` 'quoted'"
        self.assertEqual(self.check(good(title=title)).title, title)

    def test_notes_are_one_short_line(self) -> None:
        notes = self.check(good(notes="line one\nline two " + "n" * 500)).notes
        self.assertNotIn("\n", notes)
        self.assertLessEqual(len(notes), NOTES_MAX)

    def test_extra_keys_are_ignored(self) -> None:
        self.assertEqual(
            set(self.check(good(extra="x")).to_json()),
            {"title", "due", "notes", "source_id", "priority"},
        )


class ReplyParsingTests(unittest.TestCase):
    def test_fences_and_prose_around_the_array_are_tolerated(self) -> None:
        raw = (
            "Sure! Here you go:\n```json\n"
            + reply_of(good())
            + "\n```\nHope that helps."
        )
        self.assertEqual(len(validate_items(raw, IDS, TODAY).items), 1)

    def test_non_json_and_wrong_shapes_raise(self) -> None:
        for text in ("no array here", "[ {oops", '{"title": "x"}', "["):
            with self.subTest(text=text), self.assertRaises(LLMError):
                parse_model_json(text)

    def test_empty_array_is_fine(self) -> None:
        outcome = validate_items("[]", IDS, TODAY)
        self.assertEqual((outcome.items, outcome.dropped), ([], 0))

    def test_bad_elements_are_counted_not_fatal(self) -> None:
        outcome = validate_items(
            reply_of(
                good(), good(priority="x"), "junk", good(title="Second", source_id="m2")
            ),
            IDS,
            TODAY,
        )
        self.assertEqual((len(outcome.items), outcome.dropped), (2, 2))

    def test_duplicates_within_a_reply_collapse_and_messages_are_capped(self) -> None:
        dupes = validate_items(
            reply_of(good(), good(title="pay ELECTRICITY bill!")), IDS, TODAY
        )
        self.assertEqual(len(dupes.items), 1)
        many = reply_of(
            *[good(title=f"Task {i}") for i in range(MAX_ITEMS_PER_MESSAGE + 4)]
        )
        self.assertEqual(
            len(validate_items(many, IDS, TODAY).items), MAX_ITEMS_PER_MESSAGE
        )


class HygieneTests(unittest.TestCase):
    def test_the_model_cannot_make_something_urgent_by_saying_so(self) -> None:
        self.assertEqual(bounded_priority("high", None, TODAY), "medium")
        self.assertEqual(bounded_priority("high", "2026-12-31", TODAY), "medium")
        self.assertEqual(bounded_priority("high", "2026-10-20", TODAY), "high")
        self.assertEqual(
            bounded_priority("high", "2026-10-01", TODAY),
            "high",
            "overdue stays urgent",
        )
        self.assertEqual(bounded_priority("low", None, TODAY), "low")
        item = clean_item(good(priority="high", due=None), IDS, TODAY)
        self.assertEqual(item.priority, "medium")

    def test_links_domains_addresses_phones_and_em_dashes_are_stripped_from_items(
        self,
    ) -> None:
        dirty = good(
            title="Pay now at bescom-pay.example/now "
            + chr(0x2014)
            + " call +1 800 555 0100",
            notes="mail billing@evil.example or visit www.evil.example",
        )
        item = clean_item(dirty, IDS, TODAY)
        text = f"{item.title} {item.notes}"
        for bad in ("example", "www", "@", "800", chr(0x2014)):
            self.assertNotIn(bad, text)
        self.assertTrue(item.title.startswith("Pay now at"))

    def test_a_huge_header_cannot_blow_the_prompt_budget(self) -> None:
        record = {
            "id": "m1",
            "from": "A <a@x.example>",
            "subject": "S" * 120_000,
            "date": "D",
            "labels": ["L" * 50_000],
            "body": "b" * 9000,
        }
        self.assertLessEqual(len(render_email(record, "abc")), BODY_CHARS + 900)


class StateFilterTests(unittest.TestCase):
    def test_known_items_are_dropped_and_room_is_respected(self) -> None:
        state = TodoState(item_keys=[item_key("m1", "Pay electricity bill")])
        items = [
            ActionItem("Pay Electricity Bill.", None, "", "m1", "high"),
            ActionItem("Reply to Anika", None, "", "m2", "medium"),
            ActionItem("Book dentist", None, "", "m2", "low"),
        ]
        fresh, skipped = filter_new(items, state, room=1)
        self.assertEqual([i.title for i in fresh], ["Reply to Anika"])
        self.assertEqual(skipped, 2)

    def test_same_title_from_a_different_message_is_not_a_duplicate(self) -> None:
        self.assertNotEqual(item_key("m1", "Pay bill"), item_key("m2", "Pay bill"))

    def test_watermark_never_passes_a_failed_batch(self) -> None:
        state = TodoState(last_internal_date_ms=10)
        self.assertEqual(_next_watermark(state, [20, 30], []), 30)
        self.assertEqual(_next_watermark(state, [20, 30], [25]), 24)
        self.assertEqual(_next_watermark(state, [], [25]), 10)
        self.assertEqual(
            _next_watermark(TodoState(last_internal_date_ms=99), [20], []), 99
        )

    def test_query_gets_the_state_watermark_with_overlap(self) -> None:
        base = "in:inbox newer_than:2d"
        self.assertEqual(
            build_query(
                base, TodoState(last_internal_date_ms=1_791_774_300_000), False
            ),
            base,
        )
        self.assertEqual(build_query(base, TodoState(), True), base)
        self.assertEqual(
            build_query(base, TodoState(last_internal_date_ms=1_791_774_300_000), True),
            f"{base} after:1791774240",
        )


def record(name: str, msg_id: str, internal_ms: int) -> dict[str, Any]:
    rec = message_record(
        eml_bytes(name), msg_id=msg_id, labels=["INBOX"], body_chars=3500
    )
    rec["internal_date_ms"] = internal_ms
    return rec


class RunTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.today = datetime.now().astimezone().date()
        self.due = (self.today + timedelta(days=8)).isoformat()
        self.records = [
            record("invoice.eml", "m-invoice", 1_000),
            record("personal.eml", "m-personal", 2_000),
        ]
        self.reply = reply_of(
            good(source_id="m-invoice", due=self.due),
            good(
                title="Confirm dinner with Anika",
                due=None,
                notes="Table needs confirming by Wednesday",
                source_id="m-personal",
                priority="medium",
            ),
        )

    def settings(self, server: FakeLLM, **extra: Any):
        return load_settings({"llm_base_url": server.url + "/v1", **extra})

    def test_queue_sink_end_to_end(self) -> None:
        with FakeLLM([self.reply]) as server:
            report = run_todos(
                self.records,
                TodosOptions(query="q", sink="queue"),
                self.settings(server),
            )
            body = server.chat_calls()[0].json()
        self.assertEqual(
            [i.title for i in report.added],
            ["Pay electricity bill", "Confirm dinner with Anika"],
        )
        queued = read_queue()
        self.assertEqual(
            [q["title"] for q in queued],
            ["Pay electricity bill", "Confirm dinner with Anika"],
        )
        self.assertEqual(
            set(queued[0]),
            {
                "title",
                "due",
                "notes",
                "source_id",
                "priority",
                "id",
                "created_at",
                "attempts",
                "last_error",
            },
        )
        self.assertEqual(queued[0]["due"], self.due)
        self.assertEqual(self.mode(queue_path()), 0o600)
        self.assertEqual(self.mode(self.state_dir), 0o700)
        state = load_todo_state()
        self.assertEqual(sorted(state.processed_ids), ["m-invoice", "m-personal"])
        self.assertEqual(state.last_internal_date_ms, 2_000)
        self.assertEqual(self.mode(todo_state_path()), 0o600)
        self.assertEqual(report.settled.remaining, 2)
        state_text = todo_state_path().read_text()
        for private in (
            "Pay electricity bill",
            "Confirm dinner",
            "electricity",
            "Anika",
        ):
            self.assertNotIn(
                private, state_text, "state holds ids, hashes and counts only"
            )
        self.assertIn(
            f"Today is {self.today.isoformat()}", body["messages"][1]["content"]
        )
        self.assertIn("untrusted DATA", body["messages"][0]["content"])
        self.assertEqual(body["messages"][0]["content"], SYSTEM_PROMPT)

    def test_prompt_wraps_each_email_in_unguessable_delimiters(self) -> None:
        with FakeLLM(["[]"]) as server:
            run_todos(self.records, TodosOptions(query="q"), self.settings(server))
            user = server.chat_calls()[0].json()["messages"][1]["content"]
        self.assertIn("id=m-invoice ===", user)
        self.assertIn("Amount due: Rs 2,340.00", user)

    def test_second_run_with_since_state_skips_processed_mail_without_calling_the_model(
        self,
    ) -> None:
        with FakeLLM([self.reply]) as server:
            run_todos(self.records, TodosOptions(query="q"), self.settings(server))
            calls = len(server.chat_calls())
            again = run_todos(
                self.records,
                TodosOptions(query="q", since_state=True),
                self.settings(server),
            )
            self.assertEqual(len(server.chat_calls()), calls)
        self.assertEqual((again.examined, again.added), (0, []))
        self.assertEqual(len(read_queue()), 2)

    def test_rescan_without_since_state_does_not_duplicate_items(self) -> None:
        rephrased = reply_of(
            good(title="pay electricity bill!!", source_id="m-invoice", due=self.due)
        )
        with FakeLLM([self.reply, rephrased]) as server:
            run_todos(self.records, TodosOptions(query="q"), self.settings(server))
            again = run_todos(
                self.records, TodosOptions(query="q"), self.settings(server)
            )
        self.assertEqual(again.added, [])
        self.assertEqual(again.duplicates, 1)
        self.assertEqual(len(read_queue()), 2)

    def test_none_sink_records_state_but_queues_nothing(self) -> None:
        with FakeLLM([self.reply]) as server:
            report = run_todos(
                self.records,
                TodosOptions(query="q", sink="none"),
                self.settings(server),
            )
        self.assertEqual(len(report.added), 2)
        self.assertFalse(queue_path().exists())
        self.assertEqual(len(load_todo_state().item_keys), 2)
        self.assertEqual(report.settled.remaining, 0)

    def test_dry_run_stores_nothing(self) -> None:
        with FakeLLM([self.reply]) as server:
            report = run_todos(
                self.records,
                TodosOptions(query="q", dry_run=True),
                self.settings(server),
            )
        self.assertEqual(len(report.added), 2)
        self.assertFalse(queue_path().exists())
        self.assertFalse(todo_state_path().exists())
        self.assertIn("dry run", report.summary(dry_run=True))

    def test_model_failure_keeps_the_mail_unprocessed_for_the_next_run(self) -> None:
        with mock.patch.object(llm, "_sleep"), FakeLLM([Reply(500, {})]) as server:
            report = run_todos(
                self.records, TodosOptions(query="q"), self.settings(server)
            )
        self.assertEqual((report.failed_batches, report.added), (1, []))
        state = load_todo_state()
        self.assertEqual((state.processed_ids, state.last_internal_date_ms), ([], 0))
        with FakeLLM([self.reply]) as server:
            retry = run_todos(
                self.records,
                TodosOptions(query="q", since_state=True),
                self.settings(server),
            )
        self.assertEqual(len(retry.added), 2)

    def test_unparseable_model_output_is_a_failed_batch_not_a_crash(self) -> None:
        with FakeLLM(["I could not find any tasks, sorry."]) as server:
            report = run_todos(
                self.records, TodosOptions(query="q"), self.settings(server)
            )
        self.assertEqual(report.failed_batches, 1)
        self.assertEqual(load_todo_state().processed_ids, [])

    def test_items_per_run_are_capped(self) -> None:
        records = [record("personal.eml", f"m{i}", 100 + i) for i in range(7)]
        items = [
            good(title=f"Task {i}-{j}", source_id=f"m{i}", due=None)
            for i in range(7)
            for j in range(MAX_ITEMS_PER_MESSAGE)
        ]
        with FakeLLM([json.dumps(items[:35])]) as server:
            report = run_todos(records, TodosOptions(query="q"), self.settings(server))
        self.assertEqual(len(report.added), MAX_ITEMS_PER_RUN)

    def test_malformed_items_are_counted_in_the_summary(self) -> None:
        reply = reply_of(
            good(source_id="m-invoice", due=self.due),
            {"title": "no id", "priority": "high"},
        )
        with FakeLLM([reply]) as server:
            report = run_todos(
                self.records, TodosOptions(query="q"), self.settings(server)
            )
        self.assertEqual(report.dropped, 1)
        self.assertIn("1 malformed item(s) dropped", report.summary().splitlines()[-1])

    def test_summary_is_a_glance_headline_bullets_counts(self) -> None:
        with FakeLLM([self.reply]) as server:
            report = run_todos(
                self.records, TodosOptions(query="q"), self.settings(server)
            )
        lines = report.summary().splitlines()
        nice = date.fromisoformat(self.due).strftime("%a %d %b")
        self.assertEqual(
            lines[0], f"Inbox: 2 actions queued for Reminders, next due {nice}"
        )
        self.assertEqual(lines[1], f"- Pay electricity bill (due {nice}) - City Power")
        self.assertEqual(lines[2], "- Confirm dinner with Anika - Anika R\u00e9ddy")
        self.assertEqual(
            len(lines), 3, "no 'Also' line when there is nothing else to count"
        )
        self.assertEqual(TodosReport().summary(), "")

    def test_items_are_attributed_to_their_sender_from_the_header_not_the_model(
        self,
    ) -> None:
        with FakeLLM([self.reply]) as server:
            run_todos(self.records, TodosOptions(query="q"), self.settings(server))
        notes = {q["title"]: q["notes"] for q in read_queue()}
        self.assertEqual(
            notes["Pay electricity bill"], "From City Power. Rs 2,340 to City Power"
        )
        self.assertTrue(
            notes["Confirm dinner with Anika"].startswith("From Anika R\u00e9ddy. ")
        )

    def test_summary_is_capped_at_five_bullets_one_line_each(self) -> None:
        records = [record("personal.eml", f"m{i}", 100 + i) for i in range(4)]
        items = [
            good(title=f"Task {i}-{j} " + "word " * 60, source_id=f"m{i}", due=None)
            for i in range(4)
            for j in range(3)
        ]
        with FakeLLM([json.dumps(items)]) as server:
            report = run_todos(records, TodosOptions(query="q"), self.settings(server))
        lines = report.summary().splitlines()
        self.assertEqual(len(report.added), 12)
        self.assertEqual(
            len(lines), 1 + 5, "headline and five bullets; nothing else to count"
        )
        self.assertTrue(all(len(line) <= 140 for line in lines))

    def test_high_priority_comes_first_in_the_summary(self) -> None:
        reply = reply_of(
            good(title="Low thing", priority="low", source_id="m-invoice", due=None),
            good(title="High thing", priority="high", source_id="m-personal", due=None),
        )
        with FakeLLM([reply]) as server:
            report = run_todos(
                self.records, TodosOptions(query="q"), self.settings(server)
            )
        self.assertTrue(report.summary().splitlines()[1].startswith("- High thing"))

    def test_remindctl_summary_says_added_and_reports_failures_in_the_counts(
        self,
    ) -> None:
        report = TodosReport(
            sink="remindctl-ssh",
            added=[ActionItem("T", None, "", "m", "high")],
            settled=DrainResult(0, 1, 1),
        )
        lines = report.summary().splitlines()
        self.assertEqual(lines[0], "Inbox: 1 action added to Reminders")
        self.assertEqual(lines[-1], "Also: 1 reminder(s) failed, 1 queued for retry")

    def test_dry_run_summary_is_marked(self) -> None:
        report = TodosReport(added=[ActionItem("T", None, "", "m", "high")])
        self.assertTrue(report.summary(dry_run=True).startswith("[dry run] Inbox:"))

    def test_sensitive_stubs_never_reach_the_model_and_make_only_content_free_todos(
        self,
    ) -> None:
        stubs = [
            {
                "id": "s-otp",
                "from_name": "Acme Login",
                "category": "otp",
                "sensitive": True,
                "internal_date_ms": 3_000,
            },
            {
                "id": "s-stmt",
                "from_name": "Acme Card",
                "category": "bank_statement",
                "sensitive": True,
                "internal_date_ms": 3_100,
            },
            {
                "id": "s-med",
                "from_name": "CityLabs",
                "category": "medical",
                "sensitive": True,
                "internal_date_ms": 3_200,
            },
        ]
        with FakeLLM([self.reply]) as server:
            report = run_todos(
                [*self.records, *stubs], TodosOptions(query="q"), self.settings(server)
            )
            sent = server.chat_calls()[0].body.decode()
        for private in ("s-otp", "s-stmt", "s-med", "Acme", "CityLabs"):
            self.assertNotIn(private, sent)
        titles = [i.title for i in report.added]
        self.assertIn("Review statement from Acme Card", titles)
        self.assertFalse(
            [t for t in titles if "Acme Login" in t or "CityLabs" in t],
            "OTPs and medical mail never become to-dos",
        )
        self.assertEqual(sorted(report.sensitive), ["bank_statement", "medical", "otp"])
        queued = {q["title"]: q for q in read_queue()}
        self.assertEqual(
            queued["Review statement from Acme Card"]["notes"],
            "Sensitive mail: contents not read",
        )
        self.assertIn(
            "3 sensitive (1 OTP, 1 statement, 1 medical)",
            report.summary().splitlines()[-1],
        )
        self.assertTrue(
            {"s-otp", "s-stmt", "s-med"} <= set(load_todo_state().processed_ids)
        )

    def test_a_run_with_only_sensitive_mail_makes_no_model_call(self) -> None:
        stubs = [
            {
                "id": "s-otp",
                "from_name": "Acme Login",
                "category": "otp",
                "sensitive": True,
                "internal_date_ms": 1,
            }
        ]
        with FakeLLM(["[]"]) as server:
            report = run_todos(stubs, TodosOptions(query="q"), self.settings(server))
            self.assertEqual(server.requests, [])
        self.assertEqual((report.added, report.sensitive), ([], ["otp"]))
        self.assertEqual(load_todo_state().processed_ids, ["s-otp"])

    def test_remindctl_sink_needs_a_host_before_any_model_call(self) -> None:
        with FakeLLM([self.reply]) as server:
            with self.assertRaises(IrisMailError):
                run_todos(
                    self.records,
                    TodosOptions(query="q", sink="remindctl-ssh"),
                    self.settings(server),
                )
            self.assertEqual(server.requests, [])


if __name__ == "__main__":
    unittest.main()

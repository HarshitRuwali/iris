"""The writer: strict JSON validation, dedupe, supersede, watermark, refusal of secrets."""

import json
import sys
import unittest
from pathlib import Path

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory import Memory, ValidationError
from iris_memory.distill import (
    DistillError,
    check_op,
    distill,
    parse_reply,
)
from iris_memory.models import ModelError
from support import FakeClient, MemoryCase


def op(**fields):
    base = {
        "op": "create",
        "type": "preference",
        "name": "coffee-order",
        "description": "Drinks a flat white",
        "body": "The owner drinks a flat white, no sugar.",
        "reason": "stated by the owner",
    }
    base.update(fields)
    base = {k: v for k, v in base.items() if v is not None}
    return base


def reply(*ops):
    return json.dumps({"operations": list(ops)})


class ParseTest(unittest.TestCase):
    def test_empty_list_and_fenced_reply(self):
        self.assertEqual(parse_reply('{"operations": []}'), [])
        self.assertEqual(parse_reply('```json\n{"operations": []}\n```'), [])

    def test_whole_reply_is_rejected_when_not_strict(self):
        for text in (
            "sure! here you go",
            "[]",
            '{"ops": []}',
            '{"operations": [], "extra": 1}',
            '{"operations": "none"}',
            'Here: {"operations": []}',
            json.dumps({"operations": [op()] * 11}),
        ):
            with self.assertRaises(DistillError, msg=text):
                parse_reply(text)

    def test_valid_op(self):
        parsed = check_op(op(name="Coffee Order"))
        self.assertEqual(
            (parsed.op, parsed.name, parsed.target), ("create", "coffee-order", "")
        )

    def test_invalid_ops(self):
        bad = [
            op(op="delete"),
            op(type="secret"),
            op(name=""),
            op(description=""),
            op(description="x" * 161),
            op(description="two\nlines"),
            op(body=""),
            op(body="b" * 4001),
            op(reason=""),
            op(reason="no"),
            op(op="update", target=None),
            op(op="supersede", target=""),
            op(extra="field"),
            op(name=5),
            "not an object",
        ]
        for raw in bad:
            with self.assertRaises(ValidationError, msg=raw):
                check_op(raw)


class DistillTest(MemoryCase):
    def setUp(self):
        super().setUp()
        self.clock.stamp = "2026-11-26T09:00:00Z"
        self.memory.log_episode("voice", "I always have a flat white", "noted")
        self.clock.stamp = "2026-11-26T09:05:00Z"
        self.memory.log_episode("voice", "what time is it", "9:05")

    def run_distill(self, *replies, **kw):
        client = FakeClient(*replies)
        return distill(self.memory, client, since="2026-11-26T00:00:00Z", **kw), client

    def test_create_and_prompt_contents(self):
        self.memory.log_episode(
            "skill:mail", "read my mail", "a bank statement from ACME"
        )
        result, client = self.run_distill(reply(op()))
        self.assertEqual([o.status for o in result.outcomes], ["applied"])
        fact = self.store.active_by_name("coffee-order")
        self.assertEqual(fact.type, "preference")
        self.assertTrue(
            fact.source.startswith("distill:2026-11-26T09:00:00Z: stated by the owner")
        )
        system, user = client.calls[0]
        self.assertIn("flat white", user)
        self.assertNotIn("bank statement", user)
        self.assertIn("Current profile", user)
        self.assertIn("transient", system)

    def test_duplicate_by_name_and_by_recall_is_skipped(self):
        self.memory.remember(
            "preference",
            "coffee-order",
            "d",
            "The owner drinks a flat white, no sugar.",
            "x",
        )
        result, _ = self.run_distill(
            reply(
                op(),
                op(
                    name="a-different-name",
                    description="Drinks a flat white",
                    body="the owner drinks a flat white no sugar",
                ),
            )
        )
        self.assertEqual([o.status for o in result.outcomes], ["skipped", "skipped"])
        self.assertEqual(len(self.store.list_facts()), 1)

    def test_same_name_new_content_supersedes(self):
        old = self.memory.remember(
            "preference", "coffee-order", "d", "Drinks black coffee.", "x"
        )
        result, _ = self.run_distill(reply(op()))
        self.assertEqual(result.outcomes[0].status, "applied")
        self.assertFalse(self.store.get_fact(old.id).active)
        self.assertEqual(
            self.store.get_fact(old.id).superseded_by,
            self.store.active_by_name("coffee-order").id,
        )

    def test_supersede_with_target_and_update_in_place(self):
        old = self.memory.remember("device", "lamp-look", "d", "cold white", "x")
        keep = self.memory.remember("user", "likes-tea", "d", "likes green tea", "x")
        result, _ = self.run_distill(
            reply(
                op(
                    op="supersede",
                    type="device",
                    name="lamp-look",
                    target="lamp-look",
                    body="warm",
                    description="warm look",
                ),
                op(
                    op="update",
                    type="user",
                    name="ignored",
                    target="likes-tea",
                    body="likes green tea and jasmine",
                    description="tea",
                ),
            )
        )
        self.assertEqual([o.status for o in result.outcomes], ["applied", "applied"])
        self.assertFalse(self.store.get_fact(old.id).active)
        self.assertEqual(self.store.active_by_name("lamp-look").body, "warm")
        self.assertEqual(
            self.store.get_fact(keep.id).body, "likes green tea and jasmine"
        )
        self.assertTrue(self.store.get_fact(keep.id).active)

    def test_unknown_target_and_invalid_op_do_not_stop_the_rest(self):
        result, _ = self.run_distill(
            reply(
                op(op="update", target="nothing-here"),
                op(type="bogus"),
                op(name="good-one", body="fine fact"),
            )
        )
        self.assertEqual(
            [o.status for o in result.outcomes], ["rejected", "rejected", "applied"]
        )
        self.assertIsNotNone(self.store.active_by_name("good-one"))

    def test_secret_in_an_operation_is_refused(self):
        result, _ = self.run_distill(
            reply(op(body="the wifi password is hunter2hunter2"))
        )
        self.assertEqual(result.outcomes[0].status, "refused")
        self.assertEqual(self.store.list_facts(), [])

    def test_invalid_reply_changes_nothing_and_keeps_the_watermark(self):
        with self.assertRaises(DistillError):
            distill(self.memory, FakeClient("not json"), since="2026-11-26T00:00:00Z")
        self.assertEqual(self.store.list_facts(), [])
        self.assertIsNone(self.store.get_meta("distill_since"))

    def test_model_failure_is_a_clear_error_and_keeps_the_watermark(self):
        with self.assertRaisesRegex(ModelError, "queue down"):
            distill(
                self.memory,
                FakeClient(ModelError("queue down")),
                since="2026-11-26T00:00:00Z",
            )
        self.assertIsNone(self.store.get_meta("distill_since"))

    def test_watermark_advances_and_no_new_episodes_means_no_model_call(self):
        client = FakeClient(reply())
        first = distill(self.memory, client)
        self.assertEqual(first.episodes, 2)
        self.assertEqual(self.store.get_meta("distill_since"), "2026-11-26T09:05:00Z")
        second = distill(self.memory, client)
        self.assertEqual(second.episodes, 0)
        self.assertEqual(len(client.calls), 1)
        self.clock.stamp = "2026-11-26T10:00:00Z"
        self.memory.log_episode("voice", "new thing", "ok")
        client.replies.append(reply())
        self.assertEqual(distill(self.memory, client).episodes, 1)

    def test_dry_run_writes_nothing_and_keeps_the_watermark(self):
        result, _ = self.run_distill(reply(op()), dry_run=True)
        self.assertEqual(result.outcomes[0].status, "would apply")
        self.assertEqual(self.store.list_facts(), [])
        self.assertIsNone(self.store.get_meta("distill_since"))

    def test_only_private_episodes_means_no_model_call(self):
        fresh = Memory(type(self.store)(self.dir / "other" / "m.db", now=self.clock))
        fresh.log_episode("skill:calendar", "what is on today", "a meeting with X")
        client = FakeClient()
        self.assertEqual(
            distill(fresh, client, since="2020-01-01T00:00:00Z").episodes, 0
        )
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()

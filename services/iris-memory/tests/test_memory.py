"""Memory API: profile, recall, remember, supersede, forget, episodes, summaries."""

import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory import Memory
from iris_memory.memory import PROFILE_CAP
from support import FakeClient, MemoryCase


class ProfileTest(MemoryCase):
    def test_order_preferences_and_users_first_then_recent(self):
        self.save("a-reference", "reference line", type="reference")
        self.save("b-project", "project line", type="project")
        self.save("c-device", "device line", type="device")
        self.save("d-user", "user line", type="user")
        self.clock.stamp = "2026-11-26T12:00:00Z"
        self.save("e-pref-new", "new preference", type="preference")
        self.clock.stamp = "2026-11-25T12:00:00Z"
        self.save("f-pref-old", "old preference", type="preference")
        lines = self.memory.profile().splitlines()
        self.assertTrue(lines[0].startswith("Iris memory profile (6 facts"))
        names = [line.split()[2].rstrip(":") for line in lines[1:]]
        self.assertEqual(
            names,
            [
                "e-pref-new",
                "f-pref-old",
                "d-user",
                "c-device",
                "b-project",
                "a-reference",
            ],
        )

    def test_one_line_per_fact_without_the_body(self):
        self.save("lamp", "the lamp line", body="SECRET-LOOKING BODY TEXT")
        self.assertNotIn("BODY TEXT", self.memory.profile())

    def test_cap_keeps_the_front_and_says_how_many_are_left(self):
        for i in range(60):
            self.save(f"fact-{i:02d}", "d" * 120, type="reference")
        self.save("must-stay", "the one that must stay", type="preference")
        text = self.memory.profile()
        self.assertLessEqual(len(text.encode()), PROFILE_CAP)
        self.assertIn("must-stay", text.splitlines()[1])
        self.assertRegex(text.splitlines()[-1], r"^- \.\.\. \d+ more, use recall$")

    def test_everything_fits_without_a_tail(self):
        self.save("one", "short")
        self.assertNotIn("more, use recall", self.memory.profile())

    def test_empty_memory(self):
        self.assertTrue(
            self.memory.profile().startswith("Iris memory profile (0 facts")
        )


class RecallTest(MemoryCase):
    def test_fts_only(self):
        self.save("floor-lamp", "the lamp", "warm preset")
        self.save("laptop", "the laptop", "a mac")
        self.assertEqual([f.name for f in self.memory.recall("lamp")], ["floor-lamp"])

    def test_merge_with_semantic_and_dedupe(self):
        lamp = self.save("floor-lamp", "the lamp", "warm preset")
        music = self.save("music", "speaker", "plays spotify")
        other = self.save("other", "unrelated", "nothing here")
        # keyword finds lamp only; semantic finds music and lamp (and an id that is gone)
        self.semantic.hits = [(music.id, 0.9), (lamp.id, 0.8), (9999, 0.7)]
        found = self.memory.recall("lamp", k=5)
        self.assertEqual(sorted(f.name for f in found), ["floor-lamp", "music"])
        self.assertEqual(len({f.id for f in found}), len(found))
        self.assertEqual(found[0].name, "floor-lamp")  # in both lists: ranked first
        self.assertNotIn(other.id, [f.id for f in found])

    def test_semantic_hit_on_superseded_fact_is_dropped(self):
        old = self.save("lamp", "d", "red")
        new = self.memory.supersede(old.id, "device", "lamp", "d", "green", "test")
        self.semantic.hits = [(old.id, 0.99)]
        self.assertEqual([f.id for f in self.memory.recall("colour")], [])
        self.semantic.hits = [(new.id, 0.5)]
        self.assertEqual([f.id for f in self.memory.recall("colour")], [new.id])

    def test_recency_breaks_a_tie(self):
        self.clock.stamp = "2026-06-01T00:00:00Z"
        old = self.save("old-note", "tea", "likes tea")
        self.clock.stamp = "2026-11-26T09:00:00Z"
        new = self.save("new-note", "tea", "likes tea")
        self.assertEqual([f.id for f in self.memory.recall("tea")], [new.id, old.id])

    def test_k_limits_and_empty_query(self):
        for i in range(4):
            self.save(f"tea-{i}", "tea", "tea")
        self.assertEqual(len(self.memory.recall("tea", k=2)), 2)
        self.assertEqual(self.memory.recall(""), [])


class WritingTest(MemoryCase):
    def test_remember_pushes_and_dedupes_identical(self):
        a = self.save("pref", "d", "b")
        again = self.save("pref", "d", "b")
        self.assertEqual(a.id, again.id)
        self.assertEqual(self.semantic.upserts, [a.id])

    def test_remember_same_name_supersedes(self):
        a = self.save("pref", "d", "old")
        b = self.save("pref", "d", "new")
        self.assertNotEqual(a.id, b.id)
        self.assertFalse(self.store.get_fact(a.id).active)
        self.assertEqual(self.semantic.deleted, [a.id])
        self.assertEqual(self.semantic.upserts, [a.id, b.id])

    def test_forget_deletes_locally_and_remotely(self):
        a = self.save("pref")
        self.assertTrue(self.memory.forget(a.id))
        self.assertIsNone(self.store.get_fact(a.id))
        self.assertEqual(self.semantic.deleted, [a.id])
        self.assertFalse(self.memory.forget(a.id))

    def test_without_semantic_everything_still_works(self):
        plain = Memory(self.store)
        fact = plain.remember("user", "alone", "d", "b")
        self.assertEqual([f.id for f in plain.recall("alone")], [fact.id])

    def test_mail_sourced_fact_is_not_sent(self):
        from iris_memory.semantic import sendable

        fact = self.memory.remember("reference", "mail-note", "d", "b", "mail:inbox")
        self.assertFalse(sendable(fact))

    def test_sync_pushes_active_only(self):
        a = self.save("one")
        self.save("two")
        self.memory.forget(a.id)
        self.semantic.upserts.clear()
        self.assertEqual(self.memory.sync(), (1, 0))


class SummaryTest(MemoryCase):
    def local_noon_utc(self, day):
        noon = datetime(day.year, day.month, day.day, 12).astimezone(timezone.utc)
        return noon.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_summarise_day_with_a_model(self):
        day = date(2026, 11, 25)
        self.clock.stamp = self.local_noon_utc(day)
        self.memory.log_episode(
            "voice", "turn the lamp on", "done", [{"skill": "lamp"}]
        )
        self.memory.log_episode("skill:mail", "any mail", "a bank statement from X")
        self.clock.stamp = self.local_noon_utc(date(2026, 11, 26))
        self.memory.log_episode("voice", "other day", "x")
        client = FakeClient("The owner turned the lamp on.")
        memory = Memory(self.store, None, client)
        text = memory.summarise_day(day)
        self.assertEqual(text, "The owner turned the lamp on.")
        self.assertEqual(self.store.get_summary("2026-11-25"), text)
        prompt = client.calls[0][1]
        self.assertIn("turn the lamp on", prompt)
        self.assertNotIn("bank statement", prompt)  # mail never goes to a model
        self.assertNotIn("other day", prompt)
        # a second call reuses the stored summary, force asks the model again
        self.assertEqual(memory.summarise_day("2026-11-25"), text)
        self.assertEqual(len(client.calls), 1)

    def test_day_without_episodes(self):
        client = FakeClient()
        self.assertIsNone(Memory(self.store, None, client).summarise_day("2020-01-01"))
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()

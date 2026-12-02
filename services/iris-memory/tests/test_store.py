"""Store: modes, schema, FTS, supersede chain, delete, episodes."""

import os
import stat
import sys
import unittest
from pathlib import Path

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory import Store, ValidationError
from support import MemoryCase


class ModesTest(MemoryCase):
    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_directory_0700_and_file_0600(self):
        self.assertEqual(self.mode(self.store.path.parent), 0o700)
        self.assertEqual(self.mode(self.store.path), 0o600)

    def test_wal_mode_and_side_files_0600(self):
        self.save("a-fact")
        row = self.store._db.execute("PRAGMA journal_mode").fetchone()
        self.assertEqual(row[0], "wal")
        for suffix in ("-wal", "-shm"):
            side = Path(f"{self.store.path}{suffix}")
            if side.exists():
                self.assertEqual(self.mode(side), 0o600)

    def test_existing_loose_file_is_tightened(self):
        path = self.dir / "loose" / "m.db"
        path.parent.mkdir()
        path.touch(mode=0o644)
        Store(path).close()
        self.assertEqual(self.mode(path), 0o600)

    def test_existing_foreign_directory_is_left_alone(self):
        shared = self.dir / "shared"
        shared.mkdir(mode=0o755)
        os.chmod(shared, 0o755)
        Store(shared / "m.db").close()
        self.assertEqual(self.mode(shared), 0o755)


class FactsTest(MemoryCase):
    def test_add_and_get(self):
        fact = self.store.add_fact(
            "device", "Floor Lamp!", "the lamp", "warm look", "seed"
        )
        self.assertEqual(fact.name, "floor-lamp")
        self.assertTrue(fact.active)
        self.assertEqual(self.store.get_fact(fact.id).body, "warm look")

    def test_validation(self):
        for args in (
            ("nope", "n", "d", "b"),
            ("user", "", "d", "b"),
            ("user", "n", "", "b"),
            ("user", "n", "d", ""),
            ("user", "n", "d" * 201, "b"),
            ("user", "n", "d", "b" * 4001),
        ):
            with self.assertRaises(ValidationError, msg=args):
                self.store.add_fact(*args)

    def test_active_name_is_unique(self):
        self.store.add_fact("user", "same", "d", "b")
        with self.assertRaises(ValidationError):
            self.store.add_fact("user", "Same", "d2", "b2")

    def test_supersede_chain(self):
        first = self.store.add_fact("preference", "lamp", "d", "red")
        second = self.store.supersede_fact(first.id, "preference", "lamp", "d", "green")
        third = self.store.supersede_fact(second.id, "preference", "lamp", "d", "warm")
        old = self.store.get_fact(first.id)
        self.assertFalse(old.active)
        self.assertEqual(old.superseded_by, second.id)
        self.assertEqual(self.store.get_fact(second.id).superseded_by, third.id)
        self.assertEqual(self.store.active_by_name("lamp").id, third.id)
        self.assertEqual([f.id for f in self.store.list_facts()], [third.id])
        self.assertEqual(len(self.store.list_facts(include_inactive=True)), 3)

    def test_failed_supersede_changes_nothing(self):
        a = self.store.add_fact("user", "a", "d", "b")
        self.store.add_fact("user", "taken", "d", "b")
        with self.assertRaises(ValidationError):
            self.store.supersede_fact(a.id, "user", "taken", "d", "b2")
        self.assertTrue(self.store.get_fact(a.id).active)

    def test_supersede_inactive_is_refused(self):
        a = self.store.add_fact("user", "a", "d", "b")
        self.store.supersede_fact(a.id, "user", "a", "d", "b2")
        with self.assertRaises(ValidationError):
            self.store.supersede_fact(a.id, "user", "a", "d", "b3")

    def test_update_in_place(self):
        a = self.store.add_fact("user", "a", "d", "b")
        self.clock.stamp = "2026-11-27T10:00:00Z"
        b = self.store.update_fact(a.id, body="new body")
        self.assertEqual(
            (b.id, b.body, b.updated), (a.id, "new body", "2026-11-27T10:00:00Z")
        )
        self.assertEqual(b.created, "2026-11-26T10:00:00Z")

    def test_delete_keeps_chain_consistent(self):
        a = self.store.add_fact("user", "a", "d", "b")
        b = self.store.supersede_fact(a.id, "user", "a", "d", "b2")
        self.assertTrue(self.store.delete_fact(b.id))
        self.assertIsNone(self.store.get_fact(a.id).superseded_by)
        self.assertFalse(self.store.delete_fact(b.id))


class SearchTest(MemoryCase):
    def test_fts_finds_by_name_description_and_body(self):
        self.store.add_fact(
            "device", "floor-lamp", "the lamp by the sofa", "warm colour preset"
        )
        self.store.add_fact(
            "project", "iris", "voice assistant", "listens for the wake word"
        )
        self.assertEqual(
            [f.name for f in self.store.search_facts("lamp")], ["floor-lamp"]
        )
        self.assertEqual(
            [f.name for f in self.store.search_facts("wake word")], ["iris"]
        )
        self.assertEqual(
            [f.name for f in self.store.search_facts("colours")], ["floor-lamp"]
        )

    def test_fts_follows_updates_deletes_and_inactive(self):
        a = self.store.add_fact("user", "pet", "d", "owns a dog")
        self.assertEqual(len(self.store.search_facts("dog")), 1)
        self.store.update_fact(a.id, body="owns a cat")
        self.assertEqual(self.store.search_facts("dog"), [])
        self.assertEqual(len(self.store.search_facts("cat")), 1)
        b = self.store.supersede_fact(a.id, "user", "pet", "d", "owns a parrot")
        self.assertEqual(self.store.search_facts("cat"), [])
        self.store.delete_fact(b.id)
        self.assertEqual(self.store.search_facts("parrot"), [])

    def test_query_with_only_stopwords_or_symbols(self):
        self.store.add_fact("user", "a", "d", "b")
        self.assertEqual(self.store.search_facts("the and of"), [])
        self.assertEqual(self.store.search_facts('"" ( ) * -'), [])

    def test_special_characters_do_not_break_the_query(self):
        self.store.add_fact("user", "a", "d", "uses NEAR AND OR tokens")
        self.assertEqual(len(self.store.search_facts('tokens" OR (')), 1)


class EpisodesTest(MemoryCase):
    def test_log_recent_and_search(self):
        self.store.add_episode("voice", "turn on the lamp", "done", [{"skill": "lamp"}])
        self.clock.stamp = "2026-11-26T11:00:00Z"
        self.store.add_episode("matrix", "what is the weather", "sunny")
        recent = self.store.recent_episodes(5)
        self.assertEqual([e.origin for e in recent], ["voice", "matrix"])
        self.assertEqual(recent[0].actions, [{"skill": "lamp"}])
        self.assertEqual(self.store.search_episodes("weather")[0].reply, "sunny")
        self.assertEqual(
            self.store.search_episodes("lamp", since="2026-11-26T10:30:00Z"), []
        )
        self.assertEqual(len(self.store.episodes_since("2026-11-26T10:30:00Z")), 1)

    def test_episodes_after_is_oldest_first_by_id_and_limited(self):
        ids = []
        for i in range(5):  # one clock tick: only the id tells them apart
            ids.append(self.store.add_episode("voice", f"said {i}"))
        work = self.store.add_episode("voice", "work said", scope="work")
        got = self.store.episodes_after(ids[1], 2)
        self.assertEqual([e.id for e in got], ids[2:4])
        self.assertEqual([e.id for e in self.store.episodes_after(0, 50)], ids)
        self.assertEqual(self.store.episodes_after(work, 50, ("work", "personal")), [])
        self.assertEqual(
            [e.id for e in self.store.episodes_after(0, 50, ("work",))], [work]
        )

    def test_episode_id_before_a_time_rereads_the_second_it_names(self):
        self.store.now = lambda: "2026-11-26T09:00:00Z"
        a = self.store.add_episode("voice", "a")
        b = self.store.add_episode("voice", "b")
        self.store.now = lambda: "2026-11-26T10:00:00Z"
        c = self.store.add_episode("voice", "c")
        self.assertEqual(self.store.episode_id_before("2026-11-26T09:00:00Z"), a - 1)
        self.assertEqual(self.store.episode_id_before("2026-11-26T09:00:01Z"), c - 1)
        self.assertEqual(self.store.episode_id_before("2026-11-26T10:00:00Z"), c - 1)
        self.assertEqual(self.store.episode_id_before("2026-11-27T00:00:00Z"), c)
        self.assertEqual(self.store.episode_id_before("2020-01-01T00:00:00Z"), a - 1)
        self.assertEqual(
            self.store.episode_id_before("2026-11-26T09:00:00Z", ("work",)), 0
        )
        self.assertLess(a, b)

    def test_summaries_and_meta(self):
        self.store.put_summary("2026-11-25", "a quiet day", 3, "fake")
        self.assertEqual(self.store.get_summary("2026-11-25"), "a quiet day")
        self.assertIsNone(self.store.get_summary("2026-11-24"))
        self.store.set_meta("k", "v")
        self.assertEqual(self.store.get_meta("k"), "v")


if __name__ == "__main__":
    unittest.main()

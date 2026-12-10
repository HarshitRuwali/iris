"""Scopes: work content is forced into the work scope and never read as personal."""

import json
import os
import sqlite3
import sys
import unittest
from datetime import date, datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory import Memory, Store, ValidationError
from iris_memory.distill import distill
from iris_memory.mcp import McpServer
from iris_memory.scope import (
    ScopeError,
    WorkSignals,
    header_is_work,
    normalise,
    site_terms_path,
)
from iris_memory.semantic import Semantic, fact_path
from support import FakeClient, MemoryCase, StubServer

OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL CHECK (type IN ('user','preference','project','device','reference')),
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  body TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  created TEXT NOT NULL,
  updated TEXT NOT NULL,
  superseded_by INTEGER REFERENCES facts(id) ON DELETE SET NULL,
  active INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS facts_active_name ON facts(name) WHERE active = 1;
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
  date TEXT PRIMARY KEY,
  summary TEXT NOT NULL,
  created TEXT NOT NULL,
  episodes INTEGER NOT NULL DEFAULT 0,
  model TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def tool(server, name, /, **arguments):
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    return server.handle(message)["result"]


class SignalsTest(MemoryCase):
    def write_terms(self, *terms):
        self.terms_file.write_text(json.dumps({"generated_at": "x", "terms": terms}))

    def test_header_first_word_after_the_arrow(self):
        for text in (
            "=> work",
            "=> work: check the deploy",
            "  => WORK",
            '"=> work: x"',
            "`=> work`",
            "=> 'work'",
            "answer\n=> work\nthe rest",
        ):
            self.assertTrue(header_is_work(text), text)
        for text in (
            "=> workflow",
            "=> hermes: do work",
            "=> answer\nwork",
            "work => answer",
            "=>",
            "no header",
        ):
            self.assertFalse(header_is_work(text), text)

    def test_site_terms_and_normalisation(self):
        signals = WorkSignals(self.terms_file)  # the file does not exist
        for text in (
            "the acmecorp deploy",
            "Acme Corp standup",
            "acme-corp",
            "ACME_CORP",
            "acme   corp",
        ):
            self.assertTrue(signals.is_work(text), text)
        self.assertFalse(signals.is_work("the lamp is warm"))
        self.assertEqual(normalise("Acme-Corp_X  y"), "acme corp x y")

    def test_site_file_format_path_and_rereading(self):
        site = self.dir / "site-terms"
        signals = WorkSignals(self.terms_file, site_path=site)
        self.assertFalse(signals.is_work("acmecorp"))  # missing file: no terms
        self.assertEqual(signals.terms(), ())
        site.write_text("# a comment\n\n   \n  Initech-Ltd  \n#acmecorp\nabc\n")
        self.assertEqual(signals.terms(), ("initech ltd", "abc"))  # no minimum length
        self.assertTrue(signals.is_work("the Initech_Ltd audit"))
        self.assertFalse(signals.is_work("acmecorp"))  # a comment line
        self.assertFalse(signals.is_work("a lamp"))  # no empty term matches all
        site.write_text("globex\n")  # reread when it changes
        self.assertTrue(signals.is_work("globex"))
        self.assertFalse(signals.is_work("initech ltd"))
        # the site terms stay while the generated file is bad
        self.terms_file.write_text("not json")
        self.assertTrue(signals.is_work("globex"))
        # unreadable (a folder) counts as missing and is logged
        site.unlink()
        site.mkdir()
        with self.assertLogs("iris-memory", "WARNING"):
            self.assertEqual(signals.terms(), ())
        # the path: IRIS_SITE_WORK_TERMS, else the XDG config folder, else ~/.config
        env = {"IRIS_SITE_WORK_TERMS": str(site)}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(site_terms_path(), site)
        xdg = {"XDG_CONFIG_HOME": str(self.dir / "xdg")}
        with mock.patch.dict(os.environ, xdg):
            os.environ.pop("IRIS_SITE_WORK_TERMS")
            self.assertEqual(site_terms_path(), self.dir / "xdg/iris/work-terms")
            os.environ.pop("XDG_CONFIG_HOME")
            os.environ["HOME"] = str(self.dir / "home")
            self.assertEqual(
                site_terms_path(), self.dir / "home/.config/iris/work-terms"
            )

    def test_terms_file_terms_hyphens_and_minimum_length(self):
        self.write_terms("Billing-API", "tiny", "a b", 5, "authsessionlist")
        signals = WorkSignals(self.terms_file)
        self.assertTrue(signals.is_work("the billing api job"))
        self.assertTrue(signals.is_work("billing_api"))
        self.assertTrue(signals.is_work("AuthSessionList"))
        self.assertFalse(signals.is_work("a tiny note"))  # under 5 characters
        self.assertEqual(
            sorted(signals.terms()),
            ["acme corp", "acmecorp", "authsessionlist", "billing api"],
        )

    def test_terms_file_is_reread_when_it_changes(self):
        signals = WorkSignals(self.terms_file)
        self.assertFalse(signals.is_work("linear tracking"))
        self.write_terms("linear tracking")
        self.assertTrue(signals.is_work("linear tracking"))
        self.terms_file.write_text("not json")  # a broken file keeps the site terms
        self.assertFalse(signals.is_work("linear tracking"))
        self.assertTrue(signals.is_work("acmecorp"))

    def test_resolve_never_lowers_the_scope(self):
        signals = WorkSignals(self.terms_file)
        self.assertEqual(signals.resolve("personal", "a lamp"), "personal")
        self.assertEqual(signals.resolve("work", "a lamp"), "work")
        self.assertEqual(signals.resolve("personal", "acmecorp"), "work")
        with self.assertRaises(ScopeError):
            signals.resolve("all", "x")


class WritersTest(MemoryCase):
    def test_fact_defaults_to_personal_and_can_be_asked_into_work(self):
        self.assertEqual(self.save("lamp").scope, "personal")
        asked = self.memory.remember("project", "deploy", "d", "b", "t", scope="work")
        self.assertEqual(asked.scope, "work")

    def test_a_work_term_forces_a_fact_into_work(self):
        for field in ("name", "description", "body"):
            args = {"name": "n-" + field, "description": "d", "body": "b"}
            args[field] = args[field] + " acmecorp"
            fact = self.memory.remember(
                "project", args["name"], args["description"], args["body"], "t"
            )
            self.assertEqual(fact.scope, "work", field)

    def test_a_work_header_forces_a_fact_into_work(self):
        fact = self.memory.remember(
            "project", "routing", "d", "the reply began\n=> work: check CI", "t"
        )
        self.assertEqual(fact.scope, "work")

    def test_terms_file_forces_scope(self):
        self.terms_file.write_text(json.dumps({"terms": ["billing api"]}))
        fact = self.memory.remember("project", "x", "the billing-api run", "b", "t")
        self.assertEqual(fact.scope, "work")

    def test_episode_scope(self):
        log = self.memory.log_episode
        plain = log("voice", "lamp on", "done")
        flagged = log("voice", "standup notes", "ok", work=True)
        termed = log("voice", "open the AcmeCorp board", "ok")
        header = log("voice", "check CI", "=> work: running")
        action = log("voice", "go", "ok", [{"skill": "acme-corp"}])
        origin = log("t3:acmecorp", "hello", "hi")
        scopes = {e.id: e.scope for e in self.memory.recent(50, include_work=True)}
        self.assertEqual(scopes[plain], "personal")
        for ident in (flagged, termed, header, action, origin):
            self.assertEqual(scopes[ident], "work", ident)

    def test_names_are_unique_per_scope(self):
        personal = self.memory.remember("project", "plan", "d", "personal text", "t")
        work = self.memory.remember(
            "project", "plan", "d", "acmecorp plan", "t", scope="work"
        )
        self.assertNotEqual(personal.id, work.id)
        self.assertTrue(self.store.get_fact(personal.id).active)
        self.assertEqual(self.store.active_by_name("plan").id, personal.id)
        self.assertEqual(self.store.active_by_name("plan", "work").id, work.id)
        newer = self.memory.remember("project", "plan", "d", "acmecorp v2", "t")
        self.assertEqual(self.store.get_fact(work.id).superseded_by, newer.id)
        self.assertEqual(newer.scope, "work")
        self.assertTrue(self.store.get_fact(personal.id).active)

    def test_supersede_and_update_never_move_work_back(self):
        work = self.memory.remember("project", "w", "d", "b", "t", scope="work")
        newer = self.memory.supersede(work.id, "project", "w", "d", "plain text", "t")
        self.assertEqual(newer.scope, "work")
        self.assertEqual(self.memory.update(newer.id, body="still plain").scope, "work")

    def test_update_and_supersede_with_work_text_move_a_personal_fact(self):
        fact = self.save("note", body="plain")
        moved = self.memory.update(fact.id, body="about acmecorp now")
        self.assertEqual((moved.id, moved.scope), (fact.id, "work"))
        self.assertIn(
            (fact.id, "personal"), self.semantic.scoped_deleted
        )  # the old chunk leaves the personal index
        other = self.save("other", body="plain")
        newer = self.memory.supersede(
            other.id, "reference", "other", "d", "acme corp deploy", "t"
        )
        self.assertEqual(newer.scope, "work")
        self.assertEqual(self.store.list_facts(), [])

    def test_a_scope_clash_on_update_is_a_validation_error(self):
        self.memory.remember("project", "n", "d", "work text", "t", scope="work")
        fact = self.save("n", body="plain")
        with self.assertRaises(ValidationError):
            self.memory.update(fact.id, body="acmecorp")

    def test_a_bad_scope_is_refused(self):
        with self.assertRaises(ScopeError):
            self.memory.remember("project", "n", "d", "b", "t", scope="all")
        with self.assertRaises(ScopeError):
            self.memory.recall("lamp", scope="all")


class ReadersTest(MemoryCase):
    def setUp(self):
        super().setUp()
        self.personal = self.save("lamp-look", "warm lamp", "warm for the evening")
        self.work = self.memory.remember(
            "project", "lamp-rollout", "lamp rollout at acmecorp", "lamp stock", "t"
        )
        self.memory.log_episode("voice", "lamp on", "done")
        self.memory.log_episode("voice", "lamp budget at acmecorp", "noted")

    def test_profile_is_personal_by_default(self):
        text = self.memory.profile()
        self.assertIn("lamp-look", text)
        self.assertNotIn("lamp-rollout", text)
        self.assertNotIn("acmecorp", text)
        self.assertTrue(text.startswith("Iris memory profile (1 facts"))

    def test_profile_work_and_both(self):
        work = self.memory.profile(scope="work")
        self.assertIn("lamp-rollout", work)
        self.assertNotIn("lamp-look", work)
        self.assertTrue(work.startswith("Iris work memory profile (1 facts"))
        both = self.memory.profile(include_work=True)
        self.assertIn("- [work] [project] lamp-rollout", both)
        self.assertIn("- [reference] lamp-look", both)

    def test_recall_is_personal_by_default(self):
        self.assertEqual([f.name for f in self.memory.recall("lamp")], ["lamp-look"])
        self.assertEqual(
            [f.name for f in self.memory.recall("lamp", scope="work")],
            ["lamp-rollout"],
        )
        both = self.memory.recall("lamp", include_work=True)
        self.assertEqual(sorted(f.name for f in both), ["lamp-look", "lamp-rollout"])

    def test_episodes_are_personal_by_default(self):
        self.assertEqual([e.said for e in self.memory.recent(10)], ["lamp on"])
        self.assertEqual(
            [e.said for e in self.memory.recent(10, scope="work")],
            ["lamp budget at acmecorp"],
        )
        self.assertEqual(
            [e.said for e in self.memory.search_episodes("lamp")], ["lamp on"]
        )
        self.assertEqual(
            [e.said for e in self.memory.search_episodes("lamp", scope="work")],
            ["lamp budget at acmecorp"],
        )
        self.assertEqual(len(self.memory.recent(10, include_work=True)), 2)

    def test_store_readers_default_to_personal(self):
        self.assertEqual([f.name for f in self.store.list_facts()], ["lamp-look"])
        self.assertEqual(
            [f.name for f in self.store.search_facts("lamp")], ["lamp-look"]
        )
        self.assertEqual(len(self.store.recent_episodes()), 1)

    def test_semantic_hit_for_a_work_fact_is_dropped_from_personal_recall(self):
        self.semantic.hits = [(self.work.id, 0.9)]  # a leaky backend
        found = self.memory.recall("rollout")
        self.assertEqual(found, [])
        self.semantic.work_hits = [(self.work.id, 0.9)]
        self.assertEqual(
            [f.id for f in self.memory.recall("rollout", scope="work")], [self.work.id]
        )

    def test_a_search_asks_each_index_separately(self):
        self.memory.recall("lamp")
        self.memory.recall("lamp", scope="work")
        self.memory.recall("lamp", include_work=True)
        self.assertEqual(
            [scope for _, scope in self.semantic.queries],
            ["personal", "work", "personal", "work"],
        )

    def test_export_is_personal_by_default(self):
        from iris_memory.exporter import export_markdown

        self.assertNotIn("lamp-rollout", export_markdown(self.memory))
        self.assertIn("lamp-rollout", export_markdown(self.memory, scope="work"))


class SemanticScopeTest(MemoryCase):
    def test_facts_go_to_their_scope_project(self):
        self.save("lamp")
        self.memory.remember("project", "w", "d", "acmecorp", "t")
        self.assertEqual(self.semantic.scoped, [(1, "personal"), (2, "work")])

    def test_forget_and_supersede_delete_from_the_right_index(self):
        work = self.memory.remember("project", "w", "d", "acmecorp", "t")
        self.memory.forget(work.id)
        self.assertEqual(self.semantic.scoped_deleted, [(work.id, "work")])
        first = self.memory.remember("project", "x", "d", "acmecorp a", "t")
        self.memory.remember("project", "x", "d", "acmecorp b", "t")
        self.assertEqual(self.semantic.scoped_deleted[-1], (first.id, "work"))

    def test_sync_pushes_both_scopes(self):
        self.save("lamp")
        self.memory.remember("project", "w", "d", "acmecorp", "t")
        self.semantic.scoped.clear()
        self.assertEqual(self.memory.sync(), (2, 0))
        self.assertEqual(
            sorted(s for _, s in self.semantic.scoped), ["personal", "work"]
        )

    def test_client_uses_one_project_per_scope_and_filters_by_path(self):
        def handler(method, path, headers, body):
            if path == "/memory/search":
                return 200, {
                    "chunks": [
                        {"file_path": "iris/facts/1.md", "score": 0.9},
                        {"file_path": "iris-work/facts/2.md", "score": 0.8},
                        {"file_path": "other/facts/3.md", "score": 0.7},
                    ]
                }
            return 200, {}

        stub = StubServer(handler)
        self.addCleanup(stub.close)
        client = Semantic(stub.url)
        self.assertEqual(client.search("lamp", 5), [(1, 0.9)])
        self.assertEqual(client.search("lamp", 5, "work"), [(2, 0.8)])
        searches = [r[3] for r in stub.requests]
        self.assertEqual([b["project"] for b in searches], ["iris", "iris-work"])
        self.assertTrue(all(b["agent_id"] == "iris" for b in searches))
        personal = self.save("lamp")
        work = self.memory.remember("project", "w", "d", "acmecorp", "t")
        self.assertEqual(fact_path(personal.id), f"iris/facts/{personal.id}.md")
        self.assertEqual(fact_path(work.id, "work"), f"iris-work/facts/{work.id}.md")
        self.assertTrue(client.upsert(personal))
        self.assertTrue(client.upsert(work))
        self.assertTrue(client.delete(work.id, "work"))
        stored = [r[3] for r in stub.requests[2:]]
        self.assertEqual(
            [(b["project"], b["file_path"].split("/")[0]) for b in stored],
            [("iris", "iris"), ("iris-work", "iris-work"), ("iris-work", "iris-work")],
        )
        self.assertEqual(stored[1]["tags"], ["project", "work"])


class DistillScopeTest(MemoryCase):
    def op(self, **fields):
        base = {
            "op": "create",
            "type": "project",
            "name": "a-fact",
            "description": "d",
            "body": "b",
            "reason": "stated",
        }
        base.update(fields)
        return json.dumps({"operations": [base]})

    def setUp(self):
        super().setUp()
        self.clock.stamp = "2026-11-26T09:00:00Z"
        self.memory.log_episode("voice", "I like flat whites", "noted")
        self.clock.stamp = "2026-11-26T09:05:00Z"
        self.memory.log_episode("voice", "the acmecorp release is on friday", "ok")
        self.memory.log_episode("voice", "ship it", "=> work: shipping")
        self.since = "2026-11-26T00:00:00Z"

    def test_work_episodes_never_reach_the_personal_pass(self):
        client = FakeClient(self.op(name="coffee", body="flat white"))
        result = distill(self.memory, client, self.since)
        self.assertEqual(result.episodes, 1)
        prompt = client.calls[0][1]
        self.assertIn("flat whites", prompt)
        self.assertNotIn("acmecorp", prompt)
        self.assertNotIn("shipping", prompt)
        self.assertEqual(self.store.list_facts(scopes=("work",)), [])
        self.assertEqual(self.store.active_by_name("coffee").scope, "personal")

    def test_only_work_episodes_means_no_personal_model_call(self):
        self.store._db.execute("DELETE FROM episodes WHERE scope='personal'")
        client = FakeClient()
        result = distill(self.memory, client, self.since)
        self.assertEqual((result.episodes, client.calls), (0, []))

    def test_personal_pass_cannot_write_work_text_into_personal(self):
        client = FakeClient(self.op(name="rel", body="the acmecorp release"))
        distill(self.memory, client, self.since)
        self.assertEqual(self.store.list_facts(), [])
        self.assertEqual(self.store.active_by_name("rel", "work").scope, "work")

    def test_work_pass_reads_work_and_writes_work_only(self):
        self.memory.remember(
            "project", "known", "a work fact", "acmecorp", "t", scope="work"
        )
        client = FakeClient(self.op(name="release", body="release on friday"))
        result = distill(self.memory, client, self.since, scope="work")
        self.assertEqual(result.episodes, 2)
        prompt = client.calls[0][1]
        self.assertIn("acmecorp release", prompt)
        self.assertNotIn("flat whites", prompt)
        self.assertIn("known", prompt)  # the work profile, not the personal one
        self.assertEqual(self.store.active_by_name("release", "work").scope, "work")
        self.assertIsNone(self.store.active_by_name("release"))
        self.assertIsNotNone(self.store.get_meta("distill_last_id:work"))
        self.assertIsNone(self.store.get_meta("distill_last_id"))

    def test_work_pass_prompt_has_no_personal_profile(self):
        self.save("coffee", "flat white")
        client = FakeClient('{"operations": []}')
        distill(self.memory, client, self.since, scope="work")
        self.assertNotIn("coffee", client.calls[0][1])


class SummaryScopeTest(MemoryCase):
    def local_noon_utc(self, day):
        noon = datetime(day.year, day.month, day.day, 12).astimezone(timezone.utc)
        return noon.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_personal_and_work_summaries_are_separate(self):
        day = date(2026, 11, 25)
        self.clock.stamp = self.local_noon_utc(day)
        self.memory.log_episode("voice", "turn the lamp on", "done")
        self.memory.log_episode("voice", "acmecorp standup", "noted")
        client = FakeClient("Lamp was turned on.", "A work standup happened.")
        memory = Memory(self.store, None, client, WorkSignals(self.terms_file))
        self.assertEqual(memory.summarise_day(day), "Lamp was turned on.")
        self.assertEqual(self.store.get_summary("2026-11-25"), "Lamp was turned on.")
        self.assertEqual(
            self.store.get_summary("2026-11-25", "work"), "A work standup happened."
        )
        personal_prompt, work_prompt = (c[1] for c in client.calls)
        self.assertIn("lamp", personal_prompt)
        self.assertNotIn("standup", personal_prompt)
        self.assertIn("standup", work_prompt)
        self.assertNotIn("lamp", work_prompt)
        self.assertIn("work log", client.calls[1][0])
        self.assertEqual(
            self.store.list_summaries(), [("2026-11-25", "Lamp was turned on.")]
        )
        self.assertEqual(
            self.store.list_summaries(("work",)),
            [("2026-11-25", "A work standup happened.")],
        )

    def test_a_scope_can_be_run_alone(self):
        day = date(2026, 11, 25)
        self.clock.stamp = self.local_noon_utc(day)
        self.memory.log_episode("voice", "acmecorp standup", "noted")
        client = FakeClient("A work standup happened.")
        memory = Memory(self.store, None, client, WorkSignals(self.terms_file))
        self.assertEqual(
            memory.summarise_day(day, scope="work"), "A work standup happened."
        )
        self.assertIsNone(memory.summarise_day(day, scope="personal"))
        self.assertEqual(len(client.calls), 1)


class MigrationTest(unittest.TestCase):
    def make_old_db(self, path):
        db = sqlite3.connect(path)  # nosafe: SAFE401
        db.executescript(OLD_SCHEMA)
        db.execute(
            "INSERT INTO facts(type,name,description,body,source,created,updated)"
            " VALUES ('device','lamp','the lamp','warm','seed','2026-11-01T00:00:00Z',"
            "'2026-11-01T00:00:00Z')"
        )
        db.execute(
            "INSERT INTO facts(type,name,description,body,source,created,updated,active)"
            " VALUES ('device','lamp','the lamp','cool','seed','2026-10-01T00:00:00Z',"
            "'2026-10-01T00:00:00Z',0)"
        )
        db.execute(
            "INSERT INTO episodes(ts,origin,said,reply) VALUES"
            " ('2026-11-02T00:00:00Z','voice','lamp on','done')"
        )
        db.execute(
            "INSERT INTO daily_summaries(date,summary,created,episodes,model) VALUES"
            " ('2026-11-01','a quiet day','2026-11-02T03:30:00Z',3,'fake')"
        )
        db.execute("INSERT INTO meta(key,value) VALUES ('distill_since','2026-11-02')")
        db.commit()
        db.close()

    def test_an_old_database_becomes_personal(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m" / "memory.db"
            path.parent.mkdir()
            self.make_old_db(path)
            store = Store(path)
            try:
                fact = store.active_by_name("lamp")
                self.assertEqual((fact.body, fact.scope), ("warm", "personal"))
                self.assertEqual(len(store.list_facts(include_inactive=True)), 2)
                self.assertEqual(store.list_facts(scopes=("work",)), [])
                self.assertEqual(
                    [e.scope for e in store.recent_episodes()], ["personal"]
                )
                self.assertEqual(store.get_summary("2026-11-01"), "a quiet day")
                self.assertIsNone(store.get_summary("2026-11-01", "work"))
                self.assertEqual(store.get_meta("distill_since"), "2026-11-02")
                # the old index (unique per name) is replaced by one per scope
                work = store.add_fact("device", "lamp", "d", "b", "t", "work")
                self.assertEqual(work.scope, "work")
                self.assertEqual(store.search_facts("warm")[0].id, fact.id)
                store.put_summary("2026-11-01", "work day", 1, "m", "work")
                self.assertEqual(store.get_summary("2026-11-01"), "a quiet day")
                tables = {
                    r[0] for r in store._db.execute("SELECT name FROM sqlite_master")
                }
                self.assertNotIn("daily_summaries_old", tables)
                self.assertNotIn("facts_active_name", tables)
            finally:
                store.close()
            again = Store(path)  # a second open changes nothing
            try:
                self.assertEqual(len(again.list_facts(scopes=("personal", "work"))), 2)
            finally:
                again.close()


class McpScopeTest(MemoryCase):
    def setUp(self):
        super().setUp()
        self.server = McpServer(self.memory, env={"IRIS_MEMORY_MCP_WRITE": "1"})
        self.save("lamp-look", "warm lamp")
        self.memory.remember(
            "project", "lamp-rollout", "lamp rollout", "lamp stock", "t", scope="work"
        )
        self.memory.log_episode("voice", "lamp on", "done")
        self.memory.log_episode("voice", "lamp budget", "noted", work=True)

    def text(self, tool_name, /, **arguments):
        result = tool(self.server, tool_name, **arguments)
        self.assertFalse(result["isError"], result)
        return result["content"][0]["text"]

    def test_schema_offers_scope_defaulting_to_personal(self):
        from iris_memory.mcp import TOOLS

        for entry in TOOLS:
            scope = entry["inputSchema"]["properties"]["scope"]
            self.assertEqual(scope["enum"], ["personal", "work"], entry["name"])
            self.assertEqual(scope["default"], "personal", entry["name"])

    def test_reads_default_to_personal(self):
        self.assertIn("lamp-look", self.text("memory_profile"))
        self.assertNotIn("lamp-rollout", self.text("memory_profile"))
        recall = self.text("memory_recall", query="lamp")
        self.assertIn("lamp-look", recall)
        self.assertNotIn("rollout", recall)
        episodes = self.text("memory_episodes", n=10)
        self.assertIn("lamp on", episodes)
        self.assertNotIn("budget", episodes)
        found = self.text("memory_episodes", query="lamp")
        self.assertNotIn("budget", found)

    def test_explicit_work_scope_reads_work(self):
        self.assertIn("lamp-rollout", self.text("memory_profile", scope="work"))
        self.assertNotIn("lamp-look", self.text("memory_profile", scope="work"))
        self.assertIn("rollout", self.text("memory_recall", query="lamp", scope="work"))
        self.assertIn("budget", self.text("memory_episodes", n=10, scope="work"))
        self.assertIn(
            "budget", self.text("memory_episodes", query="lamp", scope="work")
        )

    def test_remember_defaults_to_personal_and_work_text_is_forced(self):
        saved = self.text(
            "memory_remember", type="project", name="a", description="d", body="b"
        )
        self.assertNotIn("work", saved)
        self.assertEqual(self.store.active_by_name("a").scope, "personal")
        forced = self.text(
            "memory_remember",
            type="project",
            name="b",
            description="d",
            body="the acmecorp deploy",
        )
        self.assertIn("(work scope)", forced)
        self.assertEqual(self.store.active_by_name("b", "work").scope, "work")
        asked = self.text(
            "memory_remember",
            type="project",
            name="c",
            description="d",
            body="b",
            scope="work",
        )
        self.assertIn("(work scope)", asked)

    def test_a_bad_scope_is_a_tool_error(self):
        for name, args in (
            ("memory_profile", {}),
            ("memory_recall", {"query": "x"}),
            ("memory_episodes", {}),
            (
                "memory_remember",
                {"type": "user", "name": "x", "description": "d", "body": "b"},
            ),
        ):
            result = tool(self.server, name, scope="all", **args)
            self.assertTrue(result["isError"], name)
            self.assertIn("scope must be one of", result["content"][0]["text"])


class CliScopeTest(MemoryCase):
    def run_cli(self, *argv):
        import contextlib
        import importlib

        cli = importlib.import_module("iris_memory_cli")
        out = StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--db", str(self.store.path), "--no-semantic", *argv])
        return code, out.getvalue()

    def test_readers_default_to_personal_and_scope_work_shows_work(self):
        self.save("lamp-look", "warm lamp")
        self.memory.remember(
            "project", "lamp-rollout", "lamp rollout", "lamp stock", "t", scope="work"
        )
        self.memory.log_episode("voice", "lamp on", "done")
        self.memory.log_episode("voice", "lamp budget", "noted", work=True)
        _, profile = self.run_cli("profile")
        self.assertNotIn("rollout", profile)
        _, work = self.run_cli("profile", "--scope", "work")
        self.assertIn("lamp-rollout", work)
        _, recall = self.run_cli("recall", "lamp")
        self.assertNotIn("rollout", recall)
        _, recall = self.run_cli("recall", "lamp", "--scope", "work")
        self.assertIn("rollout", recall)
        _, episodes = self.run_cli("episodes")
        self.assertNotIn("budget", episodes)
        _, episodes = self.run_cli("episodes", "--scope", "work")
        self.assertIn("budget", episodes)

    def test_writers(self):
        _, out = self.run_cli(
            "remember",
            "--type",
            "project",
            "--name",
            "x",
            "--description",
            "d",
            "--body",
            "the acmecorp deploy",
        )
        self.assertIn("(work scope)", out)
        self.run_cli("log", "--origin", "voice", "--said", "standup", "--work")
        self.run_cli("log", "--origin", "voice", "--said", "lamp on")
        self.assertEqual([e.said for e in self.memory.recent(5)], ["lamp on"])
        self.assertEqual(
            [e.said for e in self.memory.recent(5, scope="work")], ["standup"]
        )

    def test_scope_choices_are_checked(self):
        with self.assertRaises(SystemExit):
            self.run_cli("profile", "--scope", "all")


if __name__ == "__main__":
    unittest.main()

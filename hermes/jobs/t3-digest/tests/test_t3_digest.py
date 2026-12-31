"""Tests for t3_digest.py: fake T3 answers only, no real network (the one HTTP test talks to a
server started on 127.0.0.1 inside the test). Run: python3 -I hermes/jobs/t3-digest/tests/test_t3_digest.py
"""

import concurrent.futures
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import ClassVar

HERE = pathlib.Path(__file__).resolve().parent
# The owner's always-work file, a made-up organisation in a temporary folder (never the real one).
SITE_DIR = pathlib.Path(tempfile.mkdtemp(prefix="t3-digest-site-"))
SITE_FILE = SITE_DIR / "work-terms"
os.environ["IRIS_SITE_WORK_TERMS"] = str(SITE_FILE)
spec = importlib.util.spec_from_file_location("t3_digest", HERE.parent / "t3_digest.py")
t3 = importlib.util.module_from_spec(spec)
sys.modules["t3_digest"] = t3
spec.loader.exec_module(t3)

NOW = dt.datetime(2026, 11, 26, 12, 0, tzinfo=dt.timezone.utc)
TOKEN = "fake-bearer-for-tests"  # not a real credential
OPTS = {
    "days": 14,
    "max_reads": 80,
    "reads_per_project": 6,
    "deadline": 120,
    "started": __import__("time").monotonic(),
}


def project(pid, title, root=None, **extra):
    return {
        "id": pid,
        "title": title,
        "workspaceRoot": root or f"/home/u/Developer/{title}",
        **extra,
    }


def thread(
    tid, pid, title, status="idle", updated="2026-11-26T11:00:00.000Z", items=4, **extra
):
    row = {
        "threadId": tid,
        "projectId": pid,
        "title": title,
        "status": status,
        "updatedAt": updated,
        "itemCount": items,
        "pullRequests": [],
        "settled": False,
        "pinned": False,
    }
    row.update(extra)
    return row


def reading(branch, *messages):
    items = [
        {"position": i * 10, "type": kind, "text": text}
        for i, (kind, text) in enumerate(messages)
    ]
    return {"thread": {"branch": branch}, "items": items}


class FakeClient:
    """Answers t3_* tool calls from a dict keyed by (tool, environmentId or None)."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def call(self, tool, args=None):
        args = args or {}
        self.calls.append((tool, dict(args)))
        key = (tool, args.get("environmentId"))
        if tool == "t3_thread_read":
            key = (tool, args["threadId"])
        answer = self.answers.get(key)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise t3.DigestError(f"no fake answer for {key}")
        return answer


def local_threads():
    return {
        "threads": [
            thread("t1", "p1", "Port to Linux", "running", "2026-11-26T11:50:00.000Z"),
            thread(
                "t2",
                "p1",
                "Fix login",
                "completed",
                "2026-11-26T10:00:00.000Z",
                pullRequests=[
                    {
                        "number": 7,
                        "repository": "o/ledger",
                        "url": "u7",
                        "state": "open",
                    },
                    {
                        "number": 3,
                        "repository": "o/ledger",
                        "url": "u3",
                        "state": "merged",
                    },
                ],
            ),
            thread(
                "t3",
                "p2",
                "Empty thread",
                "idle",
                "2026-11-25T10:00:00.000Z",
                items=0,
            ),
            thread("t4", "p2", "Broke", "failed", "2026-11-24T10:00:00.000Z"),
            thread("t5", "p2", "A helper", "running", relationshipToParent="subagent"),
            thread("t6", "p1", "Too old", "idle", "2026-10-01T10:00:00.000Z"),
            thread("t7", "p1", "Never read", "idle", "2026-09-01T10:00:00.000Z"),
        ]
    }


def local_answers():
    return {
        ("t3_project_list", None): {
            "projects": [
                project("p1", "ledger"),
                project("p2", "iris"),
                project("p3", "old-thing"),
                project("p4", "gone", deletedAt="2026-11-01T00:00:00Z"),
            ]
        },
        ("t3_thread_list", None): local_threads(),
        ("t3_thread_read", "t1"): reading(
            "feature/linux",
            ("user_message", "go"),
            ("assistant_message", "Working on   the\nport. " + "x" * 700),
        ),
        ("t3_thread_read", "t2"): reading("main", ("user_message", "fix")),
        ("t3_thread_read", "t4"): reading(
            None, ("assistant_message", "Build failed: linker error")
        ),
        ("t3_environment_links", None): {"links": []},
    }


class CollectEnvironment(unittest.TestCase):
    def collect(self, answers=None, **over):
        client = FakeClient(answers or local_answers())
        opts = dict(OPTS, **over)
        env = t3.collect_environment(client, None, "deskbox", False, ({}), opts, NOW)
        return env, client

    def threads(self, env):
        return {t["id"]: t for p in env["projects"] for t in p["threads"]}

    def test_states_branch_summary_and_prs(self):
        env, _ = self.collect()
        by_id = self.threads(env)
        self.assertEqual(by_id["t1"]["state"], "running")
        self.assertEqual(by_id["t1"]["branch"], "feature/linux")
        self.assertEqual(len(by_id["t1"]["summary"]), 600)
        self.assertTrue(by_id["t1"]["summary"].startswith("Working on the port. xxx"))
        self.assertEqual(by_id["t2"]["state"], "done")
        self.assertEqual([p["number"] for p in by_id["t2"]["pull_requests"]], [7, 3])
        self.assertIsNone(by_id["t2"]["pull_requests"][0]["checks"])
        self.assertEqual(by_id["t4"]["state"], "error")

    def test_thread_with_no_messages_is_not_read(self):
        env, client = self.collect()
        t = self.threads(env)["t3"]
        self.assertTrue(t["no_messages"])
        self.assertIsNone(t["summary"])
        self.assertNotIn("t3", [a.get("threadId") for _, a in client.calls])

    def test_user_only_thread_has_no_summary(self):
        env, _ = self.collect()
        t = self.threads(env)["t2"]
        self.assertIsNone(t["summary"])
        self.assertFalse(t["no_messages"])

    def test_subagents_old_threads_and_deleted_projects_are_left_out(self):
        env, client = self.collect()
        self.assertNotIn("t5", self.threads(env))
        self.assertNotIn("t6", self.threads(env))
        self.assertNotIn("t7", self.threads(env))
        self.assertEqual([p["title"] for p in env["projects"]].count("gone"), 0)
        self.assertIn("old-thing", [p["title"] for p in env["projects"]])
        self.assertTrue(
            all(
                a.get("includeSubagents") is False
                for tl, a in client.calls
                if tl == "t3_thread_list"
            )
        )

    def test_projects_newest_first(self):
        env, _ = self.collect()
        self.assertEqual([p["title"] for p in env["projects"]][:2], ["ledger", "iris"])

    def test_read_failure_is_recorded_not_raised(self):
        answers = local_answers()
        answers[("t3_thread_read", "t1")] = t3.DigestError("boom")
        env, _ = self.collect(answers)
        t = self.threads(env)["t1"]
        self.assertTrue(t["read_error"])
        self.assertIsNone(t["summary"])

    def test_read_budget(self):
        env, client = self.collect(reads_per_project=1)
        reads = [a["threadId"] for tl, a in client.calls if tl == "t3_thread_read"]
        self.assertEqual(sorted(reads), ["t1", "t4"])
        self.assertEqual(env["reads"], 2)

    def test_pagination_stops_at_the_window(self):
        answers = local_answers()
        page1 = {
            "threads": [thread("a", "p1", "A", updated="2026-11-26T09:00:00.000Z")],
            "nextCursor": 1,
        }
        page2 = {
            "threads": [thread("b", "p1", "B", updated="2026-01-01T09:00:00.000Z")],
            "nextCursor": 2,
        }
        pages = [
            page1,
            page2,
            {"threads": [thread("c", "p1", "C")], "nextCursor": None},
        ]
        answers[("t3_thread_list", None)] = None
        answers[("t3_thread_read", "a")] = reading("m", ("assistant_message", "ok"))
        client = FakeClient(answers)
        orig = client.call

        def call(tool, args=None):
            if tool == "t3_thread_list":
                client.calls.append((tool, dict(args)))
                return pages[args.get("cursor", 0)]
            return orig(tool, args)

        client.call = call
        env = t3.collect_environment(client, None, "x", False, {}, OPTS, NOW)
        self.assertEqual(list(self.threads(env)), ["a"])
        lists = [a for tl, a in client.calls if tl == "t3_thread_list"]
        self.assertEqual(len(lists), 2)


class Reuse(unittest.TestCase):
    """A thread that did not change since the last digest is not read again."""

    def collect(self, previous=None, answers=None, **over):
        client = FakeClient(answers or local_answers())
        opts = dict(OPTS, known=t3.known_threads(previous), **over)
        env = t3.collect_environment(client, None, "deskbox", False, {}, opts, NOW)
        reads = [a["threadId"] for tl, a in client.calls if tl == "t3_thread_read"]
        return env, reads

    def threads(self, env):
        return {t["id"]: t for p in env["projects"] for t in p["threads"]}

    def test_an_unchanged_thread_keeps_its_branch_and_summary_without_a_read(self):
        first, _ = self.collect()
        again, reads = self.collect({"environments": [first]})
        # t1 is running and t2 has no summary: both are read again, t4 is not
        self.assertEqual(sorted(reads), ["t1", "t2"])
        self.assertEqual(again["reads"], 2)
        self.assertEqual(again["projects"], first["projects"])
        self.assertEqual(
            self.threads(again)["t4"]["summary"], "Build failed: linker error"
        )

    def test_any_change_in_the_list_is_read(self):
        first, _ = self.collect()
        for change in (
            {"updatedAt": "2026-11-26T11:59:00.000Z"},
            {"status": "completed"},
            {"itemCount": 5},
            {"updatedAt": None},
        ):
            answers = local_answers()
            row = next(
                r
                for r in answers[("t3_thread_list", None)]["threads"]
                if r["threadId"] == "t4"
            )
            row.update(change)
            answers[("t3_thread_read", "t4")] = reading(
                "fix/linker", ("assistant_message", "Fixed")
            )
            env, reads = self.collect({"environments": [first]}, answers)
            self.assertIn("t4", reads, change)
            t = self.threads(env)["t4"]
            self.assertEqual((t["branch"], t["summary"]), ("fix/linker", "Fixed"))

    def test_a_thread_without_an_update_time_is_always_read(self):
        answers = local_answers()
        for row in answers[("t3_thread_list", None)]["threads"]:
            if row["threadId"] == "t4":
                row["updatedAt"] = None
        first, _ = self.collect(None, answers)
        self.assertTrue(self.threads(first)["t4"]["summary"])
        _, reads = self.collect({"environments": [first]}, answers)
        self.assertIn("t4", reads)

    def test_a_failed_read_is_tried_again(self):
        answers = local_answers()
        answers[("t3_thread_read", "t4")] = t3.DigestError("boom")
        first, _ = self.collect(None, answers)
        self.assertTrue(self.threads(first)["t4"]["read_error"])
        again, reads = self.collect({"environments": [first]})
        self.assertIn("t4", reads)
        self.assertFalse(self.threads(again)["t4"]["read_error"])

    def many(self, n):
        rows = [
            thread(f"m{i}", f"p{i % 40}", "T", "idle", f"2026-11-26T10:{i % 60:02}:00Z")
            for i in range(n)
        ]
        answers = {
            ("t3_project_list", None): {
                "projects": [project(f"p{i}", f"p{i}") for i in range(40)]
            },
            ("t3_thread_list", None): {"threads": rows},
        }
        for i in range(n):
            answers[("t3_thread_read", f"m{i}")] = reading(
                "b", ("assistant_message", f"said {i}")
            )
        return answers

    def test_the_read_budget_moves_on_to_the_threads_never_read(self):
        answers = self.many(200)
        first, reads = self.collect(None, answers)
        self.assertEqual(len(reads), 80)
        second, more = self.collect({"environments": [first]}, answers)
        self.assertEqual(len(more), 80)
        self.assertFalse(set(reads) & set(more))
        third, last = self.collect({"environments": [second]}, answers)
        self.assertEqual(len(last), 40)
        _, none = self.collect({"environments": [third]}, answers)
        self.assertEqual(none, [])

    def test_kept_summaries_count_for_the_threads_of_a_project(self):
        answers = self.many(200)
        first, reads = self.collect(None, answers, reads_per_project=1)
        self.assertEqual(len(reads), 40)
        _, more = self.collect({"environments": [first]}, answers, reads_per_project=1)
        self.assertEqual(more, [])

    def test_kept_summaries_stay_when_the_time_is_up(self):
        first, _ = self.collect()
        env, reads = self.collect({"environments": [first]}, deadline=-1)
        self.assertEqual(reads, [])
        self.assertEqual(self.threads(env)["t4"]["branch"], None)
        self.assertTrue(self.threads(env)["t4"]["summary"])


class CollectAll(unittest.TestCase):
    def setUp(self):
        self.answers = local_answers()
        self.answers[("t3_environment_links", None)] = {
            "links": [
                {
                    "environmentId": "e-dev",
                    "label": "devbox",
                    "status": "reachable",
                },
                {
                    "environmentId": "e-work",
                    "label": "acmecorp",
                    "status": "reachable",
                },
                {
                    "environmentId": "e-off",
                    "label": "offline-box",
                    "status": "unreachable",
                    "lastError": "timed out",
                },
            ]
        }
        self.answers[("t3_project_list", "e-dev")] = {
            "projects": [project("d1", "data-pipeline")]
        }
        self.answers[("t3_thread_list", "e-dev")] = {
            "threads": [thread("dt1", "d1", "Deploy", "completed")]
        }
        self.answers[("t3_thread_read", "dt1")] = reading(
            "master", ("assistant_message", "deployed")
        )
        self.answers[("t3_project_list", "e-work")] = {
            "projects": [project("w1", "billing")]
        }
        self.answers[("t3_thread_list", "e-work")] = {
            "threads": [thread("wt1", "w1", "Invoice bug", "waiting")]
        }
        self.answers[("t3_thread_read", "wt1")] = reading(
            "fix/inv", ("assistant_message", "need a decision")
        )

    def run_all(self, previous=None):
        return t3.collect_all(
            FakeClient(self.answers),
            "deskbox",
            {"acmecorp"},
            {},
            dict(OPTS),
            previous,
            NOW,
        )

    def test_every_environment_and_the_work_flag(self):
        envs, ok = self.run_all()
        self.assertTrue(ok)
        by = {e["label"]: e for e in envs}
        self.assertEqual(list(by), ["deskbox", "devbox", "acmecorp", "offline-box"])
        self.assertTrue(by["acmecorp"]["work"])
        self.assertFalse(by["devbox"]["work"])
        self.assertFalse(by["deskbox"]["work"])
        self.assertTrue(by["devbox"]["reachable"])
        # the environmentId reaches every call for a linked environment
        self.assertEqual(
            by["acmecorp"]["projects"][0]["threads"][0]["branch"], "fix/inv"
        )

    def test_linked_environments_are_collected_side_by_side(self):
        client = FakeClient(self.answers)
        both = threading.Barrier(2)
        plain = client.call

        def call(tool, args=None):
            if tool == "t3_thread_list" and "environmentId" in (args or {}):
                both.wait(timeout=10)  # broken unless the other one is asked meanwhile
            return plain(tool, args)

        client.call = call
        envs, ok = t3.collect_all(
            client, "deskbox", {"acmecorp"}, {}, dict(OPTS), None, NOW
        )
        self.assertTrue(ok)
        self.assertEqual(
            [e["label"] for e in envs], ["deskbox", "devbox", "acmecorp", "offline-box"]
        )

    def test_an_environment_that_comes_back_is_not_read_again(self):
        envs, _ = self.run_all()
        answers = dict(self.answers)
        answers[("t3_thread_list", "e-dev")] = t3.DigestError("T3 tool failed")
        client = FakeClient(answers)
        down, _ = t3.collect_all(
            client, "deskbox", {"acmecorp"}, {}, OPTS, {"environments": envs}, NOW
        )
        self.assertFalse(down[1]["reachable"])
        client = FakeClient(self.answers)
        back, _ = t3.collect_all(
            client, "deskbox", {"acmecorp"}, {}, OPTS, {"environments": down}, NOW
        )
        self.assertTrue(back[1]["reachable"])
        self.assertEqual(back[1]["projects"][0]["threads"][0]["summary"], "deployed")
        reads = [a["threadId"] for tl, a in client.calls if tl == "t3_thread_read"]
        self.assertNotIn("dt1", reads)

    def test_unreachable_link_without_history(self):
        envs, _ = self.run_all()
        off = envs[-1]
        self.assertFalse(off["reachable"])
        self.assertEqual(off["error"], "timed out")
        self.assertEqual(off["projects"], [])
        self.assertIsNone(off["last_good_at"])

    def test_environment_that_fails_keeps_last_good_data(self):
        good, _ = self.run_all()
        previous = {"environments": good}
        self.answers[("t3_project_list", "e-dev")] = t3.DigestError(
            "T3 MCP unreachable (TimeoutError)"
        )
        later = NOW + dt.timedelta(minutes=5)
        envs, ok = t3.collect_all(
            FakeClient(self.answers),
            "deskbox",
            {"acmecorp"},
            {},
            dict(OPTS),
            previous,
            later,
        )
        dev = {e["label"]: e for e in envs}["devbox"]
        self.assertTrue(ok)
        self.assertFalse(dev["reachable"])
        self.assertEqual(dev["last_good_at"], t3.iso(NOW))
        self.assertEqual(dev["projects"][0]["title"], "data-pipeline")
        self.assertIn("unreachable", dev["error"])

    def test_local_failure_keeps_everything_and_reports_not_ok(self):
        good, _ = self.run_all()
        self.answers[("t3_project_list", None)] = t3.DigestError(
            "T3 MCP answered HTTP 401"
        )
        envs, ok = t3.collect_all(
            FakeClient(self.answers),
            "deskbox",
            {"acmecorp"},
            {},
            dict(OPTS),
            {"environments": good},
            NOW,
        )
        self.assertFalse(ok)
        self.assertEqual(
            [e["label"] for e in envs],
            ["deskbox", "devbox", "acmecorp", "offline-box"],
        )
        self.assertTrue(all(not e["reachable"] for e in envs))
        self.assertTrue(next(e for e in envs if e["label"] == "acmecorp")["work"])
        self.assertEqual(envs[1]["projects"][0]["title"], "data-pipeline")

    def test_dropped_link_leaves_the_digest(self):
        good, _ = self.run_all()
        self.answers[("t3_environment_links", None)] = {"links": []}
        envs, _ = t3.collect_all(
            FakeClient(self.answers),
            "deskbox",
            set(),
            {},
            dict(OPTS),
            {"environments": good},
            NOW,
        )
        self.assertEqual([e["label"] for e in envs], ["deskbox"])


class Names(unittest.TestCase):
    def test_norm_key(self):
        self.assertEqual(t3.norm_key("iris (moved to deskbox)"), "iris")
        self.assertEqual(t3.norm_key("Billing-Epi"), "billingepi")
        self.assertEqual(t3.norm_key(".hermes"), "hermes")

    def test_default_names_from_title_and_folder(self):
        self.assertEqual(
            t3.default_names("order-queue-stack", "memory"),
            ["order queue stack", "orderqueuestack", "memory"],
        )
        self.assertEqual(
            t3.default_names("BillingEpi", "x"),
            ["billing epi", "billingepi", "x"],
        )

    def test_manual_aliases_are_merged_by_normalised_name(self):
        with tempfile.TemporaryDirectory() as d:
            shipped = pathlib.Path(d, "a.json")
            extra = pathlib.Path(d, "b.json")
            shipped.write_text(json.dumps({"projects": {"ledger": ["Lager", "ledgr"]}}))
            extra.write_text(
                json.dumps(
                    {
                        "projects": {
                            "LEDGER": ["ledjer"],
                            "Billing-Epi": ["billing ep"],
                        }
                    }
                )
            )
            aliases, _ = t3.load_manual(
                [shipped, extra, pathlib.Path(d, "missing.json")]
            )
        names = t3.project_names("ledger", "ledger", aliases)
        self.assertEqual(names, ["ledger", "lager", "ledgr", "ledjer"])
        self.assertIn("billing ep", t3.project_names("billingepi", "sp", aliases))

    def test_shipped_example_table_gives_each_project_its_alias(self):
        shipped = pathlib.Path(__file__).resolve().parent.parent / "aliases.json"
        aliases, hotwords = t3.load_manual([shipped])
        for title, alias in (("billing-api", "billing epi"), ("iris", "irus")):
            self.assertIn(alias, t3.project_names(title, title, aliases))
        self.assertEqual(hotwords, {"billingapi": ["Billing API"]})

    def test_forced_work_terms_win_over_shared_names(self):
        envs = [
            {
                "label": "acmecorp",
                "work": True,
                "reachable": True,
                "projects": [
                    {"title": "billing-api", "folder": "billing-api", "names": []}
                ],
            },
            {
                "label": "devbox",
                "work": False,
                "reachable": True,
                "projects": [
                    {"title": "billing-api", "folder": "billing-api", "names": []}
                ],
            },
        ]
        plain = t3.work_terms(envs, ["acmecorp"], {})
        self.assertNotIn("billing api", plain)
        forced = t3.work_terms(
            envs, ["acmecorp"], {}, None, ["Billing-Epi", "billing api", "abc"]
        )
        self.assertIn("billing api", forced)
        self.assertIn("billing epi", forced)
        self.assertNotIn("abc", forced)
        down = [dict(envs[0], reachable=False), envs[1]]
        kept = t3.work_terms(down, ["acmecorp"], {}, ["acmecorp"], ["billingepi"])
        self.assertEqual(kept, ["acmecorp", "billingepi"])

    def test_work_label_survives_a_personal_folder_of_the_same_name(self):
        envs = [
            {"label": "acmecorp", "work": True, "reachable": True, "projects": []},
            {
                "label": "devbox",
                "work": False,
                "reachable": True,
                "projects": [{"title": "acmecorp", "folder": "acmecorp", "names": []}],
            },
        ]
        self.assertIn("acmecorp", t3.work_terms(envs, ["acmecorp"], {}))

    def test_linked_environments_carry_their_id(self):
        env = {"label": "acmecorp", "work": True}
        self.assertEqual(
            t3.with_environment_id(env, {"environmentId": "abc"})["environment_id"],
            "abc",
        )
        self.assertNotIn("environment_id", t3.with_environment_id(env, {}))

    def test_shipped_example_table_forces_its_work_term(self):
        shipped = pathlib.Path(__file__).resolve().parent.parent / "aliases.json"
        self.assertEqual(t3.load_forced_terms([shipped]), ["billing epi"])

    def test_bad_manual_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            bad = pathlib.Path(d, "bad.json")
            bad.write_text("{nope")
            with self.assertRaises(t3.DigestError):
                t3.load_manual([bad])

    def test_alias_table_maps_phrases_to_projects(self):
        envs = [
            {"label": "a", "projects": [{"title": "iris", "names": ["iris"]}]},
            {
                "label": "b",
                "projects": [{"title": "iris (moved)", "names": ["iris", "iris two"]}],
            },
        ]
        table = t3.alias_table(envs, "now")
        self.assertEqual(
            table["aliases"]["iris"],
            [
                {"env": "a", "work": False, "project": "iris"},
                {"env": "b", "work": False, "project": "iris (moved)"},
            ],
        )
        self.assertEqual(
            table["aliases"]["iris two"],
            [{"env": "b", "work": False, "project": "iris (moved)"}],
        )

    def test_alias_targets_say_whether_they_are_work(self):
        envs = [
            {"label": "home", "work": False, "projects": [proj("scanner", "sk plan")]},
            {"label": "job", "work": True, "projects": [proj("scanner", "sk plan")]},
        ]
        table = t3.alias_table(envs, "now")
        self.assertEqual(
            table["aliases"]["sk plan"],
            [
                {"env": "home", "work": False, "project": "scanner"},
                {"env": "job", "work": True, "project": "scanner"},
            ],
        )
        self.assertEqual([p["work"] for p in table["projects"]], [False, True])


def proj(title, *names, folder=None):
    return {
        "title": title,
        "folder": folder or title,
        "names": list(names),
        "threads": [],
    }


def env(label, work, projects, reachable=True):
    return {"label": label, "work": work, "reachable": reachable, "projects": projects}


class WorkTerms(unittest.TestCase):
    MANUAL: ClassVar[dict] = {"acmecorp": ["acme corp"]}

    def terms(self, envs, previous=None, work=("acmecorp",)):
        return t3.work_terms(envs, set(work), self.MANUAL, previous)

    def test_label_titles_folders_and_work_only_aliases_are_kept(self):
        terms = self.terms(
            [
                env("home", False, [proj("iris", "iris")]),
                env(
                    "acmecorp",
                    True,
                    [
                        proj(
                            "ledger-sync",
                            "ledger sync",
                            "secure foundation",
                            folder="ledger_sync",
                        )
                    ],
                ),
            ]
        )
        self.assertEqual(
            terms,
            [
                "acme corp",
                "acmecorp",
                "ledger sync",
                "secure foundation",
            ],
        )

    def test_phrases_shared_with_a_non_work_project_are_dropped(self):
        terms = self.terms(
            [
                env("home", False, [proj("hermes-agent", "hermes", "hermes agent")]),
                env(
                    "acmecorp",
                    True,
                    [proj("billing", "hermes", "billing portal", "hermes agent")],
                ),
            ]
        )
        self.assertIn("billing portal", terms)
        self.assertNotIn("hermes", terms)
        self.assertNotIn("hermes agent", terms)

    def test_a_non_work_environment_label_is_not_a_work_term(self):
        terms = self.terms(
            [
                env("dev-box", False, []),
                env("acmecorp", True, [proj("dev box")]),
            ]
        )
        self.assertNotIn("dev box", terms)

    def test_short_terms_are_dropped_after_normalising(self):
        terms = self.terms(
            [
                env(
                    "acmecorp",
                    True,
                    [proj("Q3-Plan", "bill", "ab-c", "a_b-c", "  Mixed   Case ")],
                )
            ]
        )
        self.assertIn("q3 plan", terms)
        self.assertIn("a b c", terms)  # five characters with its spaces
        self.assertIn("mixed case", terms)
        self.assertNotIn("bill", terms)
        self.assertNotIn("ab c", terms)

    def test_the_catch_all_project_adds_nothing(self):
        terms = self.terms([env("acmecorp", True, [proj("No project")])])
        self.assertNotIn("no project", terms)

    def test_unreachable_work_environment_keeps_the_previous_terms(self):
        previous = ["billing portal", "legacy thing"]
        terms = self.terms(
            [env("acmecorp", True, [proj("billing")], reachable=False)], previous
        )
        # the previous terms stay; only the work machine's own name is ever added
        self.assertEqual(terms, sorted(previous + ["acme corp", "acmecorp"]))

    def test_a_work_environment_that_left_the_digest_keeps_the_previous_terms(self):
        self.assertEqual(
            self.terms([env("home", False, [proj("iris")])], ["legacy thing"]),
            ["legacy thing"],
        )

    def test_unreachable_work_environment_without_previous_uses_its_last_good_data(
        self,
    ):
        terms = self.terms([env("acmecorp", True, [proj("billing")], reachable=False)])
        self.assertIn("billing", terms)

    def test_reachable_work_environment_replaces_the_previous_terms(self):
        terms = self.terms([env("acmecorp", True, [proj("billing")])], ["legacy thing"])
        self.assertIn("billing", terms)
        self.assertNotIn("legacy thing", terms)

    def test_previous_terms_file_must_be_well_formed(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(t3.load_previous_terms(d))
            path = pathlib.Path(d, "work-terms.json")
            for bad in ("{nope", "[]", '{"terms": "x"}', '{"terms": [1]}'):
                path.write_text(bad)
                self.assertIsNone(t3.load_previous_terms(d), bad)
            path.write_text('{"generated_at": "g", "terms": ["abcde"]}')
            self.assertEqual(t3.load_previous_terms(d), ["abcde"])


class Hotwords(unittest.TestCase):
    def envs(self):
        busy = [thread_for("done", "x", "y")]

        def proj(title, folder, threads):
            return {
                "title": title,
                "folder": folder,
                "names": [title],
                "last_activity": None,
                "threads": threads,
            }

        return [
            {
                "label": "a",
                "reachable": True,
                "projects": [
                    proj("ledger", "ledger", busy),
                    proj("billingepi", "sp", busy),
                    proj("order-queue-stack", "oms", busy),
                    proj("quiet", "quiet", []),
                    proj("No project", "scratch", busy),
                ],
            }
        ]

    def test_titles_manual_spoken_forms_and_no_misheard_spellings(self):
        hot = {"billingepi": ["Billing Epi"]}
        got = t3.hotword_candidates(self.envs(), hot)
        self.assertEqual(
            got, ["Ledger", "Billingepi", "Billing Epi", "Order Queue Stack"]
        )

    def test_print_hotwords_lists_only_what_the_live_file_lacks_and_changes_nothing(
        self,
    ):
        with tempfile.TemporaryDirectory() as d:
            ctx = pathlib.Path(d, "ctx")
            t3.write_outputs(
                ctx,
                {"generated_at": "g", "window_days": 14, "environments": self.envs()},
                {},
                [],
                [],
            )
            live = pathlib.Path(d, "hotwords.txt")
            live.write_text("Iris\nLedger\n")
            before = live.read_text()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = t3.main(
                    [
                        "--print-hotwords",
                        "--context-dir",
                        str(ctx),
                        "--hotwords-file",
                        str(live),
                        "--aliases",
                        str(pathlib.Path(d, "none.json")),
                        "--extra-aliases",
                        str(pathlib.Path(d, "none2.json")),
                    ]
                )
            self.assertEqual(rc, 0)
            lines = out.getvalue().splitlines()
            self.assertIn("would add", lines[0])
            self.assertEqual(lines[1:], ["Billingepi", "Order Queue Stack"])
            self.assertEqual(live.read_text(), before)


class Rendering(unittest.TestCase):
    def digest(self, n=40):
        projects = []
        for i in range(n):
            projects.append(
                {
                    "title": f"project-{i:02d}",
                    "names": [f"project {i:02d}"],
                    "last_activity": f"2026-11-26T09:{59 - i:02d}:00.000Z",
                    "threads": [
                        dict(
                            thread_for("running", f"Thread {i}", "y" * 600),
                        ),
                        dict(thread_for("error", f"Failed {i}", "z" * 600)),
                        dict(thread_for("done", f"Done {i}", "w" * 600)),
                    ],
                }
            )
        return {
            "generated_at": "2026-11-26T12:00:00Z",
            "window_days": 14,
            "environments": [
                {"label": "deskbox", "reachable": True, "projects": projects},
                {
                    "label": "acmecorp",
                    "work": True,
                    "reachable": False,
                    "last_good_at": "2026-11-26T09:00:00Z",
                    "projects": [
                        {
                            "title": "billing",
                            "names": ["billing"],
                            "last_activity": "2026-11-26T11:59:00.000Z",
                            "threads": [thread_for("waiting", "Invoice", "need input")],
                        }
                    ],
                },
            ],
        }

    def test_fits_the_cap_newest_first_and_marks_work_and_unreachable(self):
        text = t3.render_md(self.digest())
        self.assertLessEqual(len(text.encode()), t3.MD_CAP)
        sections = [ln for ln in text.splitlines() if ln.startswith("## ")]
        self.assertEqual(
            sections[0], "## billing @acmecorp WORK (UNREACHABLE, old data)"
        )
        self.assertIn("UNREACHABLE (data from 2026-11-26T09:00:00Z)", text)
        self.assertIn("never post them to Matrix", text)
        self.assertEqual(sections[1], "## project-00 @deskbox")
        self.assertIn("omitted", text)

    def test_small_digest_keeps_summaries(self):
        text = t3.render_md(self.digest(2))
        self.assertIn("Latest: yyy", text)
        self.assertNotIn("omitted", text)

    def test_no_messages_and_failed_lines(self):
        t = thread_for("done", "Empty", None)
        t["no_messages"] = True
        digest = {
            "generated_at": "g",
            "window_days": 14,
            "environments": [
                {
                    "label": "a",
                    "reachable": True,
                    "projects": [
                        {
                            "title": "p",
                            "names": ["p"],
                            "last_activity": "2026-11-26T10:00:00.000Z",
                            "threads": [
                                t,
                                thread_for("error", "Broke", "linker error"),
                            ],
                        }
                    ],
                }
            ],
        }
        text = t3.render_md(digest)
        self.assertIn("No messages yet", text)
        self.assertIn('failed: "Broke"', text)
        self.assertIn("Latest: linker error", text)


def thread_for(state, title, summary):
    return {
        "id": title,
        "title": title,
        "state": state,
        "status": state,
        "updated_at": "2026-11-26T10:00:00.000Z",
        "branch": "b",
        "pull_requests": [],
        "summary": summary,
        "no_messages": False,
    }


class Files(unittest.TestCase):
    def test_modes_and_atomic_write(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = pathlib.Path(d, "context")
            digest = {"generated_at": "g", "window_days": 14, "environments": []}
            t3.write_outputs(ctx, digest, {"aliases": {}}, ["Ledger"], ["billing"])
            self.assertEqual(stat.S_IMODE(ctx.stat().st_mode), 0o700)
            names = sorted(p.name for p in ctx.iterdir())
            self.assertEqual(
                names,
                [
                    "t3-aliases.json",
                    "t3-digest.json",
                    "t3-digest.md",
                    "t3-hotwords.txt",
                    "work-terms.json",
                ],
            )
            for p in ctx.iterdir():
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)
            self.assertEqual(
                json.loads((ctx / "work-terms.json").read_text()),
                {"generated_at": "g", "terms": ["billing"]},
            )
            t3.write_outputs(ctx, digest, {"aliases": {}}, [], [])
            self.assertEqual(sorted(p.name for p in ctx.iterdir()), names)

    def test_failed_write_leaves_the_old_file_and_no_temp(self):
        with tempfile.TemporaryDirectory() as d:
            target = pathlib.Path(d, "f.txt")
            t3.write_private(target, "old")
            with self.assertRaises(TypeError):
                t3.write_private(target, 12345)  # not a str: fails mid-write
            self.assertEqual(target.read_text(), "old")
            self.assertEqual([p.name for p in pathlib.Path(d).iterdir()], ["f.txt"])


class FakeT3(BaseHTTPRequestHandler):
    """A loopback MCP server: bearer check, initialize, tools/call, JSON or event stream."""

    tools: ClassVar[dict] = {}
    sse: ClassVar[bool] = False
    seen: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_DELETE(self):
        FakeT3.seen.append(("DELETE", self.headers.get("Mcp-Session-Id")))
        self._send(200, "")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self._send(401, "denied")
        method = body.get("method")
        FakeT3.seen.append((method, self.headers.get("Mcp-Session-Id")))
        if "id" not in body:
            return self._send(202, "")
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {}}
            return self._reply(body["id"], result, {"Mcp-Session-Id": "sess-1"})
        name = body["params"]["name"]
        arguments = body["params"]["arguments"]
        handler = FakeT3.tools[name]
        data = handler(arguments)
        if isinstance(data, Exception):
            return self._reply(
                body["id"],
                {"isError": True, "content": [{"type": "text", "text": "nope"}]},
            )
        return self._reply(body["id"], {"structuredContent": data, "content": []})

    def _reply(self, rid, result, extra=None):
        msg = json.dumps({"jsonrpc": "2.0", "id": rid, "result": result})
        if FakeT3.sse:
            event = (
                "event: message\ndata: "
                + json.dumps({"jsonrpc": "2.0", "method": "ping"})
                + "\n\n"
            )
            event += "event: message\ndata: " + msg + "\n\n"
            return self._send(200, event, "text/event-stream", extra)
        return self._send(200, msg, "application/json", extra)


@contextlib.contextmanager
def serve():
    server = HTTPServer(("127.0.0.1", 0), FakeT3)
    thread_ = threading.Thread(target=server.serve_forever, daemon=True)
    thread_.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/mcp"
    finally:
        server.shutdown()
        server.server_close()


def fake_tools():
    answers = local_answers()
    return {
        "t3_project_list": lambda a: answers[
            ("t3_project_list", a.get("environmentId"))
        ],
        "t3_thread_list": lambda a: answers[("t3_thread_list", a.get("environmentId"))],
        "t3_thread_read": lambda a: answers[("t3_thread_read", a["threadId"])],
        "t3_environment_links": lambda a: answers[("t3_environment_links", None)],
    }


class Client(unittest.TestCase):
    def setUp(self):
        FakeT3.tools = fake_tools()
        FakeT3.sse = False
        FakeT3.seen = []

    def test_call_session_and_close_over_json_and_event_stream(self):
        for sse in (False, True):
            FakeT3.sse = sse
            FakeT3.seen = []
            with serve() as url:
                c = t3.McpClient(url, TOKEN)
                c.start()
                data = c.call("t3_environment_links")
                c.close()
            self.assertEqual(data, {"links": []})
            self.assertEqual(
                FakeT3.seen,
                [
                    ("initialize", None),
                    ("notifications/initialized", "sess-1"),
                    ("tools/call", "sess-1"),
                    ("DELETE", "sess-1"),
                ],
            )

    def test_calls_from_several_threads_each_get_their_own_answer(self):
        n = 8
        together = threading.Barrier(n)

        class Echo(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                size = int(self.headers["Content-Length"])
                body = json.loads(self.rfile.read(size))
                together.wait(
                    timeout=10
                )  # every request is in before any answer is out
                want = body["params"]["arguments"]["n"]
                result = {"structuredContent": {"n": want}}
                data = json.dumps(
                    {"jsonrpc": "2.0", "id": body["id"], "result": result}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
        client = t3.McpClient(url, TOKEN, timeout=20)
        with concurrent.futures.ThreadPoolExecutor(n) as pool:
            got = list(pool.map(lambda i: client.call("x", {"n": i})["n"], range(n)))
        self.assertEqual(got, list(range(n)))

    def test_tool_error_and_http_401_never_carry_the_token_or_body(self):
        FakeT3.tools["t3_project_list"] = lambda a: RuntimeError("x")
        with serve() as url:
            c = t3.McpClient(url, TOKEN)
            c.start()
            with self.assertRaises(t3.DigestError) as cm:
                c.call("t3_project_list")
            self.assertNotIn(TOKEN, str(cm.exception))
            bad = t3.McpClient(url, "wrong-token")
            with self.assertRaises(t3.DigestError) as cm2:
                bad.start()
            self.assertEqual(str(cm2.exception), "T3 MCP answered HTTP 401")

    def test_server_down_is_a_digest_error(self):
        with serve() as url:
            pass
        with self.assertRaises(t3.DigestError) as cm:
            t3.McpClient(url, TOKEN, timeout=2).start()
        self.assertIn("unreachable", str(cm.exception))

    def test_endpoint_guard(self):
        for ok in (
            "http://127.0.0.1:1/mcp",
            "http://100.64.0.1:3773/mcp",
            t3.DEFAULT_URL,
            "http://10.0.0.5/mcp",
            "https://deskbox.example.ts.net/mcp",
            "http://localhost/mcp",
        ):
            t3.check_endpoint(ok)
        for bad in (
            "http://8.8.8.8/mcp",
            "https://example.com/mcp",
            "ftp://127.0.0.1/mcp",
            "http:///mcp",
        ):
            with self.assertRaises(t3.DigestError, msg=bad):
                t3.check_endpoint(bad)
        t3.check_endpoint("https://example.com/mcp", allow_remote=True)


class SiteWorkEnvs(unittest.TestCase):
    """The work environments with no --work-env: the lines of the site file."""

    def tearDown(self):
        if SITE_FILE.is_dir():
            SITE_FILE.rmdir()
        SITE_FILE.unlink(missing_ok=True)

    def test_default_endpoint_is_the_local_server(self):
        self.assertEqual(t3.DEFAULT_URL, "http://127.0.0.1:3773/mcp")

    def test_missing_file_means_no_work_environment(self):
        SITE_FILE.unlink(missing_ok=True)
        self.assertEqual(t3.site_work_envs(), [])

    def test_comments_blank_lines_and_padding(self):
        SITE_FILE.write_text("# made up\n\n  Acme-Corp  \n   \n#initech\ninitech ltd\n")
        self.assertEqual(t3.site_work_envs(), ["Acme-Corp", "initech ltd"])

    def test_unreadable_file_is_reported_and_counts_as_missing(self):
        SITE_FILE.mkdir()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(t3.site_work_envs(), [])
        self.assertIn("unreadable", err.getvalue())

    def test_path_comes_from_the_variable_then_the_config_folder(self):
        keep = dict(os.environ)
        try:
            self.assertEqual(t3.site_work_terms_path(), SITE_FILE)
            os.environ.pop("IRIS_SITE_WORK_TERMS")
            os.environ["XDG_CONFIG_HOME"] = "/x/cfg"
            self.assertEqual(
                t3.site_work_terms_path(), pathlib.Path("/x/cfg/iris/work-terms")
            )
            os.environ.pop("XDG_CONFIG_HOME")
            self.assertEqual(
                t3.site_work_terms_path(), t3.HOME / ".config/iris/work-terms"
            )
        finally:
            os.environ.clear()
            os.environ.update(keep)

    def run_with(self, extra):
        FakeT3.sse = False
        FakeT3.tools = fake_tools()
        with tempfile.TemporaryDirectory() as d:
            token_file = pathlib.Path(d, "t3code.json")
            token_file.write_text(
                json.dumps({"access_token": TOKEN, "expires_at": 4e9})
            )
            argv = EndToEnd().args(d, "", token_file) + extra
            with serve() as url, contextlib.redirect_stdout(io.StringIO()):
                argv[argv.index("--url") + 1] = url
                self.assertEqual(t3.main(argv), 0)
            digest = json.loads(pathlib.Path(d, "ctx", "t3-digest.json").read_text())
        return {e["label"]: e["work"] for e in digest["environments"]}

    def test_a_run_takes_its_work_environments_from_the_file(self):
        SITE_FILE.write_text("# site\nDeskBox\n")
        self.assertEqual(self.run_with([]), {"deskbox": True})

    def test_a_run_with_no_file_has_no_work_environment(self):
        SITE_FILE.unlink(missing_ok=True)
        self.assertEqual(self.run_with([]), {"deskbox": False})

    def test_work_env_replaces_the_file(self):
        SITE_FILE.write_text("deskbox\n")
        self.assertEqual(self.run_with(["--work-env", "elsewhere"]), {"deskbox": False})


class Token(unittest.TestCase):
    def test_missing_expired_and_good(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d, "t3code.json")
            with self.assertRaises(t3.DigestError):
                t3.load_token(path)
            path.write_text(json.dumps({"access_token": TOKEN, "expires_at": 1.0}))
            with self.assertRaises(t3.DigestError) as cm:
                t3.load_token(path)
            self.assertNotIn(TOKEN, str(cm.exception))
            path.write_text(json.dumps({"access_token": TOKEN, "expires_at": 4e9}))
            self.assertEqual(t3.load_token(path), TOKEN)

    def test_url_comes_from_the_recorded_issuer(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d, "t3code.json")
            self.assertEqual(t3.default_url(path), t3.DEFAULT_URL)
            pathlib.Path(d, "t3code.meta.json").write_text(
                json.dumps({"issuer": "http://100.1.2.3:9/"})
            )
            self.assertEqual(t3.default_url(path), "http://100.1.2.3:9/mcp")


class EndToEnd(unittest.TestCase):
    """main() against the loopback server: files written, a later outage keeps the data."""

    def setUp(self):
        # The fixture threads are dated around NOW; with the real clock they age out of the
        # digest window and the counts change with the calendar.
        real = t3.now_utc
        t3.now_utc = lambda: NOW
        self.addCleanup(setattr, t3, "now_utc", real)

    def args(self, d, url, token_file):
        # a table of its own, so the run does not depend on the shipped example
        pathlib.Path(d, "aliases.json").write_text(
            json.dumps(
                {
                    "projects": {"ledger": ["lager", "ledjer", "ledgerh"]},
                    "work_terms": ["billing epi"],
                }
            )
        )
        return [
            "--context-dir",
            str(pathlib.Path(d, "ctx")),
            "--token-file",
            str(token_file),
            "--url",
            url,
            "--aliases",
            str(pathlib.Path(d, "aliases.json")),
            "--extra-aliases",
            str(pathlib.Path(d, "none.json")),
            "--local-label",
            "deskbox",
        ]

    def test_run_then_outage(self):
        FakeT3.sse = False
        FakeT3.tools = fake_tools()
        with tempfile.TemporaryDirectory() as d:
            token_file = pathlib.Path(d, "t3code.json")
            token_file.write_text(
                json.dumps({"access_token": TOKEN, "expires_at": 4e9})
            )
            out, err = io.StringIO(), io.StringIO()
            with (
                serve() as url,
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = t3.main(self.args(d, url, token_file))
            self.assertEqual(rc, 0, err.getvalue())
            self.assertRegex(
                out.getvalue(),
                r"1 environments \(1 reachable\), 3 projects \(2 active\), 4 threads, 2 summaries",
            )
            ctx = pathlib.Path(d, "ctx")
            digest = json.loads((ctx / "t3-digest.json").read_text())
            self.assertEqual(digest["environments"][0]["label"], "deskbox")
            self.assertIn("## ledger @deskbox", (ctx / "t3-digest.md").read_text())
            aliases = json.loads((ctx / "t3-aliases.json").read_text())
            self.assertEqual(
                aliases["aliases"]["lager"],
                [{"env": "deskbox", "work": False, "project": "ledger"}],
            )
            for p in ctx.iterdir():
                self.assertNotIn(TOKEN, p.read_text())
            self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
            # the server is gone now: the data stays, marked unreachable, exit status 1
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = t3.main(self.args(d, url, token_file))
            self.assertEqual(rc, 1)
            again = json.loads((ctx / "t3-digest.json").read_text())
            env = again["environments"][0]
            self.assertFalse(env["reachable"])
            self.assertEqual(
                env["last_good_at"], digest["environments"][0]["collected_at"]
            )
            self.assertEqual(len(env["projects"]), 3)
            self.assertIn("UNREACHABLE", (ctx / "t3-digest.md").read_text())
            self.assertNotIn(TOKEN, err.getvalue())

    def test_work_terms_file_then_outage_keeps_it(self):
        FakeT3.sse = False
        FakeT3.tools = fake_tools()
        with tempfile.TemporaryDirectory() as d:
            token_file = pathlib.Path(d, "t3code.json")
            token_file.write_text(
                json.dumps({"access_token": TOKEN, "expires_at": 4e9})
            )
            argv = self.args(d, "", token_file) + ["--work-env", "deskbox"]
            out = io.StringIO()
            with serve() as url, contextlib.redirect_stdout(out):
                argv[argv.index("--url") + 1] = url
                rc = t3.main(argv)
            self.assertEqual(rc, 0)
            self.assertIn("work terms", out.getvalue())
            path = pathlib.Path(d, "ctx", "work-terms.json")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            data = json.loads(path.read_text())
            self.assertEqual(sorted(data), ["generated_at", "terms"])
            forced = {
                t3.norm_term(x)
                for x in t3.load_forced_terms([pathlib.Path(d, "aliases.json")])
            }
            self.assertEqual(
                data["terms"],
                sorted(
                    {
                        "lager",
                        "ledjer",
                        "ledgerh",
                        "ledger",
                        "old thing",
                        "oldthing",
                        "deskbox",
                    }
                    | forced
                ),
            )
            self.assertNotIn(TOKEN, path.read_text())
            # the server is gone: the work environment is unreachable, the terms stay
            with contextlib.redirect_stdout(io.StringIO()):
                rc = t3.main(argv)
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(path.read_text())["terms"], data["terms"])

    def test_dry_run_writes_nothing(self):
        FakeT3.sse = False
        FakeT3.tools = fake_tools()
        with tempfile.TemporaryDirectory() as d:
            token_file = pathlib.Path(d, "t3code.json")
            token_file.write_text(
                json.dumps({"access_token": TOKEN, "expires_at": 4e9})
            )
            with serve() as url, contextlib.redirect_stdout(io.StringIO()):
                rc = t3.main(self.args(d, url, token_file) + ["--dry-run"])
            self.assertEqual(rc, 0)
            self.assertFalse(pathlib.Path(d, "ctx").exists())

    def test_expired_token_exits_1_without_a_request(self):
        with tempfile.TemporaryDirectory() as d:
            token_file = pathlib.Path(d, "t3code.json")
            token_file.write_text(
                json.dumps({"access_token": TOKEN, "expires_at": 1.0})
            )
            err = io.StringIO()
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(err),
            ):
                rc = t3.main(self.args(d, "http://127.0.0.1:9/mcp", token_file))
            self.assertEqual(rc, 1)
            self.assertIn("unreachable", err.getvalue())
            self.assertNotIn(TOKEN, err.getvalue())


if __name__ == "__main__":
    os.environ.pop("HOTWORDS_FILE", None)
    unittest.main()

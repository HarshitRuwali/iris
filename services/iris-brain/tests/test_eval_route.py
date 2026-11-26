"""Run: python3 -I services/iris-brain/tests/test_eval_route.py (from the repo root).

The offline A/B tool (eval_route.py) with fixture sessions and a fake model: it reports the
tier and skill of each line, flags a FALSE ACTION where none was expected, runs skills only
against a recording runner (never a device), and exits 1 on a false action."""

import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import eval_route
from fakes import FakeClient
from loader import brain

SKILLS = brain.skills.load()


def folder(sessions, expects):
    """A temp folder of spool sessions and an expectations file; (folder, expect path)."""
    root = pathlib.Path(tempfile.mkdtemp(prefix="iris-eval-test-"))
    for name, data in sessions.items():
        (root / f"{name}.json").write_text(json.dumps(data))
        (root / f"{name}.wav").write_bytes(b"RIFF")
    expect = root / "expect.jsonl"
    expect.write_text("\n".join(json.dumps(e) for e in expects) + "\n")
    return root, expect


def run_eval(sessions, expects, *replies, intents=None):
    root, expect = folder(sessions, expects)
    clients = [FakeClient(*replies)]
    router = brain.router.Router(SKILLS, clients)
    results = eval_route.evaluate(
        brain,
        router,
        eval_route.read_sessions(root),
        eval_route.read_expectations(expect),
        intents,
    )
    return results, clients[0]


LAMP_ON = '{"skill": "lamp", "args": {"action": "on"}}'


class Evaluate(unittest.TestCase):
    def test_a_skill_where_none_is_expected_is_a_false_action(self):
        results, _ = run_eval(
            {"1": {"text": "See it's it.", "origin": "wake"}},
            [{"session": "1", "expect_skill": "none"}],
            '{"skill": "time"}',
        )
        self.assertEqual(results[0]["verdict"], "FALSE ACTION")
        self.assertEqual((results[0]["tier"], results[0]["skill"]), (1, "time"))

    def test_the_anchor_turns_a_garbled_lamp_pick_into_the_agent(self):
        results, _ = run_eval(
            {"1": {"text": "I'm"}},
            [{"session": "1", "expect_skill": "none"}],
            LAMP_ON,
        )
        self.assertEqual(results[0]["verdict"], "ok")
        self.assertEqual((results[0]["tier"], results[0]["reason"]), (2, "no anchor"))
        self.assertEqual(results[0]["argv"], [], "a lamp command was recorded")

    def test_a_right_skill_is_ok_and_a_wrong_one_is_a_miss(self):
        results, _ = run_eval(
            {"1": {"text": "turn the lamp on"}, "2": {"text": "turn the lamp on"}},
            [
                {"session": "1", "expect_skill": "lamp"},
                {"session": "2", "expect_skill": "music"},
            ],
            LAMP_ON,
        )
        self.assertEqual([r["verdict"] for r in results], ["ok", "MISS"])

    def test_skills_run_against_a_recorder_and_the_argv_is_reported(self):
        results, _ = run_eval(
            {"1": {"text": "Change the lamb to party more."}},
            [{"session": "1", "expect_skill": "lamp"}],
            '{"skill": "lamp", "args": {"action": "party", "value": "party"}}',
        )
        self.assertEqual(results[0]["verdict"], "ok")
        self.assertEqual(len(results[0]["argv"]), 1)
        self.assertEqual(results[0]["argv"][0][1:], ["party", "party"])

    def test_a_calendar_add_is_only_asked_never_run(self):
        raw = (
            '{"skill": "calendar", "args": {"action": "add", "title": "Dentist",'
            ' "start": "2026-12-04T17:00"}}'
        )
        results, _ = run_eval(
            {"1": {"text": "add dentist friday five"}},
            [{"session": "1", "expect_skill": "calendar"}],
            raw,
        )
        self.assertTrue(results[0]["confirm"])
        self.assertEqual(results[0]["argv"], [])

    def test_origin_weak_and_busy_reach_the_model(self):
        _, client = run_eval(
            {"1": {"text": "x", "origin": "follow", "wake": "weak", "busy": 4}},
            [{"session": "1", "expect_skill": "none"}],
            '{"agent": "x"}',
        )
        user = client.calls[0][1]
        self.assertIn("follow-up", user)
        self.assertIn("sound-alike", user)
        self.assertIn("4 other utterances", user)

    def test_an_ignore_is_none_and_inline_text_works(self):
        results, _ = run_eval(
            {},
            [{"text": "and then she left", "origin": "follow", "expect_skill": "none"}],
            '{"ignore": "tv"}',
        )
        self.assertEqual((results[0]["kind"], results[0]["verdict"]), ("ignore", "ok"))

    def test_tier_zero_commands_count_as_a_skill_when_intents_are_given(self):
        intents = type(
            "I",
            (),
            {
                "match": staticmethod(
                    lambda text, origin: (
                        type("N", (), {"name": "pause"})() if "pause" in text else None
                    )
                )
            },
        )
        results, client = run_eval(
            {"1": {"text": "pause"}, "2": {"text": "the weather in paris"}},
            [
                {"session": "1", "expect_skill": "none"},
                {"session": "2", "expect_skill": "none"},
            ],
            '{"agent": "x"}',
            intents=intents,
        )
        self.assertEqual(
            (results[0]["tier"], results[0]["verdict"]), (0, "FALSE ACTION")
        )
        self.assertEqual(results[1]["verdict"], "ok")
        self.assertEqual(len(client.calls), 1, "tier 0 asked the model")


class Files(unittest.TestCase):
    def test_bad_expectations_are_reported_with_their_line(self):
        _, expect = folder({}, [])
        for bad in ("not json", '{"session": "1"}', '{"expect_skill": "lamp"}'):
            expect.write_text(bad + "\n")
            with self.assertRaises(ValueError, msg=bad):
                eval_route.read_expectations(expect)

    def test_a_session_without_text_is_left_out(self):
        root, _ = folder(
            {"1": {"announce": "hi"}, "2": {"text": "  "}, "3": {"text": "ok"}}, []
        )
        self.assertEqual(list(eval_route.read_sessions(root)), ["3"])

    def test_an_unknown_session_is_an_error(self):
        root, expect = folder(
            {"1": {"text": "x"}}, [{"session": "9", "expect_skill": "none"}]
        )
        with self.assertRaises(ValueError):
            eval_route.evaluate(
                brain,
                brain.router.Router(SKILLS, [FakeClient("{}")]),
                eval_route.read_sessions(root),
                eval_route.read_expectations(expect),
            )


class Command(unittest.TestCase):
    def main(self, *args, router=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = eval_route.main(list(args), router=router, brain=brain)
        return code, out.getvalue(), err.getvalue()

    def test_exit_status_and_report_with_no_model(self):
        root, expect = folder(
            {"1": {"text": "secret words here"}},
            [{"session": "1", "expect_skill": "none"}],
        )
        # no model configured: everything is tier 2, no false action, exit 0, nothing called
        code, out, _ = self.main(
            str(root), str(expect), "--models", "none", "--no-intents"
        )
        self.assertEqual(code, 0, out)
        self.assertIn("tier=2", out)
        self.assertIn("1 sessions: ok=1 MISS=0 FALSE ACTIONS=0", out)
        self.assertNotIn("secret", out, "the transcript leaked into the report")

    def test_a_false_action_is_reported_and_exits_one(self):
        root, expect = folder(
            {"1": {"text": "the time"}}, [{"session": "1", "expect_skill": "none"}]
        )
        router = brain.router.Router(SKILLS, [FakeClient('{"skill": "time"}')])
        code, out, _ = self.main(str(root), str(expect), "--no-intents", router=router)
        self.assertEqual(code, 1)
        self.assertIn("FALSE ACTION", out.splitlines()[0])
        self.assertIn("FALSE ACTIONS=1", out)

    def test_json_output(self):
        root, expect = folder(
            {"1": {"text": "x"}}, [{"session": "1", "expect_skill": "none"}]
        )
        _, out, _ = self.main(
            str(root), str(expect), "--models", "none", "--no-intents", "--json"
        )
        self.assertEqual(json.loads(out)[0]["verdict"], "ok")

    def test_usage_errors_exit_two(self):
        self.assertEqual(self.main("only-one")[0], 2)
        self.assertEqual(self.main("--bogus", "a", "b")[0], 2)
        self.assertEqual(self.main("/nonexistent", "/nonexistent.jsonl")[0], 2)


if __name__ == "__main__":
    unittest.main()

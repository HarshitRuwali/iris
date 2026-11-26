"""Run: python3 -I services/iris-brain/tests/test_route.py (from the repo root).

iris_brain.route end to end with fakes: tier 0 (the relay's matcher, passed in), tier 1 (a
skill that runs, a one-line answer), tier 2 (the agent) for every way a request can end
there, the metrics line, work flag propagation through a skill, and that route never raises.
No lamp, player, network or model."""

import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from fakes import FakeClient, FakeIntents, FakeRunner, done, make_ctx
from loader import brain
from test_skills import digest_ctx

LINE = re.compile(r"brain: tier=[012] skill=[a-z_.-]+ ms=\d+ model=[A-Za-z0-9._-]+")
ModelError = brain.models.ModelError


def router(*clients, **kw):
    return brain.router.Router(brain.skills.load(), list(clients), **kw)


def go(raw, ctx=None, text="do the thing", **kw):
    client = FakeClient(raw)
    return brain.route(text, "wake", None, (), ctx=ctx, router=router(client), **kw)


class Tiers(unittest.TestCase):
    def test_tier_zero_is_the_relays_matcher_and_asks_no_model(self):
        client = FakeClient('{"skill": "time"}')
        intents = FakeIntents({"what time is it": "time"})
        got = brain.route(
            "what time is it", "wake", None, (), intents=intents, router=router(client)
        )
        self.assertEqual((got.kind, got.tier, got.skill), ("intent", 0, "time"))
        self.assertEqual(got.intent.name, "time")
        self.assertEqual(client.calls, [])
        self.assertEqual(intents.asked, [("what time is it", "wake")])
        self.assertRegex(got.line, LINE)
        self.assertTrue(got.line.endswith("model=-"))

    def test_without_intents_tier_zero_is_skipped(self):
        # the relay's way: it ran the patterns itself, so route gets no intents (the
        # router holds them, only to refuse an answer that is a command)
        intents = FakeIntents({"what time is it": "time"})
        client = FakeClient('{"agent": "x"}')
        got = brain.route(
            "what time is it", "wake", None, (), router=router(client, intents=intents)
        )
        self.assertEqual(got.tier, 2)
        self.assertEqual(intents.asked, [])
        self.assertEqual(len(client.calls), 1)

    def test_tier_one_runs_the_skill(self):
        runner = FakeRunner(done("off"))
        got = go('{"skill": "lamp", "args": {"action": "off"}}', make_ctx(runner))
        self.assertEqual(
            (got.kind, got.tier, got.skill, got.model),
            ("skill", 1, "lamp", "fake-model"),
        )
        self.assertEqual(got.result.text, "Lamp: off.")
        self.assertEqual(runner.cmds[0][1:], ["off"])
        self.assertRegex(got.line, LINE)
        self.assertEqual(got.line.split(" ms=")[0], "brain: tier=1 skill=lamp")

    def test_a_relay_owned_skill_returns_its_intent(self):
        got = go('{"skill": "music", "args": {"action": "pause"}}')
        self.assertEqual(got.result.intent, {"name": "pause", "args": {}})

    def test_a_one_line_answer(self):
        got = go('{"answer": "Anytime."}')
        self.assertEqual((got.kind, got.tier, got.skill), ("answer", 1, "-"))
        self.assertEqual(got.result.text, "Anytime.")

    def test_tier_two_for_every_way_out(self):
        class Boom:
            NAME, DESCRIPTION = "boom", "x"
            ARGS = {"type": "object"}  # noqa: RUF012

            @staticmethod
            def run(args, ctx):
                raise RuntimeError("bug")

        class Empty(Boom):
            @staticmethod
            def run(args, ctx):
                return brain.Result("")

        class Wrong(Boom):
            @staticmethod
            def run(args, ctx):
                return "a string"

        for mod, reason in (
            (Boom, "skill error RuntimeError"),
            (Empty, "empty result"),
            (Wrong, "empty result"),
        ):
            r = brain.router.Router({"boom": mod}, [FakeClient('{"skill": "boom"}')])
            got = brain.route("x", router=r)
            self.assertEqual((got.kind, got.tier, got.reason), ("agent", 2, reason))
            self.assertEqual(got.skill, "-")
            self.assertRegex(got.line, LINE)
        got = go('{"skill": "lamp", "args": {"action": "preset"}}')  # a Decline
        self.assertEqual((got.kind, got.reason), ("agent", "declined"))
        got = go("garbage")
        self.assertEqual((got.kind, got.tier, got.reason), ("agent", 2, "invalid json"))
        r = router(FakeClient(ModelError("URLError")))
        got = brain.route("x", router=r)
        self.assertEqual((got.kind, got.reason, got.model), ("agent", "no model", "-"))

    def test_route_never_raises(self):
        class Broken:
            def pick(self, *args, **kw):
                raise ValueError("boom")

        got = brain.route("x", router=Broken())
        self.assertEqual((got.kind, got.reason), ("agent", "error ValueError"))
        got = brain.route("x", intents=object(), router=Broken())  # no .match at all
        self.assertEqual(got.kind, "agent")


class Work(unittest.TestCase):
    def test_the_work_flag_reaches_the_relay(self):
        got = go(
            '{"skill": "project_status", "args": {"project": "skills patrol"}}',
            digest_ctx(),
        )
        self.assertEqual((got.kind, got.skill), ("skill", "project_status"))
        self.assertTrue(got.result.work)
        got = go(
            '{"skill": "project_status", "args": {"project": "iris"}}', digest_ctx()
        )
        self.assertFalse(got.result.work)

    def test_a_personal_skill_never_sets_it(self):
        for raw in (
            '{"skill": "time"}',
            '{"skill": "mail"}',
            '{"skill": "calendar", "args": {"action": "today"}}',
            '{"skill": "alerts"}',
        ):
            got = go(raw, make_ctx(FakeRunner(done("Headline\n- one"))))
            self.assertEqual(got.kind, "skill", raw)
            self.assertFalse(got.result.work, raw)


if __name__ == "__main__":
    unittest.main()

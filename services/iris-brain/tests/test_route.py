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
        # the relay's way: it ran the patterns itself, so route gets no intents
        client = FakeClient('{"agent": "x"}')
        got = brain.route("what time is it", "wake", None, (), router=router(client))
        self.assertEqual(got.tier, 2)
        self.assertEqual(len(client.calls), 1)

    def test_tier_one_runs_the_skill(self):
        runner = FakeRunner(done("off"))
        got = go(
            '{"skill": "lamp", "args": {"action": "off"}}',
            make_ctx(runner),
            text="turn the lamp off",
        )
        self.assertEqual(
            (got.kind, got.tier, got.skill, got.model),
            ("skill", 1, "lamp", "fake-model"),
        )
        self.assertEqual(got.result.text, "Lamp: off.")
        self.assertEqual(runner.cmds[0][1:], ["off"])
        self.assertRegex(got.line, LINE)
        self.assertEqual(got.line.split(" ms=")[0], "brain: tier=1 skill=lamp")

    def test_a_relay_owned_skill_returns_its_intent(self):
        got = go(
            '{"skill": "music", "args": {"action": "pause"}}', text="pause the music"
        )
        self.assertEqual(got.result.intent, {"name": "pause", "args": {}})

    def test_there_is_no_free_text_answer(self):
        got = go('{"answer": "Anytime."}')
        self.assertEqual((got.kind, got.tier, got.reason), ("agent", 2, "bad reply"))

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
        got = go(  # a Decline
            '{"skill": "lamp", "args": {"action": "preset"}}', text="set the lamp"
        )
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


def hear(raw, text, origin="wake", focus=None, runner=None, weak=False, busy=0):
    client = FakeClient(raw)
    ctx = make_ctx(runner or FakeRunner(done("ok")), weak=weak, busy=busy)
    got = brain.route(text, origin, focus, (), ctx=ctx, router=router(client))
    return got, ctx.runner, client


class Anchors(unittest.TestCase):
    """C5: a misheard transcript must not fire a device or write action."""

    LAMP_ON = '{"skill": "lamp", "args": {"action": "on"}}'

    def test_garbled_text_from_the_journal_never_reaches_the_lamp(self):
        for text in ("See it's it.", "I'm", "Okay.", "Turn it on", "Is it"):
            got, runner, _ = hear(self.LAMP_ON, text)
            self.assertEqual((got.kind, got.reason), ("agent", "no anchor"), text)
            self.assertEqual(runner.cmds, [], text)

    def test_a_mishearing_of_lamp_still_passes(self):
        raw = '{"skill": "lamp", "args": {"action": "party", "value": "party"}}'
        got, runner, _ = hear(raw, "Change the lamb to party more.")
        self.assertEqual((got.kind, got.skill), ("skill", "lamp"))
        self.assertEqual(runner.cmds[0][1:], ["party", "party"])

    def test_lamb_and_lump_alone_are_anchors(self):
        for text in (
            "Turn the lamb off.",
            "Turn the lump off.",
            "Turn the lights off.",
        ):
            self.assertEqual(hear(self.LAMP_ON, text)[0].kind, "skill", text)

    def test_a_lamp_look_name_is_an_anchor(self):
        raw = '{"skill": "lamp", "args": {"action": "preset", "value": "warm"}}'
        self.assertEqual(hear(raw, "make it warm")[0].kind, "skill")

    def test_an_active_lamp_focus_is_an_anchor(self):
        got, _, _ = hear(self.LAMP_ON, "and now blue", focus="lamp")
        self.assertEqual(got.kind, "skill")
        got, _, _ = hear(self.LAMP_ON, "and now blue", focus="music")
        self.assertEqual(got.kind, "agent")

    def test_music_needs_a_music_word_or_the_music_focus(self):
        raw = '{"skill": "music", "args": {"action": "pause"}}'
        self.assertEqual(hear(raw, "Pause the song.")[0].kind, "skill")
        self.assertEqual(hear(raw, "Pause it.", focus="music")[0].kind, "skill")
        got = hear(raw, "See it's it.")[0]
        self.assertEqual((got.kind, got.reason), ("agent", "no anchor"))

    def test_a_calendar_add_needs_an_adding_word(self):
        raw = (
            '{"skill": "calendar", "args": {"action": "add", "title": "Dentist",'
            ' "start": "2026-12-04T17:00"}}'
        )
        got, runner, _ = hear(raw, "Dentist Friday five.")
        self.assertEqual((got.kind, got.reason), ("agent", "no anchor"))
        self.assertEqual(runner.cmds, [])
        got, runner, _ = hear(raw, "Add dentist Friday at five.")
        self.assertEqual((got.kind, got.skill), ("skill", "calendar"))
        self.assertTrue(got.result.confirm, "the add is asked, not done")
        self.assertEqual(runner.cmds, [])

    def test_reading_the_calendar_and_read_only_skills_need_no_anchor(self):
        raw = '{"skill": "calendar", "args": {"action": "today"}}'
        self.assertEqual(hear(raw, "what is on")[0].kind, "skill")
        self.assertEqual(hear('{"skill": "time"}', "the time")[0].kind, "skill")


class Heard(unittest.TestCase):
    """C4: how the request was heard reaches the model, and "ignore" is an outcome."""

    def test_a_follow_up_that_is_not_for_her_is_ignored(self):
        got, runner, _ = hear('{"ignore": "tv"}', "and then she left", origin="follow")
        self.assertEqual(
            (got.kind, got.tier, got.reason), ("ignore", 1, "not addressed to her")
        )
        self.assertRegex(got.line.replace("skill=-", "skill=-"), LINE)
        self.assertEqual(runner.cmds, [])

    def test_origin_weak_and_busy_are_in_the_prompt(self):
        _, _, client = hear('{"agent": "x"}', "x", origin="follow", weak=True, busy=2)
        user = client.calls[0][1]
        self.assertIn("follow-up", user)
        self.assertIn("sound-alike", user)
        self.assertIn("2 other utterances", user)

    def test_a_wake_cannot_be_ignored(self):
        got, _, _ = hear('{"ignore": "tv"}', "hello")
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

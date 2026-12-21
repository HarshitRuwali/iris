"""Run: python3 -I services/iris-brain/tests/test_router.py (from the repo root).

The router's JSON validation (valid skill and agent, no free-text answer; invalid JSON, an unknown skill,
arguments that fail the schema, extra keys, a timeout), the prompt (static part first, same
on every call; the memory block present or absent), the model order, the circuit breaker
and the budget. Fake clients and a fake memory: no network, no model."""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from fakes import NOW, FakeClient, FakeMemory, Note
from loader import brain

ModelError = brain.models.ModelError
SKILLS = brain.skills.load()


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def router(*clients, memory=None, clock=None, **kw):
    return brain.router.Router(
        SKILLS, list(clients), memory=memory, clock=clock or Clock(), **kw
    )


def pick(raw, **kw):
    client = FakeClient(raw)
    return router(client, **kw).pick("do the thing", NOW), client


class Validation(unittest.TestCase):
    def test_a_valid_skill(self):
        got, _ = pick(
            '{"skill": "lamp", "args": {"action": "preset", "value": "warm"}}'
        )
        self.assertEqual(
            (got.kind, got.skill, got.args, got.model),
            ("skill", "lamp", {"action": "preset", "value": "warm"}, "fake-model"),
        )

    def test_args_may_be_left_out_when_nothing_is_required(self):
        got, _ = pick('{"skill": "time"}')
        self.assertEqual((got.kind, got.skill, got.args), ("skill", "time", {}))

    def test_a_fenced_reply_is_read(self):
        got, _ = pick('```json\n{"skill": "time", "args": {}}\n```')
        self.assertEqual(got.kind, "skill")

    def test_an_agent(self):
        got, _ = pick('{"agent": "needs research"}')
        self.assertEqual((got.kind, got.reason), ("agent", "model chose agent"))

    def test_everything_wrong_is_the_agent(self):
        cases = {
            "invalid json": [
                "not json",
                "{",
                "",
                '{"skill": "time"',
                "I think the lamp",
            ],
            "not an object": ["[]", '"lamp"', "3", "null"],
            "unknown skill": [
                '{"skill": "reboot", "args": {}}',
                '{"skill": 3}',
                '{"skill": null}',
            ],
            "bad args": [
                '{"skill": "lamp", "args": {}}',
                '{"skill": "lamp", "args": {"action": "explode"}}',
                '{"skill": "lamp", "args": {"action": "on", "extra": 1}}',
                '{"skill": "lamp", "args": "on"}',
                '{"skill": "music", "args": {"action": "set_volume", "level": 150}}',
                '{"skill": "music", "args": {"action": "set_volume", "level": "5"}}',
                '{"skill": "music", "args": {"action": "set_volume", "level": true}}',
                '{"skill": "timer", "args": {"action": "set", "minutes": -1}}',
                '{"skill": "project_status", "args": {"project": "x"}}',
            ],
            "bad reply": [
                "{}",
                '{"skill": "time", "agent": "x"}',
                '{"skill": "time", "note": "x"}',
                '{"answer": "hi", "skill": "time"}',
                '{"answer": 5}',
                '{"answer": "Anytime."}',
                '{"ignore": 5}',
                '{"agent": 5}',
                '{"other": 1}',
            ],
        }
        for reason, raws in cases.items():
            for raw in raws:
                got, _ = pick(raw)
                self.assertEqual((got.kind, got.reason), ("agent", reason), raw)


class Models(unittest.TestCase):
    def test_a_down_model_is_the_agent_and_is_skipped_for_a_while(self):
        clock = Clock()
        down = FakeClient(ModelError("URLError"))
        r = router(down, clock=clock, break_s=60)
        self.assertEqual(r.pick("x", NOW).reason, "no model")
        self.assertEqual(len(down.calls), 1)
        clock.t += 30
        r.pick("x", NOW)
        self.assertEqual(len(down.calls), 1, "tried again inside the break")
        clock.t += 31
        r.pick("x", NOW)
        self.assertEqual(len(down.calls), 2, "never tried again after the break")

    def test_the_next_model_answers_when_the_first_is_down(self):
        down = FakeClient(ModelError("timeout"), name="local")
        up = FakeClient('{"skill": "time"}', name="haiku")
        got = router(down, up).pick("x", NOW)
        self.assertEqual((got.kind, got.model), ("skill", "haiku"))

    def test_a_bad_reply_is_not_retried_on_another_model(self):
        first = FakeClient("nonsense", name="a")
        second = FakeClient('{"skill": "time"}', name="b")
        got = router(first, second).pick("x", NOW)
        self.assertEqual((got.kind, got.model), ("agent", "a"))
        self.assertEqual(second.calls, [])

    def test_no_clients_and_no_budget(self):
        self.assertEqual(router().pick("x", NOW).reason, "no model")
        late = FakeClient('{"skill": "time"}')
        self.assertEqual(router(late, budget_s=0.01).pick("x", NOW).reason, "no model")
        self.assertEqual(late.calls, [])

    def test_the_timeout_given_is_the_budget_or_the_models_cap(self):
        capped = FakeClient('{"skill": "time"}', cap_s=0.8)
        router(capped, budget_s=1.5).pick("x", NOW)
        self.assertAlmostEqual(capped.calls[0][2], 0.8)
        free = FakeClient('{"skill": "time"}')
        router(free, budget_s=1.5).pick("x", NOW)
        self.assertAlmostEqual(free.calls[0][2], 1.5)


class Ignore(unittest.TestCase):
    """C4: speech that came without her name may be ignored; a wake never is."""

    def test_a_follow_up_can_be_ignored(self):
        client = FakeClient('{"ignore": "tv"}')
        got = router(client).pick("and then he said no", NOW, origin="follow")
        self.assertEqual((got.kind, got.model), ("ignore", "fake-model"))

    def test_a_weak_wake_can_be_ignored(self):
        got = router(FakeClient('{"ignore": "tv"}')).pick("x", NOW, weak=True)
        self.assertEqual(got.kind, "ignore")

    def test_a_named_wake_is_never_ignored(self):
        got = router(FakeClient('{"ignore": "tv"}')).pick("x", NOW, origin="wake")
        self.assertEqual((got.kind, got.reason), ("agent", "ignore on a wake"))

    def test_the_prompt_says_how_it_was_heard(self):
        client = FakeClient('{"agent": "x"}')
        router(client).pick("x", NOW, origin="follow", weak=True, busy=3)
        user = client.calls[0][1]
        self.assertIn("Heard: a follow-up inside her window", user)
        self.assertIn("sound-alike", user)
        self.assertIn("3 other utterances", user)
        self.assertIn('"ignore"', router(client).system)


class Budget(unittest.TestCase):
    """Latency: each model has its own floor and failures are not shared."""

    def test_anthropic_keeps_its_own_minimum_when_the_local_model_used_the_budget(self):
        clock = Clock()

        class Slow(FakeClient):
            def complete(self, system, user, timeout):
                clock.t += 1.4  # the local call used almost all of the 1.5 s
                return super().complete(system, user, timeout)

        local = Slow(ModelError("timeout"), name="local", cap_s=1.0)
        hosted = FakeClient('{"skill": "time"}', name="haiku")
        hosted.min_s = 0.8
        got = router(local, hosted, clock=clock, budget_s=1.5).pick("x", NOW)
        self.assertEqual((got.kind, got.model), ("skill", "haiku"))
        self.assertAlmostEqual(hosted.calls[0][2], 0.8)

    def test_without_a_minimum_a_spent_budget_skips_the_model(self):
        clock = Clock()

        class Slow(FakeClient):
            def complete(self, system, user, timeout):
                clock.t += 1.49
                return super().complete(system, user, timeout)

        local = Slow(ModelError("timeout"), name="local")
        hosted = FakeClient('{"skill": "time"}', name="haiku")
        got = router(local, hosted, clock=clock, budget_s=1.5).pick("x", NOW)
        self.assertEqual(got.reason, "no model")
        self.assertEqual(hosted.calls, [])

    def test_a_local_failure_does_not_bench_anthropic(self):
        clock = Clock()
        local = FakeClient(ModelError("URLError"), name="local")
        hosted = FakeClient('{"skill": "time"}', name="haiku")
        r = router(local, hosted, clock=clock, break_s=60)
        for _ in range(3):
            got = r.pick("x", NOW)
            self.assertEqual(got.model, "haiku")
            clock.t += 1
        self.assertEqual(len(local.calls), 1, "the breaker skipped local")
        self.assertEqual(
            len(hosted.calls), 3, "anthropic was benched by local's failure"
        )

    def test_a_local_model_that_is_not_loaded_is_skipped_and_not_marked_down(self):
        local = FakeClient('{"skill": "time"}', name="local")
        loaded = [False]
        local.ready = lambda: loaded[0]
        hosted = FakeClient('{"agent": "x"}', name="haiku")
        r = router(local, hosted)
        self.assertEqual(r.pick("x", NOW).model, "haiku")
        self.assertEqual(local.calls, [])
        loaded[0] = True
        self.assertEqual(r.pick("x", NOW).model, "local")

    def test_nothing_loaded_and_no_hosted_model_is_tier_two(self):
        local = FakeClient('{"skill": "time"}', name="local")
        local.ready = lambda: False
        got = router(local).pick("x", NOW)
        self.assertEqual((got.kind, got.reason), ("agent", "model not loaded"))
        self.assertEqual(local.calls, [])


class Prompt(unittest.TestCase):
    def test_the_system_prompt_is_static_and_lists_every_skill(self):
        a, b = FakeClient('{"agent": "x"}'), FakeClient('{"agent": "x"}')
        r = router(a)
        r.pick("first request", NOW)
        r.pick(
            "second request",
            NOW,
            focus="lamp",
            history=[{"role": "user", "content": "hi"}],
        )
        self.assertEqual(a.calls[0][0], a.calls[1][0], "the system prompt changed")
        system = a.calls[0][0]
        for name, mod in SKILLS.items():
            self.assertIn(f"- {name}: {mod.DESCRIPTION}", system)
        self.assertIn('"action"', system)
        self.assertNotIn("first request", system)
        self.assertTrue(system.startswith("You route one spoken request"))
        self.assertEqual(system, router(b).system, "not deterministic")

    def test_the_user_prompt_has_the_request_the_time_and_the_recent_exchanges(self):
        client = FakeClient('{"agent": "x"}')
        history = [
            {"role": "user", "content": f"q{i}"}
            if i % 2 == 0
            else {"role": "assistant", "content": f"a{i}"}
            for i in range(10)
        ]
        router(client).pick("make it blue", NOW, focus="lamp", history=history)
        user = client.calls[0][1]
        self.assertIn("Now: 2026-11-26 21:40 (Thursday)", user)
        self.assertIn("Subject of the last action: lamp", user)
        self.assertTrue(user.endswith("Request: make it blue"))
        self.assertIn("He: q4", user)
        self.assertIn("Iris: a9", user)
        self.assertNotIn("q0", user, "more than the last exchanges")
        self.assertNotIn("Memory", user)

    def test_no_focus_no_history_no_memory(self):
        client = FakeClient('{"agent": "x"}')
        router(client).pick("hi", NOW)
        self.assertEqual(
            client.calls[0][1],
            "Now: 2026-11-26 21:40 (Thursday)\nHeard: after her name\nRequest: hi",
        )


class Memory(unittest.TestCase):
    def user(self, memory):
        client = FakeClient('{"agent": "x"}')
        router(client, memory=memory).pick("what lamp look do I like", NOW)
        return client.calls[0][1]

    def test_the_block_is_present_with_a_profile_and_recall(self):
        memory = FakeMemory(
            "Likes warm light at night.",
            [Note("lamp", "prefers cozy"), Note("music", "likes jazz")],
        )
        user = self.user(memory)
        self.assertIn("Profile:\nLikes warm light at night.", user)
        self.assertIn(
            "Relevant notes:\n- lamp: prefers cozy\n- music: likes jazz", user
        )
        self.assertEqual(memory.queries, [("what lamp look do I like", 3)])
        self.assertLess(user.index("Profile:"), user.index("Request:"))

    def test_the_block_is_absent_without_memory_or_with_nothing_in_it(self):
        for memory in (None, FakeMemory("", []), FakeMemory("  ", [])):
            self.assertNotIn("Profile", self.user(memory))
            self.assertNotIn("Relevant", self.user(memory))

    def test_a_broken_or_slow_memory_is_skipped(self):
        self.assertNotIn("Profile", self.user(FakeMemory("p", boom=True)))
        slow = FakeMemory("Slow profile", [Note("a", "b")], delay=0.8)
        self.assertNotIn("Slow profile", self.user(slow))

    def test_a_note_of_the_wrong_shape_is_skipped(self):
        user = self.user(FakeMemory("p", ["just a string", Note("ok", "fine")]))
        self.assertIn("- ok: fine", user)
        self.assertNotIn("just a string", user)

    def test_the_block_is_bounded(self):
        user = self.user(FakeMemory("x" * 5000, [Note("d", "y" * 5000)]))
        self.assertLess(len(user), 2000)

    def test_a_missing_module_is_none(self):
        self.assertIsNone(brain.router.load_memory({"IRIS_MEMORY_DIR": "/nonexistent"}))


if __name__ == "__main__":
    unittest.main()

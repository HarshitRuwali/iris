"""Run: python3 -I tools/voice-eval/test_garbled_cases.py (from the repo root).

Checks garbled-cases.jsonl against the relay's real matcher (a case that wants local:<intent>
is one the matcher takes, every other case is not) and the scoring and parsing of
garbled_eval.py. No model is called and nothing is sent.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import garbled_eval as g

MOD = g.load_relay(g.ROOT / g.RELAY)
CASES = g.read_cases(g.DEFAULT_CASES)


class CasesFile(unittest.TestCase):
    def test_enough_cases_of_every_kind(self):
        self.assertGreaterEqual(len(CASES), 40)
        kinds = {c["want"].split(":")[0] for c in CASES}
        self.assertEqual(kinds, {"local", "ask", "do", "hermes", "drop"})
        for want in ("ask:next", "ask:volume", "ask:lamp", "ask:timer", "ask:resume"):
            self.assertTrue(any(c["want"].startswith(want) for c in CASES), want)

    def test_every_case_is_well_formed(self):
        texts = set()
        for c in CASES:
            self.assertIn(c["state"].get("music", "none"), g.MUSIC)
            self.assertNotIn(c["text"], texts, "duplicate case")
            texts.add(c["text"])
            self.assertIn(c["state"].get("origin", "wake"), ("wake", "follow"))
            for turn in c["state"].get("conversation", []):
                self.assertEqual(set(turn), {"you", "iris"})
            self.assertRegex(c["want"], r"^(local:\w+|ask:.+|do:.+|hermes|drop)$")

    def test_local_wants_are_what_the_matcher_takes(self):
        for c in CASES:
            got = g.local_outcome(MOD, c)
            if c["want"].startswith("local:"):
                self.assertEqual(got, c["want"], c["text"])
            else:
                self.assertIsNone(got, f"{c['text']!r} is a local command: {got}")

    def test_no_em_dash_and_no_long_copied_text(self):
        raw = (Path(g.DEFAULT_CASES)).read_text()
        self.assertNotIn("\u2014", raw)
        self.assertEqual(len(raw.splitlines()), len(CASES))
        for line in raw.splitlines():
            json.loads(line)


class Scoring(unittest.TestCase):
    def case(self, want):
        return {"text": "x", "state": {"music": "none"}, "want": want}

    def test_verdicts(self):
        j = lambda want, out: g.judge(MOD, self.case(want), out)
        self.assertEqual(j("ask:next", "ask:play the next song"), "correct")
        self.assertEqual(j("ask:next", "ask:pause the music"), "wrong")
        self.assertEqual(j("ask:next", "hermes"), "wrong")
        self.assertEqual(j("ask:next", "drop"), "drop-of-real")
        self.assertEqual(j("hermes", "ask:set a timer"), "ask-on-clear")
        self.assertEqual(j("hermes", "answer"), "correct")
        self.assertEqual(j("hermes", "lookup"), "correct")
        self.assertEqual(j("drop", "ask:pause the music"), "ask-on-clear")
        self.assertEqual(j("drop", "drop"), "correct")
        self.assertEqual(j("drop", "hermes"), "wrong")
        self.assertEqual(j("local:pause", "ask:pause the music"), "correct")
        self.assertEqual(j("local:pause", "ask:next song"), "ask-on-clear")
        self.assertEqual(j("local:pause", "local:pause"), "correct")
        self.assertEqual(j("do:tomorrow", "do:what is the weather tomorrow"), "correct")
        self.assertEqual(j("do:tomorrow", "do:what is the time"), "bad-do")
        self.assertEqual(
            j("do:tomorrow", "ask:what is the weather tomorrow"), "ask-on-clear"
        )
        self.assertEqual(j("hermes", "do:what is the weather"), "bad-do")
        self.assertEqual(j("ask:lamp", "do:turn the lamp off"), "bad-do")
        self.assertEqual(j("drop", "do:next song"), "bad-do")
        self.assertEqual(j("local:pause", "do:pause the music"), "correct")
        playing = {"text": "x", "state": {"music": "playing"}, "want": "ask:next"}
        self.assertEqual(g.judge(MOD, playing, "do:next song"), "correct")
        self.assertEqual(g.judge(MOD, self.case("ask:next"), "do:next song"), "bad-do")

    def test_outcomes_of_replies(self):
        c = self.case("hermes")
        out = lambda r: g.outcome_of(MOD, r, c)
        self.assertEqual(out("=> ask: pause the music\n"), "ask:pause the music")
        self.assertEqual(out("=> drop"), "drop")
        self.assertEqual(out("=> lookup: weather in Pune"), "lookup")
        self.assertEqual(out("=> hermes: pause the music"), "local:pause")
        self.assertEqual(out("=> hermes: check the alerts"), "hermes")
        self.assertEqual(out("=> answer\nLima."), "answer")
        self.assertEqual(out("ESCALATE"), "hermes")

    def test_the_body_is_the_one_the_relay_sends(self):
        c = {
            "text": "necks song",
            "state": {"music": "playing", "conversation": [{"you": "a", "iris": "b"}]},
            "want": "ask:next",
        }
        body = g.body_for(MOD, c)
        roles = [m["role"] for m in body["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        self.assertEqual(body["messages"][0]["content"], MOD.fast_prompt())
        last = body["messages"][-1]["content"]
        self.assertIn('Music: playing "Some Song"', last)
        self.assertIn(MOD.ADDRESSED_NOTE, last)
        self.assertTrue(last.endswith("necks song"))


if __name__ == "__main__":
    unittest.main()

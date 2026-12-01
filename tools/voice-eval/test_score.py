"""Run: python3 -I tools/voice-eval/test_score.py (from the repo root).

Checks score.py against small synthetic events.log and script fixtures written here by hand
(text only: no audio and no recording is ever used). The relay's real `iris_intents` is
imported, so an intent name that changes there fails here.
"""

import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import score

SCRIPT = [
    {
        "id": 1,
        "kind": "talk",
        "text": "Okay, starting the reading test now.",
        "expect": "no_wake",
    },
    {
        "id": 2,
        "kind": "command",
        "text": "The graph was wrong all day. Iris, what time is it?",
        "cmd": "what time is it",
        "expect": "time",
    },
    {
        "id": 3,
        "kind": "mention",
        "text": "I told my friend about Iris and he wants the same setup.",
        "expect": "no_wake",
    },
    {
        "id": 4,
        "kind": "command",
        "text": "Iris, pause the music.",
        "cmd": "pause the music",
        "expect": "pause",
    },
    {
        "id": 5,
        "kind": "talk",
        "text": "Yesterday I fixed the dashboards for the home lab.",
        "expect": "no_wake",
    },
    {
        "id": 6,
        "kind": "command",
        "text": "Iris. [wait one second] Next song.",
        "cmd": "next song",
        "expect": "next",
    },
    {
        "id": 7,
        "kind": "question",
        "text": "Iris, what is the weather in Pune tomorrow?",
        "cmd": "what is the weather in pune tomorrow",
        "expect": "model",
    },
    {
        "id": 8,
        "kind": "command",
        "text": "Iris, set a timer for 10 minutes.",
        "cmd": "set a timer for 10 minutes",
        "expect": "timer_set",
    },
]


def q(text):
    """A string as the listener's `{:?}` prints it (JSON quoting covers what these use)."""
    return json.dumps(text, ensure_ascii=False)


def ignored(t, text):
    return f"t={t} ignored audio_s=3.0 decode_s=0.2 text={q(text)}"


def wake(t, command):
    return f"t={t} WAKE audio_s=3.0 decode_s=0.2 command={q(command)}"


def bare_wake(t):
    return f"t={t} WAKE audio_s=0.6 decode_s=0.1 (waiting for command)"


def follow(t, text):
    return f"t={t} COMMAND audio_s=1.0 decode_s=0.1 command={q(text)}"


def session_line(t, text, origin="wake", bare=False):
    extra = " bare=yes" if bare else ""
    return (
        f"t={t} SESSION audio_s=2.0 text={q(text)} origin={origin}{extra} "
        "silence_s=0.60 decode_s=0.20 wait_s=0.80"
    )


def perfect():
    """The events of a take that reads SCRIPT and is heard exactly."""
    return [
        "READY threshold=0.25 score=1 stem=x kws_mode=shadow",
        ignored(3, "Okay, starting the reading test now."),
        wake(8, "what time is it"),
        session_line(9, "what time is it"),
        ignored(14, "I told my friend about Iris and he wants the same setup."),
        wake(19, "pause the music"),
        session_line(20, "pause the music"),
        ignored(25, "Yesterday I fixed the dashboards for the home lab."),
        bare_wake(30),
        follow(33, "Next song."),
        session_line(34, "Next song.", bare=True),
        wake(39, "what is the weather in Pune tomorrow"),
        session_line(40, "what is the weather in Pune tomorrow"),
        wake(45, "set a timer for 10 minutes"),
        session_line(46, "set a timer for 10 minutes"),
        "EOF",
    ]


class Take:
    """A script and an events.log in a temporary directory."""

    def __init__(self, events, script=None):
        self.root = tempfile.mkdtemp()
        self.out = Path(self.root, "out")
        self.out.mkdir(mode=0o700)
        self.script = Path(self.root, "script.jsonl")
        rows = SCRIPT if script is None else script
        self.script.write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        (self.out / "events.log").write_text("\n".join(events) + "\n", encoding="utf-8")

    def score(self):
        return score.score(self.script, self.out)

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)


class ScoreTest(unittest.TestCase):
    def run_take(self, events, script=None):
        take = Take(events, script)
        self.addCleanup(take.close)
        return take.score()

    def row(self, res, line_id):
        return next(r for r in res["rows"] if r["id"] == line_id)

    def test_perfect_take(self):
        res = self.run_take(perfect())
        self.assertEqual(res["wake"]["woke"], 5)
        self.assertEqual(res["wake"]["recall"], 1.0)
        self.assertEqual(res["false_wakes"]["count"], 0)
        self.assertEqual(res["false_wakes"]["stray_wake_units"], 0)
        self.assertEqual(res["intent"]["scored"], 5)
        self.assertEqual(res["intent"]["accuracy"], 1.0)
        self.assertEqual(res["wer"]["overall"]["errors"], 0)
        self.assertEqual(res["extra_units"], [])
        self.assertEqual(self.row(res, 6)["outcome"], "woke")
        self.assertEqual(self.row(res, 6)["got"], "next")
        self.assertEqual(self.row(res, 7)["got"], "model")

    def test_a_name_inside_a_sentence_keeps_the_whole_sentence(self):
        events = perfect()
        events[2] = wake(8, "The graph was wrong all day. Iris, what time is it?")
        events[3] = session_line(
            9, "The graph was wrong all day. Iris, what time is it?"
        )
        res = self.run_take(events)
        row = self.row(res, 2)
        self.assertEqual(row["wer_errors"], 0)
        self.assertEqual(row["got"], "model")  # the relay matches whole utterances only
        self.assertFalse(row["intent_ok"])
        self.assertEqual(res["intent"]["wrong"][0]["id"], 2)

    def test_missed_wake(self):
        events = perfect()
        events[5:7] = [ignored(19, "Iris, pause the music.")]
        res = self.run_take(events)
        self.assertEqual(res["wake"]["woke"], 4)
        self.assertEqual(res["wake"]["recall"], 0.8)
        self.assertEqual(res["wake"]["missed"], [4])
        self.assertEqual(self.row(res, 4)["outcome"], "ignored")
        self.assertIsNone(self.row(res, 4)["got"])
        self.assertEqual(res["intent"]["scored"], 4)
        self.assertEqual(res["intent"]["end_to_end"], 0.8)
        self.assertEqual(res["false_wakes"]["count"], 0)

    def test_false_wake_on_a_mention(self):
        events = perfect()
        text = "I told my friend about Iris and he wants the same setup."
        events[4] = wake(14, text)
        events.insert(5, session_line(15, text))
        res = self.run_take(events)
        self.assertEqual(res["false_wakes"]["count"], 1)
        self.assertEqual(res["false_wakes"]["ids"], [3])
        self.assertEqual(res["false_wakes"]["by_kind"]["mention"]["count"], 1)
        self.assertEqual(res["false_wakes"]["by_kind"]["talk"]["count"], 0)
        self.assertEqual(res["wake"]["recall"], 1.0)

    def test_misheard_command(self):
        events = perfect()
        events[5] = wake(19, "pause the news")
        events[6] = session_line(20, "pause the news")
        res = self.run_take(events)
        row = self.row(res, 4)
        self.assertEqual(row["outcome"], "woke")
        self.assertEqual((row["wer_errors"], row["wer_words"]), (1, 3))
        self.assertEqual(row["got"], "model")
        self.assertFalse(row["intent_ok"])
        self.assertEqual(res["intent"]["correct"], 4)
        self.assertEqual(res["intent"]["scored"], 5)
        self.assertEqual(res["intent"]["wrong"][0]["expect"], "pause")
        self.assertEqual(res["wer"]["overall"]["errors"], 1)
        self.assertEqual(res["wer"]["by_kind"]["command"]["errors"], 1)
        self.assertEqual(res["wer"]["by_kind"]["talk"]["errors"], 0)

    def test_a_line_read_twice_is_not_an_error(self):
        events = perfect()
        events.insert(7, ignored(23, "Yesterday I fixed the"))
        res = self.run_take(events)
        self.assertEqual(res["wer"]["overall"]["errors"], 0)
        self.assertEqual(res["false_wakes"]["count"], 0)
        self.assertEqual(
            [e["text"] for e in res["extra_units"]], ["Yesterday I fixed the"]
        )
        self.assertEqual(
            self.row(res, 5)["heard"],
            "Yesterday I fixed the dashboards for the home lab.",
        )

    def test_a_command_read_twice_leaves_a_stray_wake(self):
        events = perfect()
        events[5:7] = [
            wake(17, "pause"),
            session_line(18, "pause"),
            wake(19, "pause the music"),
            session_line(20, "pause the music"),
        ]
        res = self.run_take(events)
        row = self.row(res, 4)
        self.assertEqual(
            (row["outcome"], row["got"], row["wer_errors"]), ("woke", "pause", 0)
        )
        self.assertEqual(res["false_wakes"]["stray_wake_units"], 1)
        self.assertEqual(res["false_wakes"]["count"], 0)
        self.assertEqual(res["wer"]["overall"]["errors"], 0)

    def test_quiet_line_taken_as_follow_up_is_not_a_false_wake(self):
        events = perfect()
        events[7] = follow(25, "Yesterday I fixed the dashboards for the home lab.")
        res = self.run_take(events)
        self.assertEqual(self.row(res, 5)["outcome"], "followed")
        self.assertEqual(res["false_wakes"]["count"], 0)
        self.assertEqual(res["false_wakes"]["leaked_follow_or_heard"], [5])

    def test_an_addressing_line_taken_as_follow_up_is_not_a_wake(self):
        events = perfect()
        events[5:7] = [follow(19, "pause the music")]
        res = self.run_take(events)
        self.assertEqual(self.row(res, 4)["outcome"], "followed")
        self.assertEqual(res["wake"]["woke"], 4)
        self.assertEqual(res["wake"]["recall"], 0.8)
        self.assertEqual(res["wake"]["missed"], [4])
        self.assertEqual(res["intent"]["scored"], 4)

    def test_ideal_is_scored_apart_from_expect(self):
        script = [
            dict(SCRIPT[1], ideal="time"),  # got "time": ideal reached
            dict(SCRIPT[3], ideal="next"),  # got "pause": expect met, ideal not
            SCRIPT[7],  # no ideal: left out of the ideal count
        ]
        events = [
            "READY threshold=0.25 score=1 stem=x kws_mode=shadow",
            wake(8, "what time is it"),
            session_line(9, "what time is it"),
            wake(19, "pause the music"),
            session_line(20, "pause the music"),
            wake(45, "set a timer for 10 minutes"),
            session_line(46, "set a timer for 10 minutes"),
            "EOF",
        ]
        res = self.run_take(events, script=script)
        self.assertEqual(res["intent"]["scored"], 3)
        self.assertEqual(res["intent"]["correct"], 3)
        self.assertEqual(res["intent"]["ideal_scored"], 2)
        self.assertEqual(res["intent"]["ideal_correct"], 1)
        self.assertTrue(self.row(res, 2)["ideal_ok"])
        self.assertFalse(self.row(res, 4)["ideal_ok"])
        self.assertIsNone(self.row(res, 8)["ideal_ok"])

    def test_the_summary_prints_the_ideal_count(self):
        take = Take(
            [
                "READY threshold=0.25 score=1 stem=x kws_mode=shadow",
                wake(8, "pause the music"),
                session_line(9, "pause the music"),
                "EOF",
            ],
            script=[dict(SCRIPT[3], id=1, ideal="pause")],
        )
        self.addCleanup(take.close)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(score.main([str(take.script), str(take.out)]), 0)
        self.assertIn("ideal reached  1/1", buf.getvalue())

    def test_digits_and_number_words_agree(self):
        self.assertEqual(
            score.normalize("Set a 10-minute timer, 25 seconds."),
            ["set", "a", "ten", "minute", "timer", "twenty", "five", "seconds"],
        )
        res = self.run_take(perfect())
        self.assertEqual(self.row(res, 8)["wer_errors"], 0)

    def test_one_utterance_can_span_two_lines(self):
        script = [
            {
                "id": 1,
                "kind": "talk",
                "text": "Okay, starting the reading test now.",
                "expect": "no_wake",
            },
            {
                "id": 2,
                "kind": "talk",
                "text": "Yesterday I fixed the dashboards.",
                "expect": "no_wake",
            },
        ]
        both = "Okay, starting the reading test now. Yesterday I fixed the dashboards."
        res = self.run_take([ignored(3, both)], script=script)
        self.assertEqual([r["outcome"] for r in res["rows"]], ["ignored", "ignored"])
        self.assertEqual(res["wer"]["overall"]["errors"], 0)

    def test_a_session_without_a_wake_runs_only_music_commands(self):
        intents = score.load_intents()
        self.assertEqual(
            score.resolve_intent(intents, "what time is it", "wake"), "time"
        )
        self.assertEqual(
            score.resolve_intent(intents, "what time is it", "heard"), "model"
        )
        self.assertEqual(
            score.resolve_intent(intents, "pause the music", "heard"), "pause"
        )
        self.assertEqual(score.resolve_intent(intents, "", "wake"), "none")

    def test_listener_text_escapes(self):
        line = r't=1.0 ignored audio_s=1.0 decode_s=0.1 text="say \"hi\" caf\u{e9}\\ok"'
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        events = Path(folder, "events.log")
        events.write_text(line + "\n", encoding="utf-8")
        units, sessions, _ = score.parse_events(events)
        self.assertEqual(units[0]["text"], 'say "hi" café\\ok')
        self.assertEqual(sessions, [])

    def test_a_log_without_debug_text_is_refused(self):
        events = ["t=3.0 ignored (no wake phrase) audio_s=3.0 decode_s=0.2", "EOF"]
        with self.assertRaises(score.InputError):
            self.run_take(events)

    def test_bad_scripts_are_refused(self):
        for bad in (
            [{"id": 1, "kind": "talk", "text": "x", "expect": "time"}],
            [{"id": 1, "kind": "command", "text": "x", "expect": "no_wake"}],
            [{"id": 1, "kind": "poem", "text": "x", "expect": "no_wake"}],
            [SCRIPT[0], SCRIPT[0]],
            [{"id": 1, "kind": "talk", "text": "x"}],
        ):
            with self.subTest(bad=bad), self.assertRaises(score.InputError):
                self.run_take(perfect(), script=bad)

    def test_spool_intent_is_read(self):
        take = Take(perfect())
        self.addCleanup(take.close)
        spool = take.out / "spool"
        spool.mkdir()
        entry = {
            "text": "pause the music",
            "origin": "wake",
            "intent": {"name": "pause", "args": {}},
        }
        (spool / "1.json").write_text(json.dumps(entry), encoding="utf-8")
        res = take.score()
        self.assertEqual(self.row(res, 4)["listener_intent"], "pause")

    def test_main_prints_and_writes_score_json_with_mode_0600(self):
        take = Take(perfect())
        self.addCleanup(take.close)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(score.main([str(take.script), str(take.out)]), 0)
        text = buf.getvalue()
        self.assertIn("wake recall      5/5", text)
        self.assertIn("false wakes      0/3", text)
        path = take.out / "score.json"
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8"))["wake"]["woke"], 5
        )

    def test_main_reports_a_missing_log(self):
        with tempfile.TemporaryDirectory() as d:
            script = Path(d, "s.jsonl")
            script.write_text(json.dumps(SCRIPT[0]) + "\n", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(score.main([str(script), d]), 2)
            self.assertIn("events.log", err.getvalue())


if __name__ == "__main__":
    unittest.main()

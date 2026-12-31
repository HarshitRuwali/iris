"""Tests of iris-judge: eligibility, mode, context, verdicts, staleness, the spool, the report,
and one daemon step against a fake model on 127.0.0.1.
Run: python3 -I services/iris-judge/test_iris_judge.py (from the repo root).
Only files in temporary directories are touched; no real model, spool or room is used."""

import contextlib
import datetime
import http.server
import importlib.util
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("iris_judge", HERE / "iris_judge.py")
ij = importlib.util.module_from_spec(spec)
sys.modules["iris_judge"] = ij
spec.loader.exec_module(ij)


class Base(unittest.TestCase):
    def tmp(self):
        path = tempfile.mkdtemp(prefix="iris-judge-test-")
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def setUp(self):
        self.home = self.tmp()
        saved = dict(os.environ)
        self.addCleanup(os.environ.clear)
        self.addCleanup(os.environ.update, saved)
        for key in list(os.environ):
            if key.startswith("IRIS_JUDGE"):
                del os.environ[key]
        os.environ["IRIS_JUDGE_MODE_FILE"] = os.path.join(self.home, "judge-mode")


class Eligibility(Base):
    def test_name_like_positive(self):
        for text in (
            "hey Iris what's up",
            "good morning it is what's the weather",
            "Eris turn off the lamp",
            "hey Iri play music",
            "irs please",
            "is that you Iras",
            "the Irish pub",
            "see you Friday",
        ):
            self.assertTrue(ij.name_like(text), text)

    def test_name_like_negative(self):
        for text in (
            "what do you want for dinner",
            "this is it",
            "I think it was fine",
            "his story is long",
            "play it again",
            "",
        ):
            self.assertFalse(ij.name_like(text), text)

    def test_eligible_per_mode(self):
        self.assertTrue(ij.eligible("all", "plain talk"))
        self.assertFalse(ij.eligible("name", "plain talk"))
        self.assertTrue(ij.eligible("name", "hello Iris"))
        self.assertFalse(ij.eligible("off", "hello Iris"))


class ModeTests(Base):
    def ts(self, month, day):
        return time.mktime((2026, month, day, 12, 0, 0, 0, 0, -1))

    def test_alternate_parity(self):
        # 2026-01-01 is day 1 (odd), 2026-01-02 is day 2 (even)
        self.assertEqual(ij.alternate_mode(self.ts(1, 1)), "all")
        self.assertEqual(ij.alternate_mode(self.ts(1, 2)), "name")

    def test_default_is_alternate(self):
        self.assertEqual(ij.load_mode(self.ts(1, 1)), "all")
        self.assertEqual(ij.load_mode(self.ts(1, 2)), "name")

    def test_env_then_file(self):
        os.environ["IRIS_JUDGE_MODE"] = "name"
        self.assertEqual(ij.load_mode(self.ts(1, 1)), "name")
        with open(os.environ["IRIS_JUDGE_MODE_FILE"], "w") as fh:
            fh.write("all  # why\n")
        self.assertEqual(ij.load_mode(self.ts(1, 2)), "all")
        with open(os.environ["IRIS_JUDGE_MODE_FILE"], "w") as fh:
            fh.write("off\n")
        self.assertEqual(ij.load_mode(), "off")

    def test_unknown_word_falls_through(self):
        os.environ["IRIS_JUDGE_MODE"] = "all"
        with open(os.environ["IRIS_JUDGE_MODE_FILE"], "w") as fh:
            fh.write("banana\n")
        self.assertEqual(ij.load_mode(), "all")

    def test_file_alternate(self):
        with open(os.environ["IRIS_JUDGE_MODE_FILE"], "w") as fh:
            fh.write("alternate\n")
        self.assertEqual(ij.load_mode(self.ts(1, 1)), "all")


class Verdicts(Base):
    def test_parse(self):
        self.assertEqual(ij.parse_verdict("YES"), "yes")
        self.assertEqual(ij.parse_verdict("  no.\n"), "no")
        self.assertEqual(ij.parse_verdict("Yes, it is"), "yes")
        self.assertEqual(ij.parse_verdict("maybe"), "unparsed")
        self.assertEqual(ij.parse_verdict(""), "unparsed")
        self.assertEqual(ij.parse_verdict("???"), "unparsed")

    def test_staleness(self):
        self.assertFalse(ij.is_late(1000, 1000 + 5999, 6.0))
        self.assertTrue(ij.is_late(1000, 1000 + 6001, 6.0))

    def test_prompt_lists_context_oldest_first(self):
        text = ij.build_user_prompt(
            [(30.0, "first line"), (5.0, "second line")], "the last one"
        )
        self.assertLess(text.index("first line"), text.index("second line"))
        self.assertLess(text.index("second line"), text.index("the last one"))
        self.assertIn("[30 s ago]", text)


class FakeModel:
    """A chat completions endpoint on 127.0.0.1 that answers from a function of the user prompt."""

    def __init__(self, answer):
        outer = self
        self.requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                content = answer(body["messages"][-1]["content"])
                data = json.dumps(
                    {"choices": [{"message": {"content": content}}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = (
            f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions"
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def room_files(room, ms, text, route="ignored", heard_ms=None, speaking=None):
    """A clip and its json in the UTC day directory of heard_ms, as the listener writes them."""
    heard = heard_ms if heard_ms is not None else ms
    folder = os.path.join(room, ij.utc_day(heard))
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, f"{ms}.wav"), "wb") as fh:
        fh.write(b"RIFFfake")
    entry = {
        "text": text,
        "route": route,
        "name_at": "",
        "name_mid": False,
        "heard_ms": heard,
        "audio_s": 2.0,
        "wav": f"{ms}.wav",
    }
    if speaking is not None:
        entry["speaking"] = speaking
    with open(os.path.join(folder, f"{ms}.json"), "w") as fh:
        fh.write(json.dumps(entry) + "\n")


class Helpers(Base):
    def make(self, ask=None, start_ms=0):
        room, spool, jdir = (
            os.path.join(self.home, d) for d in ("room", "spool", "judge")
        )
        os.makedirs(room)
        os.environ["IRIS_JUDGE_MODE"] = "all"
        judge = ij.Judge(ij.Config(), room, spool, jdir, ask=ask, start_ms=start_ms)
        return judge, room, spool, jdir

    def log(self, jdir):
        return ij.read_jsonl(os.path.join(jdir, "log.jsonl"))


class PlainRequest(Base):
    """The rule that needs no model. The first list is how the recogniser wrote real requests."""

    def test_a_command_whose_name_was_misheard_or_lost(self):
        for text, request in (
            ("Turn off the lamp, Cyrus.", "lamp_off"),
            ("Turn off the ram service.", "lamp_off"),
            ("Turn off the vampiris.", "lamp_off"),
            ("Turn off lamp service.", "lamp_off"),
            ("Turn off the lamp virus", "lamp_off"),
            ("Turn off the lamps.", "lamp_off"),
            ("Here is one of the lamps.", "lamp_off"),
            ("turn on the damp virus", "lamp_on"),
            ("turn off the damp virus", "lamp_off"),
            ("switch on the clamp service", "lamp_on"),
            ("Turn on the fucking labs.", "lamp_on"),
            ("set a timer for ten minutes", "timer_set"),
        ):
            found = ij.plain_request(text)
            self.assertIsNotNone(found, text)
            self.assertFalse(found[1], text)
            self.assertEqual(ij.INTENTS.match(found[0]).name, request, text)

    def test_a_request_straight_after_her_name(self):
        for text, request in (
            ("so the rating is fine Iris turn of the damn.", "turn of the damn"),
            ("Turn off the lamp Iris. Turn on the lamps.", "Turn on the lamps"),
            ("I was thinking Iris can you play some jazz", "can you play some jazz"),
            ("right, Iris what's the weather", "what's the weather"),
            ("it is too loud Iris stop", "stop"),
        ):
            self.assertEqual(ij.plain_request(text), (request, True), text)

    def test_talk_that_is_not_a_request(self):
        for text in (
            "I asked Iris what time it is",
            "she told Iris to play the song",
            "that is how Iris will be ruminating right now",
            "the port for Iris will pass",
            "Iris would be",
            "did you see Iris play yesterday",
            "hello Iris please",
            "Turn off the TV service",
            "turn on the web server service",
            "turn off the music service",
            "turn on the really very old lamp service",
            "I turned off the lamp service yesterday",
            "pause the song",  # the relay takes these without her name already
            "what time is it",
            "it is going to rain",
            "",
        ):
            self.assertIsNone(ij.plain_request(text), text)

    def test_the_invented_cases_that_are_not_for_her_never_match(self):
        with open(HERE / "judge-cases.jsonl", encoding="utf-8") as fh:
            cases = [json.loads(line) for line in fh if line.strip()]
        wrong = [
            c["text"]
            for c in cases
            if not c["for_iris"]
            and not c["text"].startswith("Iris")  # the wake rule takes those itself
            and ij.plain_request(c["text"])
        ]
        self.assertEqual(wrong, [])

    def test_without_the_matcher_only_her_name_counts(self):
        saved, ij.INTENTS = ij.INTENTS, None
        self.addCleanup(setattr, ij, "INTENTS", saved)
        self.assertIsNone(ij.plain_request("Turn off the lamp, Cyrus."))
        self.assertEqual(
            ij.plain_request("so, Iris turn on the lamp"), ("turn on the lamp", True)
        )


class PlainStep(Helpers):
    def run_one(self, text, age_ms=300, **extra):
        asked = []
        judge, room, spool, jdir = self.make(
            ask=lambda *a, **k: asked.append(a) or "NO"
        )
        room_files(room, ij.now_ms() - age_ms, text, **extra)
        judge.poll_once()
        sessions = []
        if os.path.isdir(spool):
            for name in sorted(os.listdir(spool)):
                if name.endswith(".json"):
                    with open(os.path.join(spool, name)) as fh:
                        sessions.append(json.load(fh))
        return judge, asked, sessions, self.log(jdir)

    def test_it_is_spooled_at_once_and_only_his_voice_may_run_it(self):
        judge, asked, sessions, rows = self.run_one(
            "so the rating is fine Iris turn on the lamp"
        )
        self.assertFalse(judge.work_one())
        self.assertEqual(asked, [])
        ((session),) = sessions
        self.assertEqual(session["text"], "turn on the lamp")
        self.assertIs(session["judged"], True)  # the relay fails these closed
        self.assertEqual(session["judge_reason"], "rule")
        self.assertEqual(session["name_at"], "first")
        self.assertEqual(
            [(r["verdict"], r["sent"], r["spooled"]) for r in rows],
            [("rule", False, True)],
        )
        self.assertNotIn("text", rows[0])

    def test_a_command_without_her_name_does_not_claim_one(self):
        _judge, _asked, sessions, _rows = self.run_one("Turn off the lamp, Cyrus.")
        self.assertEqual(len(sessions), 1)
        self.assertNotIn("name_at", sessions[0])

    def test_what_the_listener_took_or_she_said_herself_is_left_alone(self):
        for extra in ({"route": "wake"}, {"route": "follow"}, {"speaking": True}):
            self.home = self.tmp()
            _judge, _asked, sessions, rows = self.run_one("Turn off the lamp.", **extra)
            self.assertEqual((sessions, rows), ([], []), extra)

    def test_an_old_line_is_not_run(self):
        _judge, _asked, sessions, rows = self.run_one("Turn off the lamp.", 20000)
        self.assertEqual(sessions, [])
        self.assertEqual([r["verdict"] for r in rows], ["late"])

    def test_a_model_that_never_answers_yes_or_no_is_left_alone_for_a_while(self):
        asked = []
        judge, room, _spool, jdir = self.make(ask=lambda *a, **k: asked.append(a) or "")
        now = ij.now_ms()
        for i in range(ij.UNPARSED_MAX + 2):
            room_files(room, now - 900 + i, f"hello Iris number {i}")
            judge.poll_once()
            judge.work_one()
        self.assertEqual(len(asked), ij.UNPARSED_MAX)
        verdicts = [r["verdict"] for r in self.log(jdir)]
        self.assertEqual(verdicts, ["unparsed"] * ij.UNPARSED_MAX + ["error"] * 2)
        # the rule still works meanwhile
        room_files(room, ij.now_ms(), "Turn off the lamp.")
        judge.poll_once()
        self.assertEqual(self.log(jdir)[-1]["verdict"], "rule")

    def test_one_good_answer_starts_the_count_again(self):
        replies = [""] * (ij.UNPARSED_MAX - 1) + ["NO"] + [""] * (ij.UNPARSED_MAX - 1)
        judge, room, _spool, jdir = self.make(ask=lambda *a, **k: replies.pop(0))
        now = ij.now_ms()
        for i in range(2 * ij.UNPARSED_MAX - 1):
            room_files(room, now - 900 + i, f"hello Iris number {i}")
            judge.poll_once()
            judge.work_one()
        self.assertNotIn("error", [r["verdict"] for r in self.log(jdir)])


class DaemonStep(Helpers):
    def test_end_to_end_against_a_fake_model(self):
        model = FakeModel(
            lambda prompt: "YES" if "it is getting dark" in prompt else "NO"
        )
        self.addCleanup(model.close)
        os.environ["IRIS_JUDGE_URL"] = model.url
        judge, room, spool, jdir = self.make()
        now = ij.now_ms()
        room_files(room, now - 2000, "the pasta needs ten minutes", route="ignored")
        room_files(
            room, now - 1000, "good morning Iris it is getting dark", route="ignored"
        )
        self.assertEqual(judge.poll_once(), 2)
        while judge.work_one():
            pass
        rows = self.log(jdir)
        self.assertEqual([r["verdict"] for r in rows], ["no", "yes"])
        self.assertTrue(rows[1]["spooled"])
        self.assertTrue(rows[1]["sent"])
        sessions = sorted(f for f in os.listdir(spool) if f.endswith(".json"))
        self.assertEqual(len(sessions), 1)
        with open(os.path.join(spool, sessions[0])) as fh:
            session = json.load(fh)
        self.assertEqual(session["text"], "good morning Iris it is getting dark")
        self.assertTrue(session["judged"])
        self.assertEqual(session["origin"], "wake")
        self.assertEqual(session["judge_mode"], "all")
        self.assertEqual(session["heard_ms"], now - 1000)
        self.assertTrue(os.path.exists(os.path.join(spool, session["audio"])))
        # the second request carried the first utterance as context
        self.assertIn(
            "the pasta needs ten minutes", model.requests[1]["messages"][-1]["content"]
        )
        self.assertEqual(model.requests[0]["temperature"], 0)
        self.assertEqual(
            model.requests[0]["chat_template_kwargs"], {"enable_thinking": False}
        )

    def test_old_files_are_not_judged(self):
        judge, room, _spool, jdir = self.make(start_ms=ij.now_ms())
        room_files(room, ij.now_ms() - 60000, "hello Iris", route="ignored")
        self.assertEqual(judge.poll_once(), 0)
        self.assertEqual(self.log(jdir), [])

    def test_other_routes_are_context_only(self):
        seen = []
        judge, room, _spool, jdir = self.make(
            ask=lambda *a, **k: seen.append(a) or "NO"
        )
        now = ij.now_ms()
        room_files(room, now - 3000, "Iris what's the weather", route="wake")
        room_files(room, now - 1000, "and tomorrow", route="ignored")
        judge.poll_once()
        judge.work_one()
        self.assertEqual(len(seen), 1)
        # his line to her is a conversation: it is marked as said to her
        self.assertEqual(seen[0][2][0][1], "(to Iris) Iris what's the weather")
        self.assertEqual(len(self.log(jdir)), 1)

    def test_name_mode_skips_plain_talk_and_logs_it(self):
        called = []
        judge, room, _spool, jdir = self.make(
            ask=lambda *a, **k: called.append(a) or "NO"
        )
        os.environ["IRIS_JUDGE_MODE"] = "name"
        room_files(room, ij.now_ms() - 500, "what do you want for dinner")
        judge.poll_once()
        self.assertFalse(judge.work_one())
        self.assertEqual(called, [])
        row = self.log(jdir)[0]
        self.assertEqual((row["verdict"], row["sent"]), ("skipped", False))

    def test_off_judges_nothing(self):
        judge, room, _spool, jdir = self.make(ask=lambda *a, **k: "YES")
        os.environ["IRIS_JUDGE_MODE"] = "off"
        room_files(room, ij.now_ms() - 500, "hello Iris")
        judge.poll_once()
        self.assertFalse(judge.work_one())
        self.assertEqual(self.log(jdir), [])

    def test_late_yes_is_not_spooled(self):
        judge, room, spool, jdir = self.make(ask=lambda *a, **k: "YES")
        room_files(room, ij.now_ms() - 20000, "hello Iris")
        os.environ["IRIS_JUDGE_MAX_AGE_S"] = "6"
        judge.config = ij.Config()
        judge.poll_once()
        judge.work_one()
        row = self.log(jdir)[0]
        self.assertEqual((row["verdict"], row["spooled"]), ("late", False))
        self.assertFalse(os.path.exists(spool) and os.listdir(spool))

    def test_answer_that_arrives_late_is_late(self):
        def slow(*_args, **_kw):
            time.sleep(0.3)
            return "YES"

        os.environ["IRIS_JUDGE_MAX_AGE_S"] = "0.2"
        judge, room, spool, jdir = self.make(ask=slow)
        room_files(room, ij.now_ms() - 100, "hello Iris")
        judge.poll_once()
        judge.work_one()
        row = self.log(jdir)[0]
        self.assertEqual(
            (row["verdict"], row["sent"], row["spooled"]), ("late", True, False)
        )
        self.assertFalse(os.path.exists(spool) and os.listdir(spool))

    def test_connection_error_backs_off(self):
        def down(*_args, **_kw):
            raise ij.JudgeError("refused", connection=True)

        judge, room, _spool, jdir = self.make(ask=down)
        now = ij.now_ms()
        room_files(room, now - 600, "hello Iris")
        room_files(room, now - 500, "hello Iris again")
        judge.poll_once()
        judge.work_one()
        judge.work_one()
        rows = self.log(jdir)
        self.assertEqual([r["verdict"] for r in rows], ["error", "error"])
        self.assertEqual([r["sent"] for r in rows], [True, False])

    def test_unparsed_is_not_a_yes(self):
        judge, room, spool, jdir = self.make(ask=lambda *a, **k: "perhaps")
        room_files(room, ij.now_ms() - 100, "hello Iris")
        judge.poll_once()
        judge.work_one()
        self.assertEqual(self.log(jdir)[0]["verdict"], "unparsed")
        self.assertFalse(os.path.exists(spool) and os.listdir(spool))

    def test_queue_sheds_the_oldest(self):
        judge, room, _spool, jdir = self.make(ask=lambda *a, **k: "NO")
        now = ij.now_ms()
        for i in range(5):
            room_files(room, now - 1000 + i, f"hello Iris number {i}")
        judge.poll_once()
        shed = [r for r in self.log(jdir) if r["verdict"] == "shed"]
        self.assertEqual([r["heard_ms"] for r in shed], [now - 1000, now - 999])
        self.assertTrue(all("text" not in r for r in shed))
        self.assertEqual(len(judge.jobs), ij.QUEUE_MAX)

    def test_bad_json_and_missing_wav_do_not_crash(self):
        judge, room, spool, jdir = self.make(ask=lambda *a, **k: "YES")
        now = ij.now_ms()
        folder = os.path.join(room, ij.utc_day(now))
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"{now - 900}.json"), "w") as fh:
            fh.write("{not json")
        judge.first_failure[os.path.join(folder, f"{now - 900}.json")] = (
            time.monotonic() - 10
        )  # already given up on
        entry = {
            "text": "hello Iris",
            "route": "ignored",
            "heard_ms": now - 500,
            "wav": "gone.wav",
        }
        with open(os.path.join(folder, f"{now - 500}.json"), "w") as fh:
            fh.write(json.dumps(entry))
        judge.poll_once()
        judge.work_one()
        row = self.log(jdir)[0]
        self.assertEqual((row["verdict"], row["spooled"]), ("yes", False))
        self.assertFalse(os.path.exists(spool) and os.listdir(spool))

    def test_context_window_and_count(self):
        os.environ["IRIS_JUDGE_CONTEXT_N"] = "2"
        os.environ["IRIS_JUDGE_CONTEXT_S"] = "60"
        judge, *_ = self.make()
        base = 10_000_000
        for offset, text in (
            (-100_000, "too old"),
            (-30_000, "a"),
            (-20_000, "b"),
            (-10_000, "c"),
        ):
            judge.history.append((base + offset, text))
        got = judge.context_for(base)
        self.assertEqual([t for _age, t in got], ["b", "c"])
        self.assertEqual([age for age, _t in got], [20.0, 10.0])


class Listing(Helpers):
    def count_listings(self):
        calls, real = [], ij.list_dir
        self.addCleanup(setattr, ij, "list_dir", real)
        ij.list_dir = lambda path: calls.append(path) or real(path)
        return calls

    def settle_dir(self, folder):
        """Date `folder` back, as one that has not changed for a while."""
        then = time.time() - 60
        os.utime(folder, (then, then))

    def test_a_still_day_is_listed_once_and_a_new_file_is_seen(self):
        judge, room, _spool, _jdir = self.make()
        now = ij.now_ms()
        folder = os.path.join(room, ij.utc_day(now))
        room_files(room, now, "first line", route="wake")
        self.settle_dir(folder)
        calls = self.count_listings()
        self.assertEqual(judge.poll_once(), 1)
        for _ in range(20):
            self.assertEqual(judge.poll_once(), 0)
        self.assertEqual(calls.count(folder), 1)
        room_files(room, now + 1, "second line", route="wake", heard_ms=now)
        self.assertEqual(judge.poll_once(), 1)

    def test_a_just_changed_day_is_listed_again(self):
        judge, room, _spool, _jdir = self.make()
        now = ij.now_ms()
        folder = os.path.join(room, ij.utc_day(now))
        room_files(room, now, "first line", route="wake")
        # a time ahead of the clock stands for "changed this very tick"
        os.utime(folder, (time.time() + 60, time.time() + 60))
        calls = self.count_listings()
        judge.poll_once()
        judge.poll_once()
        self.assertEqual(calls.count(folder), 2)

    def test_a_partial_json_is_retried_in_a_still_day(self):
        judge, room, _spool, _jdir = self.make()
        now = ij.now_ms()
        folder = os.path.join(room, ij.utc_day(now))
        os.makedirs(folder)
        path = os.path.join(folder, f"{now}.json")
        with open(path, "w") as fh:
            fh.write('{"text": "half')
        self.settle_dir(folder)
        self.assertEqual(judge.poll_once(), 0)
        # finished in place: the directory's mtime does not move
        with open(path, "w") as fh:
            fh.write(json.dumps({"text": "whole", "route": "wake", "heard_ms": now}))
        self.assertEqual(judge.poll_once(), 1)


class Spool(Base):
    def wav(self):
        path = os.path.join(self.home, "src.wav")
        with open(path, "wb") as fh:
            fh.write(b"RIFFdata")
        return path

    def test_publish_writes_wav_then_json(self):
        spool = os.path.join(self.home, "spool")
        ms = ij.publish_session(spool, self.wav(), "hi", 5, "name", spooled_ms=1000)
        self.assertEqual(ms, 1000)
        self.assertEqual(sorted(os.listdir(spool)), ["1000.json", "1000.wav"])
        with open(os.path.join(spool, "1000.json")) as fh:
            self.assertEqual(json.load(fh)["audio"], "1000.wav")

    def test_collision_bumps_ms_and_never_replaces(self):
        spool = os.path.join(self.home, "spool")
        os.makedirs(spool)
        for name, data in (("1000.wav", b"mine"), ("1001.json", b"{}")):
            with open(os.path.join(spool, name), "wb") as fh:
                fh.write(data)
        ms = ij.publish_session(spool, self.wav(), "hi", 5, "all", spooled_ms=1000)
        self.assertEqual(ms, 1002)
        with open(os.path.join(spool, "1000.wav"), "rb") as fh:
            self.assertEqual(fh.read(), b"mine")
        with open(os.path.join(spool, "1001.json"), "rb") as fh:
            self.assertEqual(fh.read(), b"{}")
        self.assertFalse([f for f in os.listdir(spool) if f.endswith(".tmp")])

    def test_json_is_linked_last(self):
        spool = os.path.join(self.home, "spool")
        order = []
        real = os.link

        def spy(src, dst, *a, **k):
            order.append(os.path.basename(dst))
            return real(src, dst, *a, **k)

        os.link = spy
        self.addCleanup(setattr, os, "link", real)
        ij.publish_session(spool, self.wav(), "hi", 5, "all", spooled_ms=7)
        self.assertEqual(order, ["7.wav", "7.json"])

    def test_missing_wav_raises_and_leaves_nothing(self):
        spool = os.path.join(self.home, "spool")
        with self.assertRaises(OSError):
            ij.publish_session(
                spool, os.path.join(self.home, "nope.wav"), "hi", 5, "all"
            )
        self.assertEqual(os.listdir(spool) if os.path.exists(spool) else [], [])


class Report(Base):
    def test_aggregation_joins_outcomes_without_text(self):
        day = time.mktime((2026, 12, 12, 10, 0, 0, 0, 0, -1))
        h = int(day * 1000)
        rows = [
            {
                "heard_ms": h,
                "mode": "all",
                "sent": True,
                "verdict": "yes",
                "latency_s": 0.6,
                "spooled": True,
                "text": "SECRET one",
            },
            {
                "heard_ms": h + 1,
                "mode": "all",
                "sent": True,
                "verdict": "no",
                "latency_s": 0.8,
                "spooled": False,
                "text": "SECRET two",
            },
            {
                "heard_ms": h + 2,
                "mode": "all",
                "sent": False,
                "verdict": "shed",
                "latency_s": None,
                "spooled": False,
                "text": "SECRET three",
            },
            {
                "heard_ms": h + 3,
                "mode": "all",
                "sent": True,
                "verdict": "yes",
                "latency_s": 0.7,
                "spooled": True,
                "text": "SECRET four",
            },
            {
                "heard_ms": h + 5,
                "mode": "all",
                "sent": True,
                "verdict": "superseded",
                "latency_s": 0.7,
                "spooled": False,
            },
            {
                "heard_ms": h + 4,
                "mode": "name",
                "sent": False,
                "verdict": "skipped",
                "latency_s": None,
                "spooled": False,
                "text": "x",
            },
        ]
        outcomes = [
            {"heard_ms": h, "mode": "all", "outcome": "handled", "at": h + 5000}
        ]
        stats = ij.summarise(rows, outcomes)
        s = stats[("2026-12-12", "all")]
        self.assertEqual(
            (s["candidates"], s["sent"], s["yes"], s["spooled"], s["shed"]),
            (5, 4, 2, 2, 1),
        )
        self.assertEqual(s["superseded"], 1)
        self.assertEqual((s["out-handled"], s["out-none"]), (1, 1))
        report = ij.build_report(
            rows, outcomes, days=3, today=datetime.date(2026, 12, 13)
        )
        self.assertNotIn("SECRET", report)
        self.assertIn("2026-12-12", report)
        self.assertIn("## Totals by mode", report)
        self.assertIn("superseded", report)

    def test_days_window(self):
        old = int(time.mktime((2026, 11, 1, 10, 0, 0, 0, 0, -1)) * 1000)
        rows = [
            {
                "heard_ms": old,
                "mode": "all",
                "sent": True,
                "verdict": "no",
                "latency_s": 1.0,
                "spooled": False,
            }
        ]
        report = ij.build_report(rows, [], days=7, today=datetime.date(2026, 12, 13))
        self.assertIn("No data.", report)

    def test_percentile(self):
        self.assertEqual(ij.percentile([1, 2, 3, 4], 50), 2)
        self.assertEqual(ij.percentile([1, 2, 3, 4], 95), 4)
        self.assertIsNone(ij.percentile([], 50))


class Bench(Base):
    def test_bench_table_counts(self):
        cases = os.path.join(self.home, "cases.jsonl")
        rows = [
            {"context": [], "text": "hey Iris lamp", "for_iris": True},
            {"context": [], "text": "Iris is slow", "for_iris": False},
            {"context": [], "text": "plain talk", "for_iris": True},
        ]
        with open(cases, "w") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rows))
        loaded = ij.load_cases(cases)
        cfg = ij.Config()
        row, wrong = ij.bench_mode(
            "all",
            loaded,
            cfg,
            1,
            lambda url, model, ctx, text, t: "YES" if "lamp" in text else "NO",
        )
        self.assertEqual(row[:5], ["llm all", "3", "1", "0", "1"])
        self.assertEqual(row[-1], "3")
        row, _ = ij.bench_mode("name", loaded, cfg, 1, lambda *a, **k: "YES")
        self.assertEqual(row[-1], "2")  # "plain talk" never reaches the model
        self.assertEqual(len(wrong), 1)

    def test_shipped_cases_load(self):
        cases = ij.load_cases(str(HERE / "judge-cases.jsonl"))
        self.assertGreaterEqual(len(cases), 50)
        positives = sum(c["for_iris"] for c in cases)
        self.assertTrue(0.4 < positives / len(cases) < 0.6)


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(json.dumps(obj) + "\n")


class Layout(Helpers):
    def test_only_today_and_yesterday_are_polled(self):
        judge, room, _spool, _jdir = self.make(ask=lambda *a, **k: "NO")
        now = ij.now_ms()
        room_files(room, now - 3 * ij.DAY_MS, "hello Iris old")
        write_json(os.path.join(room, f"{now - 500}.json"), {"text": "flat hello Iris"})
        self.assertEqual(judge.poll_once(), 0)
        room_files(room, now - ij.DAY_MS + 5, "hello Iris yesterday")
        room_files(room, now - 400, "hello Iris today")
        self.assertEqual(judge.poll_once(), 2)
        self.assertEqual(len(judge.jobs), 2)

    def test_non_ascii_digit_stems_are_ignored(self):
        judge, room, _spool, _jdir = self.make()
        folder = os.path.join(room, ij.utc_day(ij.now_ms()))
        os.makedirs(folder)
        for name in ("\u0663\u0664\u0665.json", "\u00b2.json", "12a.json"):
            with open(os.path.join(folder, name), "w") as fh:
                fh.write("{}")
        self.assertEqual(judge.poll_once(), 0)
        self.assertFalse(ij.is_ms_stem("\u00b2"))
        self.assertTrue(ij.is_ms_stem("1700000000000"))

    def test_yes_spools_the_wav_from_the_day_directory(self):
        judge, room, spool, _jdir = self.make(ask=lambda *a, **k: "YES")
        room_files(room, ij.now_ms() - 300, "hello Iris")
        judge.poll_once()
        judge.work_one()
        self.assertEqual(len([f for f in os.listdir(spool) if f.endswith(".wav")]), 1)

    def test_speaking_entries_are_neither_candidates_nor_context(self):
        seen = []
        judge, room, _spool, jdir = self.make(
            ask=lambda *a, **k: seen.append(a) or "NO"
        )
        now = ij.now_ms()
        room_files(room, now - 3000, "SELF turn on the lamp", speaking=True)
        room_files(room, now - 2000, "hello Iris", speaking=False)
        room_files(room, now - 1000, "and again hello Iris")
        self.assertEqual(judge.poll_once(), 3)
        while judge.work_one():
            pass
        self.assertEqual(len(seen), 2)
        self.assertEqual([t for _a, t in seen[1][2]], ["hello Iris"])
        self.assertEqual(len(self.log(jdir)), 2)


class LogText(Helpers):
    def test_text_only_for_sent_candidates(self):
        judge, room, _spool, jdir = self.make(ask=lambda *a, **k: "NO")
        os.environ["IRIS_JUDGE_MODE"] = "name"
        now = ij.now_ms()
        room_files(room, now - 800, "SKIPPEDTEXT plain talk")
        room_files(room, now - 700, "SENTTEXT hello Iris")
        judge.poll_once()
        judge.work_one()
        skipped, sent = self.log(jdir)
        self.assertEqual(skipped["verdict"], "skipped")
        self.assertNotIn("text", skipped)
        self.assertEqual(sent["text"], "SENTTEXT hello Iris")


class Superseded(Helpers):
    def run_case(self, route, offset_ms):
        self.home = self.tmp()
        judge, room, spool, jdir = self.make(ask=lambda *a, **k: "YES")
        now = ij.now_ms()
        room_files(room, now - 1500, "hello Iris please")
        room_files(room, now - 1500 + offset_ms, "Iris thanks", route=route)
        judge.poll_once()
        judge.work_one()
        return self.log(jdir)[0], os.path.exists(spool) and os.listdir(spool)

    def test_newer_answered_route_supersedes_the_yes(self):
        for route in ("wake", "bare", "follow"):
            row, spooled = self.run_case(route, 2000)
            self.assertEqual((row["verdict"], row["spooled"]), ("superseded", False))
            self.assertFalse(spooled)

    def test_older_other_route_or_far_later_does_not(self):
        row, _spooled = self.run_case("wake", -100)  # it came first
        self.assertEqual((row["verdict"], row["spooled"]), ("yes", True))
        row, _ = self.run_case("ignored", 2000)  # not an answered route
        self.assertEqual(row["verdict"], "yes")
        row, _ = self.run_case("wake", 7000)  # later than the age limit
        self.assertEqual(row["verdict"], "yes")


class RateCap(Helpers):
    def test_cap_with_name_like_priority_and_window(self):
        os.environ["IRIS_JUDGE_MAX_PER_MIN"] = "2"
        judge, *_ = self.make()
        now = [100.0]
        judge.clock = lambda: now[0]
        self.assertEqual(
            [judge.over_cap(False) for _ in range(3)], [False, False, True]
        )
        self.assertEqual([judge.over_cap(True) for _ in range(3)], [False, False, True])
        self.assertTrue(judge.over_cap(False))
        now[0] += 61
        self.assertFalse(judge.over_cap(False))

    def test_over_the_cap_is_logged_shed_and_not_sent(self):
        os.environ["IRIS_JUDGE_MAX_PER_MIN"] = "2"
        calls = []
        judge, room, _spool, jdir = self.make(
            ask=lambda *a, **k: calls.append(a) or "NO"
        )
        judge.config = ij.Config()
        now = ij.now_ms()
        for i in range(3):
            room_files(room, now - 900 + i, f"plain talk {i}")
        judge.poll_once()
        while judge.work_one():
            pass
        rows = self.log(jdir)
        self.assertEqual(len(calls), 2)
        shed = [r for r in rows if r["verdict"] == "shed"]
        self.assertEqual(len(shed), 1)
        self.assertEqual((shed[0]["sent"], "text" in shed[0]), (False, False))


def write_dialog(path, exchanges, updated=None):
    """The relay's dialog.json; `exchanges` is [(at seconds, said, reply)]."""
    body = {
        "updated": updated or int(time.time()),
        "exchanges": [{"at": a, "said": s, "reply": r} for a, s, r in exchanges],
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(json.dumps(body))


class Conversation(Helpers):
    """A line said while he is talking with Iris goes to the model, with that talk as context."""

    def setUp(self):
        super().setUp()
        self.dialog = os.path.join(self.home, "dialog", "dialog.json")
        os.environ["IRIS_DIALOG_FILE"] = self.dialog

    def run_line(self, text, mode="all", dialog=(), routes=(), ask=None):
        """Judge one ignored line `text` heard now; `dialog` as [(seconds ago, said, reply)],
        `routes` as [(seconds ago, route, text)] in the room log. Returns (judge, jdir, spool, seen)."""
        seen = []

        def fake(*args, **kwargs):
            seen.append((args, kwargs))
            return "YES"

        self.home = self.tmp()  # a fresh room, spool and judge dir for every line
        os.environ["IRIS_DIALOG_FILE"] = self.dialog = os.path.join(
            self.home, "dialog", "dialog.json"
        )
        judge, room, spool, jdir = self.make(ask=ask or fake)
        os.environ["IRIS_JUDGE_MODE"] = mode
        now = ij.now_ms()
        if dialog:
            write_dialog(
                self.dialog, [(now / 1000 - ago, s, r) for ago, s, r in dialog]
            )
        for ago, route, said in routes:
            room_files(room, now - int(ago * 1000) - 800, said, route=route)
        room_files(room, now - 800, text)
        judge.poll_once()
        while judge.work_one():
            pass
        return judge, jdir, spool, seen

    def test_dialog_file_missing_bad_or_partial_is_no_conversation(self):
        self.assertEqual(ij.load_dialog(self.dialog), [])
        os.makedirs(os.path.dirname(self.dialog))
        for body in (
            "{not json",
            "[]",
            '{"exchanges": 3}',
            '{"exchanges": [1, "x", {}]}',
            "",
        ):
            with open(self.dialog, "w") as fh:
                fh.write(body)
            self.assertEqual(ij.load_dialog(self.dialog), [], body)
        with open(self.dialog, "w") as fh:
            fh.write(
                '{"exchanges": [{"at": 5, "said": "hi", "reply": 3}, {"at": "x", "said": "y"}'
            )
        self.assertEqual(ij.load_dialog(self.dialog), [])  # cut off mid-write

    def test_dialog_file_parses_and_orders_exchanges(self):
        write_dialog(self.dialog, [(20.5, "b", "rb"), (10, "a", "ra")])
        self.assertEqual(
            ij.load_dialog(self.dialog), [(10000, "a", "ra"), (20500, "b", "rb")]
        )
        self.assertEqual(
            ij.load_dialog(), ij.load_dialog(self.dialog)
        )  # the env default

    def test_dialog_default_path_is_in_the_judge_dir(self):
        del os.environ["IRIS_DIALOG_FILE"]
        os.environ["IRIS_JUDGE_DIR"] = self.home
        self.assertEqual(ij.dialog_path(), os.path.join(self.home, "dialog.json"))

    def test_recent_exchange_is_a_conversation(self):
        _j, jdir, _s, seen = self.run_line(
            "play from the playlist hrc", dialog=[(30, "play some songs", "Playing.")]
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0][1]["dialog"]), 1)
        row = self.log(jdir)[0]
        self.assertTrue(row["convo"])

    def test_old_exchange_is_not_a_conversation(self):
        _j, jdir, _s, seen = self.run_line(
            "play from the playlist hrc", dialog=[(400, "play some songs", "Playing.")]
        )
        self.assertEqual(seen[0][1], {})  # sent (mode all), but with no conversation
        self.assertNotIn("convo", self.log(jdir)[0])

    def test_window_edge_follows_the_setting(self):
        os.environ["IRIS_JUDGE_CONVO_S"] = "20"
        _j, _jdir, _s, seen = self.run_line(
            "and tomorrow", dialog=[(40, "weather", "Sunny.")]
        )
        self.assertEqual(seen[0][1], {})
        _j, _jdir, _s, seen = self.run_line(
            "and tomorrow", dialog=[(10, "weather", "Sunny.")]
        )
        self.assertIn("dialog", seen[0][1])

    def test_room_route_to_her_is_a_conversation_before_the_relay_is_done(self):
        for route in ("wake", "bare", "follow"):
            _j, jdir, _s, seen = self.run_line(
                "and tomorrow", routes=[(10, route, "Iris what's the weather")]
            )
            self.assertEqual(seen[0][1]["dialog"], [], route)
            self.assertTrue(self.log(jdir)[0]["convo"], route)
        _j, jdir, _s, seen = self.run_line(
            "and tomorrow", routes=[(10, "ignored", "the weather is bad")]
        )
        self.assertEqual(seen[0][1], {})
        _j, jdir, _s, seen = self.run_line(
            "and tomorrow", routes=[(200, "wake", "Iris what's the weather")]
        )
        self.assertEqual(seen[0][1], {})  # too long ago

    def test_name_mode_still_sends_a_conversation_candidate(self):
        _j, jdir, _s, seen = self.run_line(
            "make it ten", mode="name", dialog=[(20, "set a timer", "Timer set.")]
        )
        self.assertEqual(len(seen), 1)
        row = self.log(jdir)[0]
        self.assertEqual(
            (row["verdict"], row["sent"], row["convo"]), ("yes", True, True)
        )
        _j, jdir, _s, seen = self.run_line("make it ten", mode="name")
        self.assertEqual(seen, [])
        self.assertEqual(self.log(jdir)[0]["verdict"], "skipped")

    def test_off_sends_nothing_even_in_a_conversation(self):
        _j, jdir, _s, seen = self.run_line(
            "make it ten", mode="off", dialog=[(20, "set a timer", "Timer set.")]
        )
        self.assertEqual(seen, [])
        self.assertEqual(self.log(jdir), [])

    def test_a_conversation_yes_is_spooled_with_the_reason(self):
        _j, jdir, spool, _seen = self.run_line(
            "make it ten", mode="name", dialog=[(20, "set a timer", "Timer set.")]
        )
        names = [f for f in os.listdir(spool) if f.endswith(".json")]
        with open(os.path.join(spool, names[0])) as fh:
            session = json.load(fh)
        self.assertTrue(session["judged"])
        self.assertEqual(session["judge_reason"], "conversation")
        self.assertEqual(session["judge_mode"], "name")
        self.assertTrue(self.log(jdir)[0]["spooled"])
        # a yes outside a conversation has no reason
        self.home = self.tmp()
        os.environ["IRIS_DIALOG_FILE"] = os.path.join(self.home, "none.json")
        _j, _jdir, spool, _seen = self.run_line("hello Iris, lamp")
        names = [f for f in os.listdir(spool) if f.endswith(".json")]
        with open(os.path.join(spool, names[0])) as fh:
            self.assertNotIn("judge_reason", json.load(fh))

    def test_conversation_candidates_get_no_cap_priority(self):
        os.environ["IRIS_JUDGE_MAX_PER_MIN"] = "2"
        judge, room, _spool, jdir = self.make(ask=lambda *a, **k: "NO")
        judge.config = ij.Config()
        now = ij.now_ms()
        judge.recent.extend([judge.clock()] * 2)  # the plain cap is reached
        room_files(room, now - 900, "plain talk")
        judge.poll_once()
        self.assertEqual([r["verdict"] for r in self.log(jdir)], ["shed"])
        write_dialog(self.dialog, [(now / 1000 - 5, "set a timer", "Timer set.")])
        room_files(room, now - 800, "make it ten")
        judge.poll_once()
        self.assertEqual(
            len(judge.jobs), 0
        )  # a conversation line is shed like plain talk
        rows = self.log(jdir)
        self.assertEqual([r["verdict"] for r in rows], ["shed", "shed"])
        self.assertTrue(rows[1]["convo"])
        room_files(room, now - 700, "hey Iris lovely")  # name-like keeps its priority
        judge.poll_once()
        self.assertEqual(len(judge.jobs), 1)

    def test_a_stale_exchange_is_never_shown_as_the_conversation(self):
        # only a room line to her opens the conversation: the day-old exchange stays out
        _j, _jdir, _s, seen = self.run_line(
            "and tomorrow",
            dialog=[(86400, "old question", "Old answer.")],
            routes=[(10, "wake", "Iris what's the weather")],
        )
        self.assertEqual(seen[0][1]["dialog"], [])
        # a stale one beside a fresh one: only the fresh one
        _j, _jdir, _s, seen = self.run_line(
            "and tomorrow",
            dialog=[(86400, "old question", "Old answer."), (20, "weather", "Sunny.")],
            routes=[(10, "wake", "Iris what's the weather")],
        )
        self.assertEqual([d[1] for d in seen[0][1]["dialog"]], ["weather"])

    def test_an_exchange_newer_than_the_line_is_not_shown(self):
        _j, _jdir, _s, seen = self.run_line(
            "and tomorrow",
            dialog=[(-3600, "later", "Later."), (-2, "just after", "Fine.")],
        )
        self.assertEqual([d[1] for d in seen[0][1]["dialog"]], ["just after"])

    def test_room_route_alone_has_a_shorter_window(self):
        _j, _jdir, _s, seen = self.run_line(
            "and tomorrow", routes=[(60, "wake", "Iris what's the weather")]
        )
        self.assertEqual(
            seen[0][1], {}
        )  # past the 45 s default, within IRIS_JUDGE_CONVO_S
        os.environ["IRIS_JUDGE_CONVO_ROOM_S"] = "90"
        _j, _jdir, _s, seen = self.run_line(
            "and tomorrow", routes=[(60, "wake", "Iris what's the weather")]
        )
        self.assertEqual(seen[0][1]["dialog"], [])

    def test_prompt_lists_the_conversation_before_the_room(self):
        dialog = [(60.0, "play some music", "Playing."), (12.0, "next", "x" * 400)]
        text = ij.build_user_prompt([(5.0, "(to Iris) next")], "the last one", dialog)
        self.assertTrue(text.startswith("His conversation with Iris, oldest first:"))
        self.assertLess(text.index("He: play some music"), text.index("He: next"))
        self.assertLess(text.index("He: next"), text.index("Earlier in the room"))
        self.assertIn("[60 s ago] He: play some music\nIris: Playing.", text)
        self.assertIn("Iris: " + "x" * 200 + "\n", text)
        self.assertNotIn("x" * 201, text)
        self.assertLess(text.index("(to Iris) next"), text.index("the last one"))

    def test_prompt_is_unchanged_outside_a_conversation(self):
        context = [(30.0, "first line"), (5.0, "second line")]
        expected = (
            "Earlier in the room, oldest first:\n[30 s ago] first line\n"
            "[5 s ago] second line\n\nLAST utterance:\n<<<\nthe last one\n>>>\n\n"
            "Is the LAST utterance for Iris? YES or NO."
        )
        self.assertEqual(ij.build_user_prompt(context, "the last one"), expected)
        self.assertEqual(ij.build_user_prompt(context, "the last one", None), expected)
        empty = ij.build_user_prompt([], "x")
        self.assertIn("(nothing)", empty)
        self.assertEqual(ij.system_prompt(), ij.SYSTEM_PROMPT)
        self.assertEqual(ij.system_prompt(None), ij.SYSTEM_PROMPT)
        self.assertEqual(ij.system_prompt([]), ij.SYSTEM_PROMPT + ij.CONVO_RULE)

    def test_the_request_body_uses_the_conversation_prompt_only_in_one(self):
        bodies = []
        model = FakeModel(lambda prompt: "NO")
        self.addCleanup(model.close)
        for dialog in (None, [(9.0, "hi", "Hello.")]):
            ij.ask_model(model.url, "m", [], "text", 2.0, dialog=dialog)
        bodies = model.requests
        self.assertEqual(bodies[0]["messages"][0]["content"], ij.SYSTEM_PROMPT)
        self.assertNotIn("conversation", bodies[0]["messages"][1]["content"])
        self.assertIn(ij.CONVO_RULE, bodies[1]["messages"][0]["content"])
        self.assertIn("He: hi", bodies[1]["messages"][1]["content"])

    def test_report_counts_convo(self):
        h = int(time.mktime((2026, 12, 12, 10, 0, 0, 0, 0, -1)) * 1000)
        rows = [
            {
                "heard_ms": h,
                "mode": "name",
                "sent": True,
                "verdict": "yes",
                "latency_s": 0.5,
                "spooled": True,
                "convo": True,
            },
            {
                "heard_ms": h + 1,
                "mode": "name",
                "sent": True,
                "verdict": "no",
                "latency_s": 0.5,
                "spooled": False,
            },
        ]
        stats = ij.summarise(rows, [])
        self.assertEqual(stats[("2026-12-12", "name")]["convo"], 1)
        report = ij.build_report(rows, [], days=3, today=datetime.date(2026, 12, 13))
        self.assertIn("| convo |", report)
        self.assertIn("## Totals by mode", report)

    def test_bench_passes_the_dialog_to_the_model(self):
        cases = os.path.join(self.home, "cases.jsonl")
        rows = [
            {
                "context": [],
                "text": "and tomorrow",
                "for_iris": True,
                "dialog": [{"ago": 8, "said": "weather", "reply": "Sunny."}],
            },
            {"context": [], "text": "plain talk", "for_iris": False},
        ]
        with open(cases, "w") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rows))
        loaded = ij.load_cases(cases)
        got = []

        def ask(url, model, ctx, text, t, dialog=None):
            got.append((text, dialog))
            return "YES" if dialog else "NO"

        row, wrong = ij.bench_mode("name", loaded, ij.Config(), 1, ask)
        self.assertEqual(got, [("and tomorrow", [(8.0, "weather", "Sunny.")])])
        self.assertEqual((row[2], row[3], row[4]), ("1", "0", "0"))  # TP FP FN
        self.assertEqual(wrong, [])
        got.clear()
        ij.bench_mode("name", loaded, ij.Config(), 1, ask, use_dialog=False)
        self.assertEqual(got, [])  # without the dialog "and tomorrow" is not name-like
        with open(cases, "w") as fh:
            fh.write(json.dumps({"text": "x", "for_iris": True, "dialog": "no"}) + "\n")
        with self.assertRaises(TypeError):
            ij.load_cases(cases)


class Settings(Base):
    def test_non_positive_and_junk_fall_back_with_a_log_line(self):
        for bad in ("0", "-3", "nan", "inf", "abc"):
            os.environ["IRIS_JUDGE_TIMEOUT_S"] = bad
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(ij.Config().timeout_s, 4.0, bad)
            self.assertIn("IRIS_JUDGE_TIMEOUT_S", err.getvalue())
        for name in ("IRIS_JUDGE_MAX_PER_MIN", "IRIS_JUDGE_LOG_DAYS"):
            os.environ[name] = "0"
            with contextlib.redirect_stderr(io.StringIO()):
                cfg = ij.Config()
            self.assertGreater(cfg.max_per_min, 0)
            self.assertGreater(cfg.log_days, 0)
        os.environ["IRIS_JUDGE_TIMEOUT_S"] = "2.5"
        os.environ["IRIS_JUDGE_CONTEXT_N"] = "0"
        cfg = ij.Config()
        self.assertEqual((cfg.timeout_s, cfg.context_n), (2.5, 0))
        self.assertEqual((cfg.max_per_min, cfg.log_days), (20, 30))


class Prune(Base):
    DAYS = ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04")

    def room(self, size=1000):
        room = os.path.join(self.home, "room")
        for day in self.DAYS:
            for i in range(2):
                path = os.path.join(room, day, f"{i}.wav")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as fh:
                    fh.write(b"x" * (size // 2))
        return room

    def left(self, room):
        return sorted(d for d in os.listdir(room))

    def test_removes_oldest_days_only_while_over_the_size_limit(self):
        room = self.room()
        removed = ij.prune_room(room, 2500, 0, today="2026-12-04", free=lambda: 10**12)
        self.assertEqual([r[0] for r in removed], ["2026-12-01", "2026-12-02"])
        self.assertEqual(removed[0][1:], (2, 1000))
        self.assertEqual(self.left(room), ["2026-12-03", "2026-12-04"])

    def test_nothing_removed_under_the_limits(self):
        room = self.room()
        self.assertEqual(
            ij.prune_room(room, 10**9, 0, today="2026-12-04", free=lambda: 10**12), []
        )
        self.assertEqual(len(self.left(room)), 4)

    def test_never_removes_today(self):
        room = self.room()
        ij.prune_room(room, 0, 0, today="2026-12-04", free=lambda: 10**12)
        self.assertEqual(self.left(room), ["2026-12-04"])

    def test_free_space_limit_stops_once_met(self):
        room = self.room()

        def free():
            return 1000 + (4000 - ij.tree_stats(room)[1])

        removed = ij.prune_room(room, 10**12, 2500, today="2026-12-04", free=free)
        self.assertEqual([r[0] for r in removed], ["2026-12-01", "2026-12-02"])

    def test_other_names_are_left_alone(self):
        room = self.room()
        os.makedirs(os.path.join(room, "notes"))
        with open(os.path.join(room, "stray.json"), "w") as fh:
            fh.write("{}")
        ij.prune_room(room, 0, 0, today="2026-12-04", free=lambda: 10**12)
        self.assertEqual(self.left(room), ["2026-12-04", "notes", "stray.json"])

    def test_trim_jsonl_keeps_recent_rows_atomically(self):
        path = os.path.join(self.home, "log.jsonl")
        now = 1_800_000_000_000
        rows = [
            {"heard_ms": now - 40 * ij.DAY_MS, "text": "old"},
            {"heard_ms": now - 1000, "text": "new"},
            {"heard_ms": now - 40 * ij.DAY_MS, "at": now - 1000, "outcome": "handled"},
            {"outcome": "no stamp"},
        ]
        with open(path, "w") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rows) + "{torn")
        self.assertEqual(ij.trim_jsonl(path, 30, now=now), 2)
        kept = ij.read_jsonl(path)
        self.assertEqual(
            [r.get("text") or r.get("outcome") for r in kept],
            ["new", "handled", "no stamp"],
        )
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual([f for f in os.listdir(self.home) if f.endswith(".tmp")], [])
        self.assertEqual(ij.trim_jsonl(path, 30, now=now), 0)
        self.assertEqual(ij.trim_jsonl(os.path.join(self.home, "none"), 30), 0)

    def test_run_prune_end_to_end_prints_no_text(self):
        room, jdir = os.path.join(self.home, "room"), os.path.join(self.home, "judge")
        os.environ.update(
            ROOM_DIR=room,
            IRIS_JUDGE_DIR=jdir,
            IRIS_ROOM_MAX_GB="0.000001",
            IRIS_ROOM_MIN_FREE_GB="0.000001",
        )
        today = ij.utc_day(ij.now_ms())
        for day in ("2020-01-01", "2020-01-02", today):
            path = os.path.join(room, day, "1.json")
            write_json(path, {"text": "PRIVATE WORDS", "pad": "x" * 2000})
        write_json(os.path.join(jdir, "log.jsonl"), {"heard_ms": 5, "text": "PRIVATE"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ij.main(["prune"]), 0)
        self.assertEqual(sorted(os.listdir(room)), [today])
        self.assertIn("removed room day 2020-01-01", out.getvalue())
        self.assertNotIn("PRIVATE", out.getvalue())
        self.assertEqual(ij.read_jsonl(os.path.join(jdir, "log.jsonl")), [])


class BenchDefault(Base):
    def test_cases_default_to_the_installed_copy(self):
        args = ij.build_parser().parse_args(["bench"])
        self.assertEqual(
            args.cases, os.path.expanduser("~/.local/share/iris/judge-cases.jsonl")
        )

    def test_missing_cases_file_is_a_usage_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = ij.main(["bench", "--cases", os.path.join(self.home, "none.jsonl")])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()

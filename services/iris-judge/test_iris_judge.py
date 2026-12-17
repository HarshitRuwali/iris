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


class DaemonStep(Helpers):
    def test_end_to_end_against_a_fake_model(self):
        model = FakeModel(
            lambda prompt: "YES" if "turn on the lamp" in prompt else "NO"
        )
        self.addCleanup(model.close)
        os.environ["IRIS_JUDGE_URL"] = model.url
        judge, room, spool, jdir = self.make()
        now = ij.now_ms()
        room_files(room, now - 2000, "the pasta needs ten minutes", route="ignored")
        room_files(
            room, now - 1000, "good morning Iris turn on the lamp", route="ignored"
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
        self.assertEqual(session["text"], "good morning Iris turn on the lamp")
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
        judge, room, _spool, jdir = self.make(ask=lambda *a: seen.append(a) or "NO")
        now = ij.now_ms()
        room_files(room, now - 3000, "Iris what's the weather", route="wake")
        room_files(room, now - 1000, "and tomorrow", route="ignored")
        judge.poll_once()
        judge.work_one()
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][2][0][1], "Iris what's the weather")
        self.assertEqual(len(self.log(jdir)), 1)

    def test_name_mode_skips_plain_talk_and_logs_it(self):
        called = []
        judge, room, _spool, jdir = self.make(ask=lambda *a: called.append(a) or "NO")
        os.environ["IRIS_JUDGE_MODE"] = "name"
        room_files(room, ij.now_ms() - 500, "what do you want for dinner")
        judge.poll_once()
        self.assertFalse(judge.work_one())
        self.assertEqual(called, [])
        row = self.log(jdir)[0]
        self.assertEqual((row["verdict"], row["sent"]), ("skipped", False))

    def test_off_judges_nothing(self):
        judge, room, _spool, jdir = self.make(ask=lambda *a: "YES")
        os.environ["IRIS_JUDGE_MODE"] = "off"
        room_files(room, ij.now_ms() - 500, "hello Iris")
        judge.poll_once()
        self.assertFalse(judge.work_one())
        self.assertEqual(self.log(jdir), [])

    def test_late_yes_is_not_spooled(self):
        judge, room, spool, jdir = self.make(ask=lambda *a: "YES")
        room_files(room, ij.now_ms() - 20000, "hello Iris")
        os.environ["IRIS_JUDGE_MAX_AGE_S"] = "6"
        judge.config = ij.Config()
        judge.poll_once()
        judge.work_one()
        row = self.log(jdir)[0]
        self.assertEqual((row["verdict"], row["spooled"]), ("late", False))
        self.assertFalse(os.path.exists(spool) and os.listdir(spool))

    def test_answer_that_arrives_late_is_late(self):
        def slow(*_args):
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
        def down(*_args):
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
        judge, room, spool, jdir = self.make(ask=lambda *a: "perhaps")
        room_files(room, ij.now_ms() - 100, "hello Iris")
        judge.poll_once()
        judge.work_one()
        self.assertEqual(self.log(jdir)[0]["verdict"], "unparsed")
        self.assertFalse(os.path.exists(spool) and os.listdir(spool))

    def test_queue_sheds_the_oldest(self):
        judge, room, _spool, jdir = self.make(ask=lambda *a: "NO")
        now = ij.now_ms()
        for i in range(5):
            room_files(room, now - 1000 + i, f"hello Iris number {i}")
        judge.poll_once()
        shed = [r for r in self.log(jdir) if r["verdict"] == "shed"]
        self.assertEqual([r["heard_ms"] for r in shed], [now - 1000, now - 999])
        self.assertTrue(all("text" not in r for r in shed))
        self.assertEqual(len(judge.jobs), ij.QUEUE_MAX)

    def test_bad_json_and_missing_wav_do_not_crash(self):
        judge, room, spool, jdir = self.make(ask=lambda *a: "YES")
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
        row, _ = ij.bench_mode("name", loaded, cfg, 1, lambda *a: "YES")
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
        judge, room, _spool, _jdir = self.make(ask=lambda *a: "NO")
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
        judge, room, spool, _jdir = self.make(ask=lambda *a: "YES")
        room_files(room, ij.now_ms() - 300, "hello Iris")
        judge.poll_once()
        judge.work_one()
        self.assertEqual(len([f for f in os.listdir(spool) if f.endswith(".wav")]), 1)

    def test_speaking_entries_are_neither_candidates_nor_context(self):
        seen = []
        judge, room, _spool, jdir = self.make(ask=lambda *a: seen.append(a) or "NO")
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
        judge, room, _spool, jdir = self.make(ask=lambda *a: "NO")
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
        judge, room, spool, jdir = self.make(ask=lambda *a: "YES")
        now = ij.now_ms()
        room_files(room, now - 1500, "hello Iris please")
        room_files(room, now - 1500 + offset_ms, "Iris stop", route=route)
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
        judge, room, _spool, jdir = self.make(ask=lambda *a: calls.append(a) or "NO")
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

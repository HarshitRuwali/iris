"""Run: python3 -I services/iris-notify/tests/test_sources.py (from the repo root).

Each source: meetings (iris-mail), T3 finished (the digest), the end-of-day wrap and the weekly
summary (journals), alerts (alerts.jsonl). The clock, presence, spool, Matrix, iris-mail,
the digest and the journals are fakes (see fakes.py).
"""

import contextlib
import io
import json
import pathlib
import sys
import unittest
from collections import Counter

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes
import iris_notify as notify
import iris_notify_journal as journal
import iris_notify_meetings as meetings
import iris_notify_t3 as t3
import iris_notify_weekly as weekly
import iris_notify_wrap as wrap
from fakes import FakeDeps, Sandbox, digest, meeting_json
from iris_notify_core import MATRIX, SPEAK


class Base(unittest.TestCase):
    env = None

    def setUp(self):
        self.box = Sandbox(self.env)
        self.deps = FakeDeps()
        self.deps.set_presence("home")
        self.addCleanup(self.box.cleanup)

    def tick(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            actions = notify.tick(self.box.cfg, self.deps, self.box.state)
        self.stderr = err.getvalue()
        return actions

    def refresh_presence(self):
        state = self.deps.presence_data.get("state", "home")
        self.deps.set_presence(state)


class Meetings(Base):
    def calendar(self, *events):
        self.deps.mail_result = (0, meeting_json(*events), "")

    def test_announces_once_at_the_lead_time(self):
        self.calendar(("e1", "2026-11-27T12:15:00+05:30", "Standup"))
        self.tick()
        self.assertEqual(self.deps.spoken, ["Standup starts in 15 minutes."])
        for _ in range(4):  # past the gap between announcements, event still ahead
            self.deps.clock.advance(60)
            self.refresh_presence()
            self.tick()
        self.assertEqual(self.deps.spoken, ["Standup starts in 15 minutes."])
        self.assertEqual(self.box.state.queue, [])

    def test_nothing_before_the_lead_time(self):
        self.calendar(
            ("e1", "2026-11-27 12:16:00".replace(" ", "T") + "+05:30", "Standup")
        )
        self.tick()
        self.assertEqual(self.deps.spoken, [])
        self.deps.clock.advance(70)
        self.tick()
        self.assertEqual(len(self.deps.spoken), 1)

    def test_lead_time_is_a_setting(self):
        box = Sandbox({"IRIS_NOTIFY_MEETING_MINUTES": "5"})
        self.addCleanup(box.cleanup)
        self.calendar(("e1", "2026-11-27T12:10:00+05:30", "Standup"))
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(self.deps.spoken, [])
        self.deps.clock.advance(300)
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(self.deps.spoken, ["Standup starts in 5 minutes."])

    def test_late_added_event_is_announced_with_the_real_minutes(self):
        self.calendar(("e1", "2026-11-27T12:07:00+05:30", "Dentist"))
        self.tick()
        self.assertEqual(self.deps.spoken, ["Dentist starts in 7 minutes."])

    def test_started_all_day_and_sensitive_events(self):
        self.calendar(
            ("old", "2026-11-27T11:59:00+05:30", "Started"),
            {
                "account": "personal",
                "id": "ad",
                "start": "2026-11-27",
                "end": "2026-11-28",
                "all_day": True,
                "title": "Holiday",
            },
            {
                "account": "personal",
                "id": "s1",
                "start": "2026-11-27T12:10:00+05:30",
                "end": "2026-11-27T13:00:00+05:30",
                "all_day": False,
                "title": None,
                "sensitive": True,
            },
        )
        self.tick()
        self.assertEqual(self.deps.spoken, ["A meeting starts in 10 minutes."])

    def test_asks_iris_mail_for_the_personal_account_only(self):
        self.calendar()
        self.tick()
        self.assertEqual(
            self.deps.mail_calls,
            [
                [
                    "calendar",
                    "upcoming",
                    "--hours",
                    "2",
                    "--json",
                    "--account",
                    "personal",
                ]
            ],
        )

    def test_the_calendar_is_asked_at_most_every_five_minutes(self):
        self.calendar()
        for _ in range(4):
            self.tick()
            self.deps.clock.advance(60)
            self.refresh_presence()
        self.assertEqual(len(self.deps.mail_calls), 1)
        self.deps.clock.advance(60)
        self.tick()
        self.assertEqual(len(self.deps.mail_calls), 2)

    def test_not_signed_in_is_silent_and_logged_once_a_day(self):
        for message in (
            "iris-mail: error: Gmail is not authorised yet for the account 'personal'",
            "iris-mail: error: argument command: invalid choice: 'calendar'",
        ):
            self.deps.mail_result = (1, "", message)
            self.box.state.data.pop("meetings", None)
            self.tick()
            self.assertEqual(self.deps.spoken, [])
            self.assertEqual(
                self.box.state.section("meetings")["status"], "not_signed_in"
            )
        self.deps.clock.advance(301)
        self.tick()
        self.assertEqual(self.stderr, "")  # the same day: no second line
        self.deps.clock.advance(86400)
        self.tick()
        self.assertIn("not signed in", self.stderr)

    def test_not_signed_in_logs_its_first_line(self):
        self.tick()
        self.assertIn("not signed in", self.stderr)
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(self.deps.posts, [])

    def test_other_failures_are_silent(self):
        self.deps.mail_result = (1, "", "iris-mail: error: HTTP 500")
        self.tick()
        self.assertEqual(self.box.state.section("meetings")["status"], "error")
        self.deps.mail_result = (0, "not json", "")
        self.deps.clock.advance(301)
        self.tick()
        self.assertEqual(self.deps.spoken, [])

    def test_away_posts_the_heads_up(self):
        self.deps.set_presence("away")
        self.calendar(("e1", "2026-11-27T12:15:00+05:30", "Standup"))
        self.tick()
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(self.deps.personal_posts(), ["Standup starts in 15 minutes."])

    def test_the_source_can_be_switched_off(self):
        box = Sandbox({"IRIS_NOTIFY_MEETINGS": "0"})
        self.addCleanup(box.cleanup)
        self.calendar(("e1", "2026-11-27T12:15:00+05:30", "Standup"))
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual((self.deps.mail_calls, self.deps.spoken), ([], []))

    def test_the_announced_list_is_pruned(self):
        self.calendar(("e1", "2026-11-27T12:15:00+05:30", "Standup"))
        self.tick()
        self.deps.clock.advance(86400 + 600)
        self.calendar()
        self.tick()
        self.assertEqual(self.box.state.section("meetings")["announced"], {})


class T3(Base):
    def threads(self, *states, env="deskbox", work=False, project="iris", stamp=None):
        rows = [
            (f"t{i}", f"Thread {i}", s, *([stamp] if stamp else []))
            for i, s in enumerate(states)
        ]
        self.deps.digest_data = digest((env, work, [(project, rows)]))

    def test_first_start_does_not_flood(self):
        self.threads("done", "error", "waiting", "idle")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.deps.posts, [])

    def test_a_thread_seen_running_is_announced_when_it_finishes(self):
        self.threads("running")
        self.tick()
        self.threads("done", stamp="2026-11-27T10:00:00Z")
        self.tick()
        self.assertEqual(self.deps.personal_posts(), ["iris: Thread 0 finished"])

    def test_failed_and_waiting_words(self):
        self.threads("running", "running")
        self.tick()
        self.deps.digest_data["environments"][0]["projects"][0]["threads"][0][
            "state"
        ] = "error"
        self.deps.digest_data["environments"][0]["projects"][0]["threads"][1][
            "state"
        ] = "waiting"
        self.tick()
        self.assertEqual(
            sorted(self.deps.personal_posts()),
            ["iris: Thread 0 failed", "iris: Thread 1 needs an answer"],
        )

    def test_a_thread_never_seen_running_is_not_announced(self):
        self.threads("done")
        self.tick()
        self.threads("done", stamp="2026-11-27T10:00:00Z")
        self.tick()
        self.assertEqual(self.deps.posts, [])

    def test_announced_once(self):
        self.threads("running")
        self.tick()
        self.threads("done", stamp="2026-11-27T10:00:00Z")
        self.tick()
        self.tick()
        self.assertEqual(len(self.deps.posts), 1)

    def test_a_second_run_is_announced_again(self):
        self.threads("running")
        self.tick()
        self.threads("done", stamp="2026-11-27T10:00:00Z")
        self.tick()
        self.threads("running", stamp="2026-11-27T11:00:00Z")
        self.tick()
        self.threads("done", stamp="2026-11-27T11:30:00Z")
        self.tick()
        self.assertEqual(len(self.deps.posts), 2)

    def test_idle_stopped_and_vanished_threads_are_silent(self):
        self.threads("running", "running")
        self.tick()
        self.threads("stopped")
        self.tick()
        self.assertEqual(self.deps.posts, [])
        self.assertEqual(self.box.state.section("t3")["running"], {})

    def test_results_are_matrix_only_even_when_home(self):
        self.threads("running")
        self.tick()
        self.threads("done", stamp="2026-11-27T10:00:00Z")
        self.tick()
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(len(self.deps.posts), 1)

    def test_no_project_threads_use_the_environment_name(self):
        self.threads("running", project="No project", env="devbox")
        self.tick()
        self.threads(
            "done", project="No project", env="devbox", stamp="2026-11-27T10:00:00Z"
        )
        self.tick()
        self.assertEqual(self.deps.personal_posts(), ["devbox: Thread 0 finished"])

    def test_work_environment_goes_to_the_work_room_only(self):
        self.threads("running", env="acmecorp", work=True, project="billing-api")
        self.tick()
        self.threads(
            "done",
            env="acmecorp",
            work=True,
            project="billing-api",
            stamp="2026-11-27T10:00:00Z",
        )
        self.tick()
        self.assertEqual(self.deps.personal_posts(), [])
        self.assertEqual(self.deps.work_posts(), ["billing-api: Thread 0 finished"])

    def test_a_work_term_marks_a_thread_as_work(self):
        # The relay's rule (iris_work): whole words, so the run-together spelling is a term of
        # its own (the t3-digest lists both).
        self.deps.terms = ["billing api", "billingapi"]
        self.threads("running", project="No project", env="devbox")
        self.deps.digest_data["environments"][0]["projects"][0]["threads"][0][
            "title"
        ] = "BillingAPI deploy"
        self.tick()
        self.deps.digest_data["environments"][0]["projects"][0]["threads"][0].update(
            state="done", updated_at="2026-11-27T10:00:00Z"
        )
        self.tick()
        self.assertEqual(self.deps.personal_posts(), [])
        self.assertEqual(len(self.deps.work_posts()), 1)

    def test_work_without_a_work_room_leaves_no_post_at_all(self):
        self.deps.work = None
        self.threads("running", env="acmecorp", work=True)
        self.tick()
        self.threads("done", env="acmecorp", work=True, stamp="2026-11-27T10:00:00Z")
        self.tick()
        self.assertEqual(self.deps.posts, [])
        self.assertNotIn("Thread 0", self.stderr)  # work titles never reach the log

    def test_no_digest_is_silent(self):
        self.deps.digest_data = None
        self.assertEqual(self.tick(), [])

    def test_finished_counts_skip_work_threads(self):
        self.threads("running", env="acmecorp", work=True)
        self.tick()
        self.threads("done", env="acmecorp", work=True, stamp="2026-11-27T10:00:00Z")
        self.tick()
        self.assertEqual(self.box.state.section("t3").get("finished", {}), {})

    def test_the_source_can_be_switched_off(self):
        box = Sandbox({"IRIS_NOTIFY_T3": "0"})
        self.addCleanup(box.cleanup)
        self.threads("running")
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(box.state.section("t3"), {})


def listen(stamp, body="WAKE audio_s=1.7 decode_s=0.11 (waiting for command)"):
    return f"{stamp} deskbox bash[1]: t=242.6 {body}"


def relay(stamp, msg):
    return f"{stamp} deskbox python3[2]: {stamp[11:19]} {msg}"


LATENCY = (
    "latency: first_text=1.0 first_audio={fa} synth=0.2 run=2.0 path={path} listen=1.3"
)


class Wrap(Base):
    def journals(self):
        day = "2026-11-27T"
        self.deps.journals["iris-listen"] = "\n".join(
            [
                listen(day + "09:00:00+05:30"),
                listen(day + "10:00:00+05:30"),
                listen(
                    day + "11:00:00+05:30",
                    "ignored (no wake phrase) audio_s=1.6 retry=1",
                ),
            ]
        )
        self.deps.journals["iris-voice-relay"] = "\n".join(
            [
                relay(day + "09:00:05+05:30", LATENCY.format(fa="0.9", path="local")),
                relay(day + "10:00:05+05:30", LATENCY.format(fa="2.0", path="fast")),
                relay(day + "10:30:00+05:30", "run run_ab12 (1 in parallel)"),
                relay(day + "10:31:00+05:30", "event run.failed"),
            ]
        )

    def test_not_before_the_time(self):
        self.deps.clock.set("2026-11-27 21:29")
        self.tick()
        self.assertEqual(self.deps.posts, [])

    def test_sent_once_at_the_time_to_matrix_even_when_home(self):
        self.journals()
        self.deps.clock.set("2026-11-27 21:30")
        self.deps.set_presence("home")
        self.tick()
        self.assertEqual(self.deps.spoken, [])
        (text,) = self.deps.personal_posts()
        self.assertEqual(
            text,
            "Iris today: 2 wakes, 2 commands (1 fast, 1 local), 1 Hermes run, 1 failure.",
        )
        self.deps.clock.advance(60)
        self.refresh_presence()
        self.tick()
        self.assertEqual(len(self.deps.posts), 1)

    def test_reads_the_journals_since_local_midnight(self):
        self.journals()
        self.deps.clock.set("2026-11-27 21:30")
        self.tick()
        self.assertEqual(
            {c[1] for c in self.deps.journal_calls}, {"2026-11-27 00:00:00"}
        )

    def test_a_late_wrap_is_skipped(self):
        self.deps.clock.set("2026-11-28 00:40")
        self.tick()
        self.deps.clock.set("2026-11-27 18:00")
        self.tick()
        self.assertEqual(self.deps.posts, [])

    def test_unreadable_journals_are_reported_not_guessed(self):
        self.deps.journals = {"iris-listen": None, "iris-voice-relay": None}
        self.deps.clock.set("2026-11-27 21:30")
        self.tick()
        self.assertIn("could not be read", self.deps.personal_posts()[0])

    def test_finished_threads_are_counted(self):
        self.box.state.section("t3")["finished"] = {
            "2026-11-27": {"done": 3, "error": 1}
        }
        self.deps.clock.set("2026-11-27 21:30")
        self.tick()
        self.assertIn("T3: 3 finished, 1 failed.", self.deps.personal_posts()[0])

    def test_wrap_time_is_a_setting(self):
        box = Sandbox({"IRIS_NOTIFY_WRAP_AT": "22:00"})
        self.addCleanup(box.cleanup)
        self.deps.clock.set("2026-11-27 21:45")
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(self.deps.posts, [])
        self.deps.clock.set("2026-11-27 22:00")
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(len(self.deps.posts), 1)

    def test_the_source_can_be_switched_off(self):
        box = Sandbox({"IRIS_NOTIFY_WRAP": "0"})
        self.addCleanup(box.cleanup)
        self.deps.clock.set("2026-11-27 21:30")
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual((self.deps.posts, self.deps.journal_calls), ([], []))


class Weekly(Base):
    def setUp(self):
        super().setUp()
        self.deps.clock.set("2026-11-29 20:00")  # a Sunday
        day = lambda d: f"2026-11-{d}T10:00:00+05:30"
        self.deps.journals["iris-listen"] = "\n".join(
            [
                listen(day(23)),
                listen(day(23)),
                listen(day(29)),
                listen(day(28), "x retry=2 audio_s=1"),
            ]
        )
        self.deps.journals["iris-voice-relay"] = "\n".join(
            [
                relay(day(23), LATENCY.format(fa="1.0", path="local")),
                relay(day(24), LATENCY.format(fa="3.0", path="local")),
                relay(day(24), LATENCY.format(fa="2.0", path="fast")),
                relay(day(25), LATENCY.format(fa="10.0", path="hermes")),
                relay(day(25), "ignored as background audio"),
                relay(day(26), "ignored as background audio"),
                relay(day(26), "event run.failed"),
            ]
        )

    def test_the_summary(self):
        self.tick()
        self.assertEqual(self.deps.spoken, [])
        (text,) = self.deps.personal_posts()
        self.assertEqual(
            text.splitlines(),
            [
                "Iris this week (Mon 23 Nov to Sun 29 Nov)",
                "Wakes: 3 (Mon 2, Tue 0, Wed 0, Thu 0, Fri 0, Sat 0, Sun 1)",
                "False wakes (dropped as background audio): 2",
                "Answers: 4 (local 2, fast 1, hermes 1)",
                "First audio P50/P95: local 2.0/2.9 s, fast 2.0/2.0 s, hermes 10.0/10.0 s",
                "ASR retries: 1",
                "Failures: 1 Hermes runs failed",
            ],
        )

    def test_reads_seven_days(self):
        self.tick()
        self.assertEqual(
            {c[1] for c in self.deps.journal_calls}, {"2026-11-23 00:00:00"}
        )

    def test_only_on_the_day_and_hour(self):
        for when in ("2026-11-28 20:00", "2026-11-29 19:59", "2026-11-29 23:30"):
            self.deps.clock.set(when)
            self.tick()
        self.assertFalse(
            [t for _, t in self.deps.posts if t.startswith("Iris this week")]
        )

    def test_sent_once_a_week(self):
        self.tick()
        self.deps.clock.advance(600)
        self.refresh_presence()
        self.tick()
        self.assertEqual(len(self.deps.posts), 1)

    def test_without_the_latency_module_the_rest_still_posts(self):
        box = Sandbox({"IRIS_NOTIFY_LATENCY_DIR": str(self.box.dir / "nowhere")})
        self.addCleanup(box.cleanup)
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        text = self.deps.personal_posts()[0]
        self.assertIn("Answers: 4", text)
        self.assertNotIn("First audio", text)

    def test_unreadable_journals_are_reported(self):
        self.deps.journals = {"iris-listen": None, "iris-voice-relay": None}
        self.tick()
        self.assertIn("could not be read", self.deps.personal_posts()[0])

    def test_the_source_can_be_switched_off(self):
        box = Sandbox({"IRIS_NOTIFY_WEEKLY": "0"})
        self.addCleanup(box.cleanup)
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(self.deps.posts, [])

    def test_the_time_is_a_setting(self):
        box = Sandbox({"IRIS_NOTIFY_WEEKLY_AT": "Mon 09:00"})
        self.addCleanup(box.cleanup)
        self.assertEqual(box.cfg.weekly_at, (0, 9, 0))
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(self.deps.posts, [])


class Alerts(Base):
    def write(self, *lines):
        with open(self.box.cfg.alerts_file, "a", encoding="utf-8") as handle:
            handle.writelines(
                json.dumps(
                    {
                        "ts": 1.0,
                        "room": "Homelab Alerts",
                        "title": title,
                        "status": status,
                    }
                )
                + "\n"
                for title, status in lines
            )

    def test_no_file_is_silent(self):
        self.assertEqual(self.tick(), [])

    def test_the_first_read_learns_the_open_alerts_without_announcing(self):
        self.write(
            ("DiskFull", "firing"), ("HighLoad", "firing"), ("HighLoad", "resolved")
        )
        self.tick()
        self.assertEqual((self.deps.spoken, self.deps.posts), ([], []))
        self.assertEqual(self.box.state.section("alerts")["open"], ["DiskFull"])

    def test_a_new_firing_alert_is_spoken_when_home(self):
        self.write(("Old", "firing"))
        self.tick()
        self.write(("DiskFull", "firing"))
        self.deps.clock.advance(60)
        self.refresh_presence()
        self.tick()
        self.assertEqual(self.deps.spoken, ["Alert: DiskFull."])

    def test_a_new_firing_alert_is_posted_when_away(self):
        self.deps.set_presence("away")
        self.write(("Old", "firing"))
        self.tick()
        self.write(("DiskFull", "firing"))
        self.tick()
        self.assertEqual(
            (self.deps.spoken, self.deps.personal_posts()), ([], ["Alert: DiskFull"])
        )

    def test_an_open_alert_is_not_announced_twice_but_a_reopened_one_is(self):
        self.write(("Old", "firing"))
        self.tick()
        self.write(("A", "firing"), ("A", "firing"))
        self.tick()
        self.assertEqual(self.deps.spoken, ["Alert: A."])
        self.deps.clock.advance(130)
        self.refresh_presence()
        self.write(("A", "resolved"))
        self.tick()
        self.assertEqual(len(self.deps.spoken), 1)
        self.write(("A", "firing"))
        self.deps.clock.advance(130)
        self.refresh_presence()
        self.tick()
        self.assertEqual(len(self.deps.spoken), 2)

    def test_resolved_alone_says_nothing(self):
        self.write(("Old", "firing"))
        self.tick()
        self.write(("Old", "resolved"))
        self.tick()
        self.assertEqual((self.deps.spoken, self.deps.posts), ([], []))

    def test_a_half_written_line_waits(self):
        self.write(("Old", "firing"))
        self.tick()
        with open(self.box.cfg.alerts_file, "a", encoding="utf-8") as handle:
            handle.write('{"title": "Half", "status": "fir')
        self.tick()
        self.assertEqual(self.deps.spoken, [])
        with open(self.box.cfg.alerts_file, "a", encoding="utf-8") as handle:
            handle.write('ing"}\n')
        self.tick()
        self.assertEqual(self.deps.spoken, ["Alert: Half."])

    def test_a_rotated_file_is_read_again_from_the_start(self):
        self.write(("Old", "firing"), ("Filler", "firing"), ("Filler2", "firing"))
        self.tick()
        self.box.cfg.alerts_file.write_text("")
        self.write(("Fresh", "firing"))
        self.tick()
        self.assertEqual(self.deps.spoken, ["Alert: Fresh."])

    def test_garbage_lines_are_skipped(self):
        self.write(("Old", "firing"))
        self.tick()
        with open(self.box.cfg.alerts_file, "a", encoding="utf-8") as handle:
            handle.write("not json\n[]\n{}\n")
        self.write(("Real", "firing"))
        self.tick()
        self.assertEqual(self.deps.spoken, ["Alert: Real."])

    def test_the_source_can_be_switched_off(self):
        box = Sandbox({"IRIS_NOTIFY_ALERTS": "0"})
        self.addCleanup(box.cleanup)
        box.cfg.alerts_file.write_text(
            json.dumps({"title": "X", "status": "firing"}) + "\n"
        )
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(box.state.section("alerts"), {})


class Speaker(Base):
    """The speaker source: one notice per change between silent and audible, never one per
    tick, a risk worded as a risk, and nothing for an answer that could not be read."""

    def set(self, verdict, text=""):
        self.deps.speaker_answer = (verdict, text)

    def test_a_speaker_that_is_fine_says_nothing_then_or_later(self):
        for _ in range(3):
            self.tick()
        self.assertEqual((self.deps.spoken, self.deps.posts), ([], []))
        self.assertIs(self.box.state.section("speaker")["silent"], False)

    def test_silent_is_posted_once_with_the_fix_and_never_spoken(self):
        self.set("silent", "the card's volume is at its minimum. Fix: do the thing")
        for _ in range(4):
            self.tick()
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(
            self.deps.personal_posts(),
            ["Speaker silent: the card's volume is at its minimum. Fix: do the thing"],
        )

    def test_audible_again_is_posted_once_and_the_cycle_repeats(self):
        self.set("silent", "muted")
        self.tick()
        self.set("ok")
        self.tick()
        self.tick()
        self.set("silent", "muted again")
        self.tick()
        self.assertEqual(
            self.deps.personal_posts(),
            [
                "Speaker silent: muted",
                "Speaker audible again.",
                "Speaker silent: muted again",
            ],
        )

    def test_a_card_at_risk_is_never_called_silent(self):
        # a bogus dB range, no rule, the sink at 100 %: audible now
        self.set("risk", "no soft-mixer rule. Fix: install it")
        for _ in range(3):
            self.tick()
        posts = self.deps.personal_posts()
        self.assertEqual(
            posts,
            ["Speaker at risk of going silent: no soft-mixer rule. Fix: install it"],
        )
        self.assertNotIn("Speaker silent", "".join(posts))
        self.assertNotIn("audible again", "".join(posts))
        # fixed: nothing more is said, and it was never silent so no "audible again"
        self.set("ok")
        self.tick()
        self.assertEqual(len(self.deps.personal_posts()), 1)

    def test_silent_after_a_risk_then_audible_again_is_said_correctly(self):
        self.set("risk", "r")
        self.tick()
        self.set("silent", "s")
        self.tick()
        self.set("risk", "r")
        self.tick()
        self.assertEqual(
            self.deps.personal_posts(),
            [
                "Speaker at risk of going silent: r",
                "Speaker silent: s",
                "Speaker audible again.",
                "Speaker at risk of going silent: r",
            ],
        )

    def test_an_unreadable_speaker_changes_nothing(self):
        self.set("silent", "muted")
        self.tick()
        self.set("unknown")
        self.tick()
        self.set("silent", "muted")
        self.tick()  # still silent: no second alert, and no "audible again" in between
        self.set("something new")
        self.tick()  # an answer this version does not know changes nothing either
        self.assertEqual(self.deps.personal_posts(), ["Speaker silent: muted"])

    def test_silent_at_the_first_look_is_reported(self):
        self.set("silent", "muted")
        self.assertEqual(len(self.tick()), 1)

    def test_status_reads_a_state_it_does_not_know_as_unchecked(self):
        self.assertEqual(notify.speaker_line(None, False), "not checked yet")
        self.assertEqual(notify.speaker_line(["x"], False), "not checked yet")
        self.assertEqual(notify.speaker_line(True, False), "silent now")
        self.assertEqual(
            notify.speaker_line(False, True), "audible, at risk of going silent"
        )
        self.box.state.section("speaker")["silent"] = "odd"
        facts = notify.facts(self.box.cfg, self.deps, self.box.state)
        self.assertEqual(notify.render_status(facts).count("speaker"), 1)

    def test_the_source_can_be_switched_off(self):
        box = Sandbox({"IRIS_NOTIFY_SPEAKER": "0"})
        self.addCleanup(box.cleanup)
        self.set("silent", "muted")
        with contextlib.redirect_stderr(io.StringIO()):
            notify.tick(box.cfg, self.deps, box.state)
        self.assertEqual(self.deps.posts, [])


class Isolation(Base):
    def test_a_broken_source_does_not_stop_the_others(self):
        self.deps.digest = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        self.deps.mail_result = (
            0,
            meeting_json(("e1", "2026-11-27T12:15:00+05:30", "Standup")),
            "",
        )
        self.tick()
        self.assertIn("source t3 failed", self.stderr)
        self.assertEqual(self.deps.spoken, ["Standup starts in 15 minutes."])

    def test_everything_off_does_nothing(self):
        box = Sandbox({"IRIS_NOTIFY": "0"})
        self.addCleanup(box.cleanup)
        self.deps.mail_result = (
            0,
            meeting_json(("e1", "2026-11-27T12:15:00+05:30", "Standup")),
            "",
        )
        self.assertEqual(notify.tick(box.cfg, self.deps, box.state), [])
        self.assertEqual(self.deps.mail_calls, [])


class Helpers(unittest.TestCase):
    def test_journal_tally_counts_the_documented_lines(self):
        listen_text = "\n".join(
            [
                listen("2026-11-27T09:00:00+05:30"),
                listen("2026-11-27T09:01:00+05:30", "SHADOW name wake audio_s=1"),
                listen("2026-11-27T09:02:00+05:30", "ignored (no wake phrase) retry=1"),
                "garbage",
            ]
        )
        relay_text = "\n".join(
            [relay("2026-11-27T09:00:05+05:30", LATENCY.format(fa="1", path="hermes"))]
        )
        counts = journal.tally(listen_text, relay_text, fakes.LOCAL)
        self.assertEqual(len(counts["wakes"]), 1)
        self.assertEqual(counts["asr_retries"], 1)
        self.assertEqual(counts["answers"], Counter({"hermes": 1}))

    def test_t3_work_terms_follow_the_relays_rules(self):
        deps = FakeDeps()
        deps.terms = ["billing api"]
        pattern = deps.work_pattern()
        # normalised: hyphens and case do not matter; the site term always counts
        self.assertTrue(t3.is_work({}, "No project", "Billing-API deploy", pattern))
        self.assertTrue(t3.is_work({}, "AcmeCorp", "x", pattern))
        self.assertFalse(t3.is_work({}, "iris", "lamp", pattern))
        # a term matches whole words only, as in the relay (not inside a longer word)
        self.assertFalse(t3.is_work({}, "iris", "billing apis", pattern))
        # the digest's work flag always wins
        self.assertTrue(t3.is_work({"work": True}, "iris", "lamp", pattern))

    def test_helpers_pick_the_expected_next_times(self):
        cfg = Sandbox().cfg
        local = fakes.at("2026-11-27 22:00")
        self.assertEqual(wrap.next_due(cfg, local), fakes.at("2026-11-28 21:30"))
        self.assertEqual(weekly.next_due(cfg, local), fakes.at("2026-11-29 20:00"))
        self.assertEqual(meetings.classify(0, "{}", "")[0], "error")
        self.assertIn(MATRIX, ("matrix",))
        self.assertIn(SPEAK, ("speak",))


if __name__ == "__main__":
    unittest.main()

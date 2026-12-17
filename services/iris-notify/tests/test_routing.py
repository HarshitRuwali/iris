"""Run: python3 -I services/iris-notify/tests/test_routing.py (from the repo root).

Where a notice goes: home, away, unknown and quiet hours, the work rules, the rate limit and
the merging of bursts, delivery failures. Everything is faked (see fakes.py); nothing is
spoken, posted or written outside a temporary directory.
"""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes
from fakes import FakeDeps, Sandbox
from iris_notify_core import (
    MATRIX,
    SPEAK,
    WORK,
    Notice,
    flush,
    in_quiet,
    merge_spoken,
    route,
)


def meeting(text="Standup starts in 15 minutes.", **kw):
    return Notice("meeting", text, **kw)


class Routing(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox()
        self.deps = FakeDeps()
        self.addCleanup(self.box.cleanup)

    def where(self, notice, state="home", checked_ago=0, voice_ago=None, when=None):
        if when:
            self.deps.clock.set(when)
        self.deps.set_presence(state, checked_ago, voice_ago)
        import iris_notify_core as core

        now = self.deps.clock.now()
        presence, voice = core.presence_of(self.deps.presence(), now)
        return route(
            notice, self.box.cfg, presence, voice, now, self.deps.clock.local()
        )[0]

    def test_home_is_spoken(self):
        self.assertEqual(self.where(meeting(), "home"), SPEAK)

    def test_away_is_matrix(self):
        self.assertEqual(self.where(meeting(), "away"), MATRIX)

    def test_unknown_without_recent_voice_is_matrix(self):
        self.assertEqual(self.where(meeting(), "unknown"), MATRIX)
        self.assertEqual(self.where(meeting(), "unknown", voice_ago=3 * 3600), MATRIX)

    def test_unknown_with_voice_in_two_hours_is_spoken(self):
        self.assertEqual(self.where(meeting(), "unknown", voice_ago=3600), SPEAK)
        self.assertEqual(self.where(meeting(), "unknown", voice_ago=7200), SPEAK)
        self.assertEqual(self.where(meeting(), "unknown", voice_ago=7201), MATRIX)

    def test_missing_presence_file_is_unknown(self):
        self.deps.presence_data = {}
        import iris_notify_core as core

        self.assertEqual(core.presence_of({}, 1000.0), ("unknown", None))
        self.assertEqual(core.presence_of({"state": "home"}, 1000.0), ("unknown", None))

    def test_stale_presence_is_unknown(self):
        self.assertEqual(self.where(meeting(), "home", checked_ago=7 * 3600), MATRIX)
        self.assertEqual(self.where(meeting(), "away", checked_ago=7 * 3600), MATRIX)
        self.assertEqual(
            self.where(meeting(), "away", checked_ago=7 * 3600, voice_ago=600), SPEAK
        )

    def test_quiet_hours_post_instead(self):
        for when in (
            "2026-11-27 23:30",
            "2026-11-27 23:59",
            "2026-11-28 00:00",
            "2026-11-28 07:59",
        ):
            self.assertEqual(self.where(meeting(), "home", when=when), MATRIX, when)
        for when in ("2026-11-27 23:29", "2026-11-28 08:00", "2026-11-27 12:00"):
            self.assertEqual(self.where(meeting(), "home", when=when), SPEAK, when)

    def test_quiet_window_arithmetic(self):
        local = fakes.at("2026-11-27 03:00")
        self.assertTrue(in_quiet(local, (23, 30), (8, 0)))
        self.assertTrue(in_quiet(local, (1, 0), (4, 0)))
        self.assertFalse(in_quiet(local, (4, 0), (5, 0)))
        self.assertFalse(in_quiet(local, (3, 0), (3, 0)))

    def test_speaking_switched_off_is_matrix(self):
        off = Sandbox({"IRIS_NOTIFY_SPEAK": "0"})
        self.addCleanup(off.cleanup)
        self.deps.set_presence("home")
        now = self.deps.clock.now()
        got = route(meeting(), off.cfg, "home", None, now, self.deps.clock.local())
        self.assertEqual(got[0], MATRIX)

    def test_matrix_only_kinds_are_never_spoken(self):
        for kind in ("t3", "wrap", "weekly"):
            self.assertEqual(self.where(Notice(kind, "x"), "home"), MATRIX, kind)

    def test_alerts_follow_the_same_rules_as_meetings(self):
        self.assertEqual(self.where(Notice("alert", "Alert: X"), "home"), SPEAK)
        self.assertEqual(self.where(Notice("alert", "Alert: X"), "away"), MATRIX)

    def test_work_is_never_spoken_whatever_the_presence(self):
        for state in ("home", "away", "unknown"):
            for kind in ("meeting", "alert", "t3"):
                got = self.where(Notice(kind, "x", work=True), state, voice_ago=60)
                self.assertEqual(got, WORK, (state, kind))


class Delivery(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox()
        self.deps = FakeDeps()
        self.deps.set_presence("home")
        self.addCleanup(self.box.cleanup)

    def flush(self, *notices):
        return flush(self.box.state, list(notices), self.box.cfg, self.deps)

    def test_home_meeting_is_spoken_and_not_posted(self):
        self.flush(meeting())
        self.assertEqual(self.deps.spoken, ["Standup starts in 15 minutes."])
        self.assertEqual(self.deps.posts, [])

    def test_away_meeting_goes_to_the_notes_room_by_default(self):
        self.deps.set_presence("away")
        self.flush(meeting())
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(
            self.deps.posts,
            [(f"matrix:{fakes.NOTES_ROOM}", "Standup starts in 15 minutes.")],
        )

    def test_no_notes_room_posts_to_the_home_room(self):
        self.deps.set_presence("away")
        self.deps.notes = None
        self.flush(meeting())
        self.assertEqual(self.deps.posts[0][0], "matrix")

    def test_owner_target_push_or_another_platform_is_used_as_is(self):
        for target in ("push", "telegram", "telegram:12345", "ntfy"):
            box = Sandbox({"IRIS_OWNER_TARGET": target})
            self.addCleanup(box.cleanup)
            deps = FakeDeps()
            deps.set_presence("away")
            flush(box.state, [meeting()], box.cfg, deps)
            self.assertEqual(deps.posts, [(target, "Standup starts in 15 minutes.")])

    def test_an_invalid_owner_target_is_matrix(self):
        for bad in (
            "Push",
            "tele gram",
            "-t",
            "1abc",
            "a" * 33,
            ":x",
            "push:a\x7f",
            "tg:\x01x",
        ):
            box = Sandbox({"IRIS_OWNER_TARGET": bad})
            self.addCleanup(box.cleanup)
            self.assertEqual(box.cfg.owner_target, "matrix", bad)
        box = Sandbox({"IRIS_OWNER_TARGET": " "})
        self.addCleanup(box.cleanup)
        self.assertEqual(box.cfg.owner_target, "matrix")

    def test_work_goes_to_the_work_room_only(self):
        self.flush(Notice("t3", "proj: thing finished", work=True))
        self.assertEqual(
            self.deps.posts, [(f"matrix:{fakes.WORK_ROOM}", "proj: thing finished")]
        )
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(self.deps.personal_posts(), [])

    def test_work_without_a_work_room_goes_nowhere(self):
        self.deps.work = None
        self.flush(Notice("t3", "proj: thing finished", work=True))
        self.assertEqual(self.deps.posts, [])
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(self.box.state.queue, [])

    def test_work_room_equal_to_the_personal_room_goes_nowhere(self):
        self.deps.work = self.deps.notes
        self.flush(Notice("t3", "proj: thing finished", work=True))
        self.assertEqual(self.deps.posts, [])

    def test_spoken_meeting_in_quiet_hours_is_posted(self):
        self.deps.clock.set("2026-11-27 23:45")
        self.deps.set_presence("home")
        self.flush(meeting())
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(len(self.deps.personal_posts()), 1)

    def test_a_burst_is_merged_into_one_announcement(self):
        self.flush(
            meeting("Standup starts in 15 minutes."), Notice("alert", "Alert: DiskFull")
        )
        self.assertEqual(
            self.deps.spoken, ["Standup starts in 15 minutes. Alert: DiskFull."]
        )

    def test_one_announcement_per_two_minutes(self):
        self.flush(meeting("First."))
        self.deps.clock.advance(60)
        self.flush(meeting("Second."))
        self.assertEqual(self.deps.spoken, ["First."])
        self.assertEqual(len(self.box.state.queue), 1)
        self.deps.clock.advance(59)
        self.flush()
        self.assertEqual(self.deps.spoken, ["First."])
        self.deps.clock.advance(1)
        self.flush()
        self.assertEqual(self.deps.spoken, ["First.", "Second."])
        self.assertEqual(self.box.state.queue, [])

    def test_held_notices_merge_when_the_gap_ends(self):
        self.flush(meeting("First."))
        self.deps.clock.advance(30)
        self.flush(meeting("Second."), meeting("Third."))
        self.deps.clock.advance(100)
        self.flush()
        self.assertEqual(self.deps.spoken, ["First.", "Second. Third."])

    def test_a_notice_held_too_long_is_posted_instead(self):
        self.flush(meeting("First."))
        self.deps.clock.advance(60)
        self.flush(meeting("Second."))
        self.deps.set_presence("home")
        self.deps.clock.advance(700)
        self.box.cfg.speak_gap_s = 10_000  # the gap is still not over
        self.flush()
        self.assertEqual(self.deps.spoken, ["First."])
        self.assertEqual(self.deps.personal_posts(), ["Second."])
        self.assertEqual(self.box.state.queue, [])

    def test_presence_change_while_held_posts_to_matrix(self):
        self.flush(meeting("First."))
        self.deps.clock.advance(30)
        self.flush(meeting("Second."))
        self.deps.clock.advance(10)
        self.deps.set_presence("away")
        self.flush()
        self.assertEqual(self.deps.spoken, ["First."])
        self.assertEqual(self.deps.personal_posts(), ["Second."])

    def test_an_overlong_burst_is_split_across_announcements(self):
        long = "x" * 150
        self.flush(meeting(f"{long}"), meeting(f"{long}"))
        self.assertEqual(len(self.deps.spoken), 1)
        self.assertLessEqual(len(self.deps.spoken[0]), 300)
        self.assertEqual(len(self.box.state.queue), 1)
        self.deps.clock.advance(121)
        self.flush()
        self.assertEqual(len(self.deps.spoken), 2)

    def test_merge_cuts_a_single_overlong_text_at_a_word(self):
        text, used = merge_spoken(["word " * 100])
        self.assertEqual(used, 1)
        self.assertLessEqual(len(text), 300)
        self.assertTrue(text.endswith("."))

    def test_matrix_failure_is_retried_then_delivered(self):
        self.deps.set_presence("away")
        self.deps.matrix_ok = False
        self.flush(meeting("First."))
        self.assertEqual(self.deps.posts, [])
        self.assertEqual(self.box.state.queue[0]["tries"], 1)
        self.deps.matrix_ok = True
        self.flush()
        self.assertEqual(self.deps.personal_posts(), ["First."])
        self.assertEqual(self.box.state.queue, [])

    def test_matrix_failure_is_given_up_after_six_hours(self):
        self.deps.set_presence("away")
        self.deps.matrix_ok = False
        self.flush(meeting("First."))
        self.deps.clock.advance(6 * 3600 + 1)
        self.deps.set_presence("away")
        self.flush()
        self.assertEqual(self.box.state.queue, [])

    def test_spool_failure_keeps_the_notice(self):
        self.deps.speak_ok = False
        self.flush(meeting("First."))
        self.assertEqual(len(self.box.state.queue), 1)
        self.deps.speak_ok = True
        self.deps.clock.advance(1)
        self.flush()
        self.assertEqual(self.deps.spoken, ["First."])

    def test_a_failed_work_post_does_not_fall_back_to_the_personal_room(self):
        self.deps.matrix_ok = False
        self.flush(Notice("t3", "proj: thing finished", work=True))
        self.deps.matrix_ok = True
        self.deps.set_presence("away")
        self.flush()
        self.assertEqual(self.deps.personal_posts(), [])
        self.assertEqual(self.deps.work_posts(), ["proj: thing finished"])


if __name__ == "__main__":
    unittest.main()

"""Run: python3 -I services/iris-notify/tests/test_cli.py (from the repo root).

The command line (tick, status, test, dry-run), the settings, and the real Deps against stub
programs: the announce file the relay takes, the iris-matrix-send call, the journalctl call.
No stub touches the live spool, the gateway socket or the journal.
"""

import contextlib
import io
import json
import os
import pathlib
import stat
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes
import iris_notify as notify
import iris_notify_config as config
import iris_notify_deps as deps_mod
from fakes import FakeDeps, Sandbox
from iris_notify_core import State


def run(argv, box, deps):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = notify.main(argv, cfg=box.cfg, deps=deps)
    return code, out.getvalue(), err.getvalue()


class Cli(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox()
        self.deps = FakeDeps()
        self.deps.set_presence("home")
        self.addCleanup(self.box.cleanup)

    def test_tick_saves_private_state(self):
        code, _, _ = run(["tick"], self.box, self.deps)
        self.assertEqual(code, 0)
        mode = stat.S_IMODE(self.box.cfg.state_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_status_text_and_json(self):
        code, out, _ = run(["status"], self.box, self.deps)
        self.assertEqual(code, 0)
        self.assertIn("presence: home", out)
        self.assertIn("a speakable notice now goes to: speak (home)", out)
        for name in ("meetings", "t3", "wrap", "weekly", "alerts"):
            self.assertIn(name, out)
        _, text, _ = run(["status", "--json"], self.box, self.deps)
        facts = json.loads(text)
        self.assertEqual(facts["speakable_goes_to"], "speak")
        self.assertEqual(facts["presence"], "home")

    def test_status_follows_the_presence_and_the_speak_setting(self):
        self.deps.set_presence("away")
        _, out, _ = run(["status"], self.box, self.deps)
        self.assertIn("goes to: matrix (away)", out)
        off = Sandbox({"IRIS_NOTIFY_SPEAK": "0"})
        self.addCleanup(off.cleanup)
        self.deps.set_presence("home")
        _, out, _ = run(["status"], off, self.deps)
        self.assertIn("speaking off", out)
        self.assertIn("goes to: matrix (speaking is off)", out)

    def test_test_sends_through_the_routing(self):
        code, out, _ = run(["test", "meeting"], self.box, self.deps)
        self.assertEqual(code, 0)
        self.assertEqual(self.deps.spoken, ["Test: a meeting starts in 15 minutes."])
        self.assertIn("meeting: speak", out)

    def test_test_follows_speak_off(self):
        off = Sandbox({"IRIS_NOTIFY_SPEAK": "0"})
        self.addCleanup(off.cleanup)
        run(["test", "alert"], off, self.deps)
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(self.deps.personal_posts(), ["Test alert: nothing is wrong."])

    def test_test_work_goes_to_the_work_room(self):
        run(["test", "t3", "--work"], self.box, self.deps)
        self.assertEqual(self.deps.work_posts(), ["Test: a T3 thread finished."])
        self.assertEqual(self.deps.personal_posts(), [])

    def test_test_wrap_and_weekly_are_matrix_only(self):
        for kind in ("wrap", "weekly"):
            run(["test", kind], self.box, self.deps)
        self.assertEqual(self.deps.spoken, [])
        self.assertEqual(len(self.deps.personal_posts()), 2)

    def test_test_rejects_an_unknown_kind(self):
        with self.assertRaises(SystemExit):
            run(["test", "nonsense"], self.box, self.deps)

    def test_dry_run_prints_and_writes_nothing(self):
        self.deps.mail_result = (
            0,
            fakes.meeting_json(("e1", "2026-11-27T12:15:00+05:30", "Standup")),
            "",
        )
        real = FakeDeps()
        real.__dict__.update(self.deps.__dict__)
        code, out, _ = run(["dry-run"], self.box, real)
        self.assertEqual(code, 0)
        self.assertIn("would speak: Standup starts in 15 minutes.", out)
        self.assertIn("the wrap (Matrix only)", out)
        self.assertIn("the weekly summary (Matrix only)", out)
        self.assertFalse(self.box.cfg.state_file.exists())
        self.assertEqual((real.spoken, real.posts), ([], []))

    def test_dry_run_prints_a_post_when_away(self):
        self.deps.set_presence("away")
        self.deps.mail_result = (
            0,
            fakes.meeting_json(("e1", "2026-11-27T12:15:00+05:30", "Standup")),
            "",
        )
        _, out, _ = run(["dry-run"], self.box, self.deps)
        self.assertIn(
            "would post to the personal room: Standup starts in 15 minutes.", out
        )

    def test_dry_run_does_not_consume_the_dedupe_state(self):
        self.deps.mail_result = (
            0,
            fakes.meeting_json(("e1", "2026-11-27T12:15:00+05:30", "Standup")),
            "",
        )
        run(["dry-run"], self.box, self.deps)
        run(["tick"], self.box, self.deps)
        self.assertEqual(self.deps.spoken, ["Standup starts in 15 minutes."])

    def test_a_second_tick_while_one_runs_is_skipped(self):
        from iris_notify_core import locked

        with locked(self.box.cfg.lock_file) as first:
            self.assertTrue(first)
            _, _, err = run(["tick"], self.box, self.deps)
        self.assertIn("skipped", err)
        self.assertFalse(self.box.cfg.state_file.exists())


class Settings(unittest.TestCase):
    def test_defaults(self):
        cfg = config.Config({}, home="/nonexistent-home")
        self.assertEqual(cfg.meeting_lead_min, 15)
        self.assertEqual(cfg.wrap_at, (21, 30))
        self.assertEqual(cfg.weekly_at, (6, 20, 0))
        self.assertEqual((cfg.quiet_from, cfg.quiet_to), ((23, 30), (8, 0)))
        self.assertEqual(cfg.speak_gap_s, 120)
        self.assertEqual(cfg.unknown_voice_s, 7200)
        self.assertTrue(cfg.speak and cfg.enabled and all(cfg.sources.values()))
        self.assertEqual(cfg.calendar_account, "personal")

    def test_bad_values_fall_back(self):
        cfg = config.Config(
            {
                "IRIS_NOTIFY_WRAP_AT": "late",
                "IRIS_NOTIFY_WEEKLY_AT": "someday",
                "IRIS_NOTIFY_MEETING_MINUTES": "0",
                "IRIS_NOTIFY_QUIET_FROM": "25:00",
                "IRIS_NOTIFY_SPEAK_GAP_S": "-4",
            },
            home="/nonexistent-home",
        )
        self.assertEqual(cfg.wrap_at, (21, 30))
        self.assertEqual(cfg.weekly_at, (6, 20, 0))
        self.assertEqual(cfg.meeting_lead_min, 15)
        self.assertEqual(cfg.quiet_from, (23, 30))
        self.assertEqual(cfg.speak_gap_s, 120)

    def test_the_env_file_fills_missing_keys_only(self):
        box = Sandbox()
        self.addCleanup(box.cleanup)
        env_dir = box.dir / ".config/iris"
        env_dir.mkdir(parents=True)
        (env_dir / "env").write_text(
            "# comment\nIRIS_NOTIFY_SPEAK=0\nIRIS_NOTIFY_WRAP_AT='22:15'\nIRIS_PLACE=Somewhere\n"
        )
        cfg = notify.load_config({"IRIS_NOTIFY_WRAP_AT": "20:00"}, home=box.dir)
        self.assertFalse(cfg.speak)
        self.assertEqual(cfg.wrap_at, (20, 0))

    def test_flags_accept_the_usual_spellings(self):
        for text in ("1", "true", "YES", "on"):
            self.assertTrue(config.flag({"K": text}, "K", False))
        for text in ("0", "false", "no", "off", ""):
            self.assertFalse(config.flag({"K": text}, "K", True))


STUB = """#!/bin/sh
printf '%s\\n' "$@" > "$STUB_ARGS"
cat > "$STUB_IN"
cat "$STUB_OUT" 2>/dev/null
[ -z "$STUB_QUEUED" ] || echo "queued: the homeserver is unreachable; the gateway will retry" >&2
exit "${STUB_RC:-0}"
"""


class RealDeps(unittest.TestCase):
    """The real Deps, with stub programs standing in for iris-matrix-send and journalctl."""

    def setUp(self):
        self.box = Sandbox()
        self.addCleanup(self.box.cleanup)
        self.args = self.box.dir / "args"
        self.out = self.box.dir / "out"
        self.stdin = self.box.dir / "stdin"
        os.environ["STUB_ARGS"], os.environ["STUB_OUT"] = str(self.args), str(self.out)
        os.environ["STUB_IN"] = str(self.stdin)
        os.environ.pop("STUB_RC", None)
        self.addCleanup(
            lambda: [
                os.environ.pop(k, None)
                for k in ("STUB_ARGS", "STUB_OUT", "STUB_RC", "STUB_IN")
            ]
        )
        stub = self.box.dir / "stub"
        stub.write_text(STUB)
        stub.chmod(0o755)
        self.stub = str(stub)
        self.box.cfg.matrix_bin = self.stub
        self.box.cfg.journalctl = self.stub
        self.box.cfg.mail_bin = self.stub
        self.deps = deps_mod.Deps(self.box.cfg)

    def test_speak_writes_the_announce_file_the_relay_takes(self):
        self.assertTrue(self.deps.speak("Standup starts in 15 minutes."))
        files = sorted(self.box.cfg.spool.iterdir())
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, r"^\d+\.json$")
        self.assertEqual(
            json.loads(files[0].read_text()),
            {"announce": "Standup starts in 15 minutes."},
        )
        self.assertFalse(
            [f for f in self.box.cfg.spool.iterdir() if f.name.endswith(".tmp")]
        )

    def test_speak_refuses_what_the_relay_would_drop(self):
        self.assertFalse(self.deps.speak("x" * 301))
        self.assertFalse(self.deps.speak("   "))
        self.assertFalse(self.box.cfg.spool.exists())

    def test_an_announcement_never_replaces_another_writers_file(self):
        spool = self.box.cfg.spool
        spool.mkdir()
        (spool / "1000000.json").write_text("the listener's session")
        with unittest.mock.patch("time.time", return_value=1000.0):
            self.assertTrue(self.deps.speak("Standup starts in 15 minutes."))
        self.assertEqual((spool / "1000000.json").read_text(), "the listener's session")
        self.assertEqual(
            sorted(p.name for p in spool.iterdir()), ["1000000.json", "1000001.json"]
        )

    def test_a_missing_announce_writer_is_a_failed_speak_not_a_crash(self):
        with unittest.mock.patch.object(
            deps_mod, "relay_module", side_effect=ImportError("gone")
        ):
            self.assertFalse(self.deps.speak("Hello."))

    def test_matrix_goes_through_iris_matrix_send(self):
        self.assertTrue(self.deps.matrix("matrix:!r:example.org", "--hello"))
        # the text is on stdin, so a line that starts with a dash is not an option, and
        # --text-only keeps a MEDIA: tag in an alert from uploading a file
        self.assertEqual(
            self.args.read_text().split("\n")[:-1],
            ["-q", "--to", "matrix:!r:example.org", "--text-only", "-"],
        )
        self.assertEqual(self.stdin.read_text(), "--hello")

    def test_a_post_the_gateway_queued_counts_as_sent_and_is_logged(self):
        os.environ["STUB_QUEUED"] = "1"
        self.addCleanup(os.environ.pop, "STUB_QUEUED", None)
        with unittest.mock.patch.object(deps_mod, "log") as log:
            self.assertTrue(self.deps.matrix("matrix", "x"))
        log.assert_called_once_with("matrix post queued by the gateway for a retry")

    def test_a_failed_send_is_false(self):
        os.environ["STUB_RC"] = "3"
        self.assertFalse(self.deps.matrix("matrix", "x"))
        self.box.cfg.matrix_bin = str(self.box.dir / "missing")
        self.assertFalse(deps_mod.Deps(self.box.cfg).matrix("matrix", "x"))

    def test_the_default_send_command_is_iris_matrix_send_never_hermes(self):
        cfg = config.Config({}, home="/home/someone")
        self.assertEqual(cfg.matrix_bin, "/home/someone/.local/bin/iris-matrix-send")
        source = pathlib.Path(deps_mod.__file__).read_text()
        self.assertNotIn('"hermes"', source)
        self.assertNotIn("hermes send", source.replace("never `hermes send`", ""))

    def test_rooms_come_from_the_files_and_the_work_room_never_equals_the_notes_room(
        self,
    ):
        data = self.box.cfg.data
        self.assertIsNone(self.deps.notes_room())
        self.assertIsNone(self.deps.work_room())
        (data / "voice-notes-room").write_text("!notes:example.org\n")
        (data / "work-room").write_text("!notes:example.org\n")
        self.assertEqual(self.deps.notes_room(), "!notes:example.org")
        self.assertIsNone(self.deps.work_room())
        (data / "work-room").write_text("!work:example.org\n")
        self.assertEqual(self.deps.work_room(), "!work:example.org")
        (data / "work-room").write_text("not a room id\n")
        self.assertIsNone(self.deps.work_room())

    def test_journal_asks_for_the_unit_since_and_pattern(self):
        self.out.write_text("line one\n")
        text = self.deps.journal("iris-listen", "2026-11-27 00:00:00", "WAKE ")
        self.assertEqual(text, "line one\n")
        args = self.args.read_text().split("\n")[:-1]
        self.assertEqual(
            args,
            [
                "--user",
                "-u",
                "iris-listen",
                "--since",
                "2026-11-27 00:00:00",
                "-o",
                "short-iso",
                "--no-pager",
                "-g",
                "WAKE ",
            ],
        )

    def test_journal_failure_is_none_and_no_match_is_empty(self):
        os.environ["STUB_RC"] = "1"
        self.assertEqual(self.deps.journal("u", "now", "x"), "")
        os.environ["STUB_RC"] = "2"
        self.assertIsNone(self.deps.journal("u", "now", "x"))

    def test_mail_reports_a_missing_program(self):
        self.box.cfg.mail_bin = str(self.box.dir / "missing")
        rc, _, err = deps_mod.Deps(self.box.cfg).mail(["calendar"])
        self.assertEqual(rc, 127)
        self.assertIn("could not run", err)

    def test_digest_and_work_terms_are_read_from_the_context_folder(self):
        context = self.box.cfg.data / "context"
        context.mkdir()
        self.assertIsNone(self.deps.digest())
        self.assertTrue(self.deps.work_pattern().search("acmecorp"))  # the site file
        self.assertFalse(self.deps.work_pattern().search("billing api"))
        (context / "t3-digest.json").write_text(json.dumps({"environments": []}))
        (context / "work-terms.json").write_text(
            json.dumps({"terms": ["billing api", 3]})
        )
        self.assertEqual(self.deps.digest(), {"environments": []})
        self.assertTrue(self.deps.work_pattern().search("billing api"))
        self.assertTrue(self.deps.work_pattern().search("acmecorp"))

    def test_presence_file_is_read_and_a_missing_one_is_empty(self):
        self.assertEqual(self.deps.presence(), {})
        self.box.cfg.presence_file.write_text(
            json.dumps({"state": "home", "checked": 1})
        )
        self.assertEqual(self.deps.presence()["state"], "home")

    def test_a_full_tick_with_real_deps_and_stubs_leaves_state_and_no_spool(self):
        self.box.cfg.sources = dict.fromkeys(self.box.cfg.sources, False)
        code = notify.run_tick(self.box.cfg, self.deps)
        self.assertEqual(code, 0)
        self.assertEqual(State(self.box.cfg.state_file).data.get("queue"), [])


if __name__ == "__main__":
    unittest.main()

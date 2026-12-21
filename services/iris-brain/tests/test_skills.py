"""Run: python3 -I services/iris-brain/tests/test_skills.py (from the repo root).

Each skill's argument handling, its command lines (a fake runner records them; no real
lamp, player, mail or network), what it says when access is missing, the intents the
relay-owned skills return, and the work flag."""

import ast
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from fakes import NOW, FakeRunner, done, make_ctx
from loader import brain

SK = brain.skills.load()
Decline, Result = brain.Decline, brain.Result


def run(name, args, ctx):
    return SK[name].run(args, ctx)


def docstring_ids(tree):
    """The ids of the string nodes that are docstrings."""
    owners = (ast.Module, ast.FunctionDef, ast.ClassDef)
    first = [n.body[0] for n in ast.walk(tree) if isinstance(n, owners) and n.body]
    return {id(n.value) for n in first if isinstance(n, ast.Expr)}


def code_texts(tree):
    """Every string constant that is not a docstring, and every imported name."""
    docs = docstring_ids(tree)
    nodes = list(ast.walk(tree))
    strings = [
        n.value
        for n in nodes
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and id(n) not in docs
    ]
    imports = [n for n in nodes if isinstance(n, (ast.Import, ast.ImportFrom))]
    return strings + [
        " ".join(a.name for a in n.names) + str(getattr(n, "module", ""))
        for n in imports
    ]


class Registry(unittest.TestCase):
    def test_every_skill_is_valid_and_named(self):
        self.assertEqual(
            sorted(SK),
            [
                "alerts",
                "calendar",
                "lamp",
                "mail",
                "music",
                "project_status",
                "time",
                "timer",
                "weather",
            ],
        )
        for name, mod in SK.items():
            self.assertEqual(brain.skills.check(mod), "", name)

    def test_a_broken_module_is_refused(self):
        class Broken:
            NAME = "Bad Name"
            DESCRIPTION = "x"
            ARGS = {"type": "object"}  # noqa: RUF012

            def run(self, args, ctx):
                pass

        self.assertIn("NAME", brain.skills.check(Broken))
        Broken.NAME, Broken.DESCRIPTION = "ok", "two\nlines"
        self.assertIn("DESCRIPTION", brain.skills.check(Broken))
        Broken.DESCRIPTION, Broken.ARGS = "fine", {"type": "array"}
        self.assertIn("ARGS", brain.skills.check(Broken))
        Broken.ARGS = {"type": "object"}
        Broken.run = None
        self.assertIn("run", brain.skills.check(Broken))

    def test_a_skill_never_names_an_agent_or_an_installer(self):
        """Neither an import nor a string of code (docstrings and comments aside) names an
        agent or a package installer."""
        root = pathlib.Path(brain.skills.__file__).parent
        banned = ("hermes", "claude", "apt-get", "pip install", "npm install", "sudo")
        for path in root.glob("*.py"):
            texts = code_texts(ast.parse(path.read_text()))
            hits = [(w, t[:40]) for t in texts for w in banned if w in t.lower()]
            self.assertEqual(hits, [], path.name)


class ContextSeams(unittest.TestCase):
    def test_an_unknown_setting_is_refused_and_the_defaults_are_real(self):
        with self.assertRaises(TypeError):
            brain.Context("x", runtme=None)
        ctx = brain.Context("x", env={"IRIS_DATA_DIR": "/data"}, home="/home/x")
        self.assertEqual(str(ctx.data_dir), "/data")
        self.assertEqual(
            ctx.program("IRIS_LAMP_BIN", "iris-lamp"), "/home/x/.local/bin/iris-lamp"
        )
        self.assertEqual(
            str(brain.Context("x", env={}, home="/h").data_dir), "/h/.local/share/iris"
        )
        self.assertIs(brain.Context("x").runner, subprocess.run)


class Lamp(unittest.TestCase):
    def lamp(self, args, reply=None, **kw):
        runner = FakeRunner(reply or done("on"))
        ctx = make_ctx(runner, **kw)
        return run("lamp", args, ctx), runner

    def test_command_lines(self):
        bin_ = None
        cases = [
            ({"action": "on"}, ["on"]),
            ({"action": "off"}, ["off"]),
            ({"action": "toggle"}, ["toggle"]),
            ({"action": "preset", "value": "warm"}, ["preset", "warm"]),
            ({"action": "brightness", "value": "40"}, ["brightness", "40"]),
            ({"action": "brightness", "value": 40}, ["brightness", "40"]),
            ({"action": "brightness", "value": "up"}, ["brightness", "up"]),
            ({"action": "color", "value": "255 0 0"}, ["color", "255", "0", "0"]),
            ({"action": "color", "value": "red"}, ["color", "red"]),
            ({"action": "party", "value": "disco"}, ["party", "disco"]),
            ({"action": "party"}, ["party"]),
            ({"action": "party", "value": "off"}, ["party", "off"]),
            ({"action": "music", "value": "80"}, ["music", "80"]),
            ({"action": "music"}, ["music"]),
            ({"action": "status"}, ["status"]),
        ]
        for args, tail in cases:
            _, runner = self.lamp(args)
            argv = runner.cmds[0]
            bin_ = argv[0]
            self.assertTrue(bin_.endswith("/.local/bin/iris-lamp"), bin_)
            self.assertEqual(argv[1:], tail, args)
        self.assertEqual(runner.kwargs[0]["stdin"], subprocess.DEVNULL)
        self.assertEqual(runner.kwargs[0]["timeout"], 12)

    def test_the_binary_is_a_setting(self):
        _, runner = self.lamp({"action": "on"}, env={"IRIS_LAMP_BIN": "/opt/lamp"})
        self.assertEqual(runner.cmds[0], ["/opt/lamp", "on"])

    def test_a_working_command_is_posted_not_said(self):
        result, _ = self.lamp({"action": "off"}, done("off"))
        self.assertFalse(result.speak)
        self.assertEqual(result.text, "Lamp: off.")
        self.assertEqual(result.focus, "lamp")
        self.assertFalse(result.work)
        self.assertIsNone(result.intent)

    def test_status_is_said(self):
        result, _ = self.lamp(
            {"action": "status"}, done("on, warm, brightness 100\nlink up")
        )
        self.assertTrue(result.speak)
        self.assertEqual(result.text, "The lamp is on, warm, brightness 100.")

    def test_arguments_that_do_not_fit_are_declined(self):
        for args in (
            {"action": "preset"},
            {"action": "brightness"},
            {"action": "on", "value": "x"},
            {"action": "status", "value": "x"},
            {"action": "preset", "value": "--help"},
            {"action": "preset", "value": "a b"},
            {"action": "color", "value": "1 2 3 4"},
            {"action": "color", "value": "red; reboot"},
            {"action": "party", "value": "$(id)"},
        ):
            runner = FakeRunner()
            with self.assertRaises(Decline, msg=str(args)):
                run("lamp", args, make_ctx(runner))
            self.assertEqual(runner.cmds, [], f"{args} reached the command")

    def test_failures_are_said(self):
        for reply, words in (
            (done("", "unknown preset", 2), "do not know that lamp setting"),
            (done("", "", 1), "did not answer"),
            (FileNotFoundError("iris-lamp"), "not installed"),
            (subprocess.TimeoutExpired("iris-lamp", 12), "taking too long"),
            (PermissionError("x"), "could not run"),
        ):
            result, _ = self.lamp({"action": "on"}, reply)
            self.assertTrue(result.speak, words)
            self.assertIn(words, result.text)
            self.assertIsNone(result.focus)


class Music(unittest.TestCase):
    def intent(self, args):
        result = run("music", args, make_ctx())
        self.assertEqual(result.text, "")
        self.assertEqual(result.focus, "music")
        return result.intent

    def test_the_relays_own_commands(self):
        for action in (
            "pause",
            "resume",
            "next",
            "previous",
            "now_playing",
            "volume_up",
            "volume_down",
            "mute",
            "unmute",
        ):
            self.assertEqual(
                self.intent({"action": action}), {"name": action, "args": {}}
            )
        self.assertEqual(
            self.intent({"action": "set_volume", "level": 35}),
            {"name": "set_volume", "args": {"n": "35"}},
        )
        self.assertEqual(
            self.intent({"action": "play"}), {"name": "play_music", "args": {}}
        )

    def test_play_by_name_and_by_artist(self):
        self.assertEqual(
            self.intent(
                {"action": "play", "track": "Bohemian Rhapsody", "artist": "Queen"}
            ),
            {"name": "play_named", "args": {"q": "Bohemian Rhapsody Queen"}},
        )
        self.assertEqual(
            self.intent({"action": "play", "track": "Yesterday"}),
            {"name": "play_named", "args": {"q": "Yesterday"}},
        )
        self.assertEqual(
            self.intent({"action": "play", "artist": "Queen"}),
            {"name": "play_artist", "args": {"q": "Queen"}},
        )

    def test_a_volume_without_a_level_is_declined(self):
        with self.assertRaises(Decline):
            run("music", {"action": "set_volume"}, make_ctx())

    def test_every_intent_is_one_the_relay_accepts(self):
        # the relay checks these with iris_intents.listener_intent; mirror its shapes
        for args in (
            {"action": "set_volume", "level": 100},
            {"action": "play", "artist": "A"},
        ):
            found = run("music", args, make_ctx()).intent
            self.assertTrue(set(found) == {"name", "args"})
            self.assertTrue(all(isinstance(v, str) for v in found["args"].values()))


class Timer(unittest.TestCase):
    def intent(self, args, now=NOW):
        result = run("timer", args, make_ctx(now=now))
        self.assertEqual((result.text, result.focus), ("", "timer"))
        return result.intent

    def test_durations_use_whole_units(self):
        cases = [
            ({"action": "set", "minutes": 10}, ("10", "minutes")),
            ({"action": "set", "hours": 1, "minutes": 30}, ("90", "minutes")),
            ({"action": "set", "hours": 2}, ("2", "hours")),
            ({"action": "set", "seconds": 90}, ("90", "seconds")),
            ({"action": "set", "seconds": 45}, ("45", "seconds")),
            ({"action": "set", "minutes": 1440}, ("24", "hours")),
        ]
        for args, (n, u) in cases:
            found = self.intent(args)
            self.assertEqual(found["name"], "timer_set")
            self.assertEqual((found["args"]["n"], found["args"]["u"]), (n, u), args)

    def test_a_reminder_keeps_its_words(self):
        found = self.intent({"action": "set", "minutes": 5, "what": "call mom"})
        self.assertEqual(found["args"], {"n": "5", "u": "minutes", "what": "call mom"})

    def test_a_count_never_exceeds_what_the_relay_reads(self):
        for seconds in range(1, 86401, 997):
            counted = brain.skills.timer.count_unit(seconds)
            if counted is not None:
                self.assertLessEqual(int(counted[0]), 999, seconds)
        self.assertIsNone(brain.skills.timer.count_unit(86385))
        count_unit = brain.skills.timer.count_unit
        self.assertEqual(count_unit(59940), ("999", "minutes"))
        self.assertIsNone(count_unit(60000))  # 1000 minutes, not whole hours
        self.assertEqual(count_unit(7200), ("2", "hours"))
        self.assertEqual(count_unit(86400), ("24", "hours"))

    def test_nothing_or_too_long_is_declined(self):
        for args in (
            {"action": "set"},
            {"action": "set", "hours": 24, "minutes": 1},
            {"action": "alarm"},
            {"action": "alarm", "at": "25:00"},
            {"action": "alarm", "at": "7pm"},
        ):
            with self.assertRaises(Decline, msg=str(args)):
                run("timer", args, make_ctx())

    def test_an_alarm_is_the_time_until_the_next_clock_time(self):
        # 21:40:15 now: 22:00 is 19 min 45 s away, 21:30 is tomorrow
        found = self.intent({"action": "alarm", "at": "22:00"})
        self.assertEqual((found["args"]["n"], found["args"]["u"]), ("20", "minutes"))
        self.assertEqual(found["args"]["what"], "your 10:00 PM alarm")
        found = self.intent({"action": "alarm", "at": "21:41"})
        self.assertEqual((found["args"]["n"], found["args"]["u"]), ("45", "seconds"))
        found = self.intent(
            {"action": "alarm", "at": "07:30", "what": "stand up"},
            now=NOW.replace(second=0),
        )
        self.assertEqual((found["args"]["n"], found["args"]["u"]), ("590", "minutes"))
        self.assertEqual(found["args"]["what"], "stand up")
        # more than 999 minutes away and not whole hours: the agent's
        with self.assertRaises(Decline):
            run("timer", {"action": "alarm", "at": "21:30"}, make_ctx())

    def test_cancel_and_left(self):
        self.assertEqual(
            self.intent({"action": "cancel"}), {"name": "timer_cancel", "args": {}}
        )
        self.assertEqual(
            self.intent({"action": "left"}), {"name": "timer_left", "args": {}}
        )


class Clock(unittest.TestCase):
    def test_time_and_date(self):
        ctx = make_ctx()
        self.assertEqual(run("time", {}, ctx).text, "It's 9:40.")
        self.assertEqual(
            run("time", {"what": "date"}, ctx).text, "It's Thursday, November 26."
        )
        both = run("time", {"what": "both"}, ctx).text
        self.assertEqual(both, "It's 9:40. It's Thursday, November 26.")
        on_the_hour = make_ctx(now=NOW.replace(hour=15, minute=0))
        self.assertEqual(run("time", {}, on_the_hour).text, "It's 3 o'clock.")


class FakeWeather:
    def __init__(self, data):
        self.data = data

    def forecast(self):
        return self.data

    def spoken(self, data):
        return "In Pune it is 24 degrees and clear now." if data else ""

    def place(self):
        return "Pune"

    def desc(self, code):
        return {61: "rain", 0: "clear"}.get(code, "unknown")

    def degrees(self, x):
        return f"{x:.0f}"


DATA = {
    "current": {"temperature_2m": 24, "weather_code": 0},
    "daily": {
        "weather_code": [0, 61],
        "temperature_2m_max": [30, 27],
        "temperature_2m_min": [20, 19],
        "precipitation_probability_max": [10, 60],
    },
}


class Weather(unittest.TestCase):
    def test_now_and_tomorrow(self):
        ctx = make_ctx(weather=FakeWeather(DATA))
        self.assertEqual(
            run("weather", {}, ctx).text, "In Pune it is 24 degrees and clear now."
        )
        self.assertEqual(
            run("weather", {"when": "tomorrow"}, ctx).text,
            "Tomorrow in Pune: rain, high 27, low 19, 60 percent chance of rain.",
        )

    def test_without_data_it_is_the_agents(self):
        for weather in (None, FakeWeather(None)):
            with self.assertRaises(Decline):
                run("weather", {}, make_ctx(weather=weather))
        with self.assertRaises(Decline):
            run(
                "weather",
                {"when": "tomorrow"},
                make_ctx(weather=FakeWeather({"daily": {}})),
            )


class Calendar(unittest.TestCase):
    def call(self, args, reply=None):
        runner = FakeRunner(
            reply or done("Calendar today: 2 event(s)\n- 10:00 Dentist\n- 15:00 Review")
        )
        return run("calendar", args, make_ctx(runner)), runner

    def test_read_command_lines_use_the_personal_account_only(self):
        cases = [
            ({"action": "today"}, ["calendar", "today", "--account", "personal"]),
            (
                {"action": "upcoming", "hours": 6},
                ["calendar", "upcoming", "--hours=6", "--account", "personal"],
            ),
            (
                {"action": "find", "text": "dentist", "days": 30},
                [
                    "calendar",
                    "find",
                    "--days=30",
                    "--account",
                    "personal",
                    "--",
                    "dentist",
                ],
            ),
            (
                {"action": "find", "text": "-rf"},
                ["calendar", "find", "--days=14", "--account", "personal", "--", "-rf"],
            ),
        ]
        for args, tail in cases:
            result, runner = self.call(args)
            self.assertTrue(runner.cmds[0][0].endswith("/.local/bin/iris-mail"))
            self.assertEqual(runner.cmds[0][1:], tail)
            self.assertNotIn("all", runner.cmds[0])
            self.assertNotIn("work", runner.cmds[0])
            self.assertFalse(result.work)

    def test_a_glance_is_spoken_short(self):
        result, _ = self.call({"action": "today"})
        self.assertEqual(
            result.text, "Calendar today: 2 event(s). 10:00 Dentist. 15:00 Review."
        )
        self.assertTrue(result.speak)

    def add(self, args, reply=None):
        """Run an add: the skill asks first (nothing runs), then `do()` creates."""
        runner = FakeRunner(reply or done("Created"))
        asked = run("calendar", args, make_ctx(runner))
        self.assertEqual(runner.cmds, [], "an add must not run before the yes")
        do, declined = asked.confirm
        return asked, do, declined, runner

    def test_add_asks_title_day_and_time_before_creating(self):
        asked, _, declined, _ = self.add(
            {
                "action": "add",
                "title": "Dentist",
                "start": "2026-12-04T17:00",
                "minutes": 45,
            }
        )
        self.assertEqual(
            asked.text,
            "Add Dentist on Friday December 4 at 5:00 PM for 45 minutes. Yes or no?",
        )
        self.assertTrue(asked.speak and asked.text.endswith("Yes or no?"))
        self.assertEqual(declined, "Okay, I did not add it.")

    def test_add_builds_one_event_after_the_yes_and_says_it_back(self):
        _, do, _, runner = self.add(
            {
                "action": "add",
                "title": "Dentist",
                "start": "2026-12-04T17:00",
                "minutes": 45,
            },
            done("Created on personal: Dentist"),
        )
        result = do()
        self.assertEqual(
            runner.cmds[0][1:],
            [
                "calendar",
                "add",
                "--account",
                "personal",
                "--title=Dentist",
                "--start=2026-12-04T17:00",
                "--minutes=45",
            ],
        )
        self.assertEqual(result.text, "Added Dentist on Friday December 4 at 5:00 PM.")
        _, do, _, runner = self.add(
            {"action": "add", "title": "-x", "start": "2026-12-04T09:05"}
        )
        do()
        self.assertIn("--minutes=60", runner.cmds[0])
        self.assertIn("--title=-x", runner.cmds[0])

    def test_bad_add_arguments_are_declined_before_any_command(self):
        for args in (
            {"action": "add", "title": "x"},
            {"action": "add", "start": "2026-12-04T17:00"},
            {"action": "add", "title": "x", "start": "tomorrow at five"},
            {"action": "add", "title": "x", "start": "2026-13-45T99:99"},
            {"action": "add", "title": "  ", "start": "2026-12-04T17:00"},
            {"action": "find"},
        ):
            runner = FakeRunner()
            with self.assertRaises(Decline, msg=str(args)):
                run("calendar", args, make_ctx(runner))
            self.assertEqual(runner.cmds, [])

    def test_missing_access_is_said_plainly(self):
        signs = [
            "iris-mail: error: Gmail is not authorised yet for the account 'personal': run x",
            "iris-mail: error: no Google account is signed in yet: run y",
            "iris-mail: error: Gmail is not configured: no OAuth client at z",
        ]
        for sign in signs:
            result, _ = self.call({"action": "today"}, done("", sign, 1))
            self.assertEqual(
                result.text,
                "Calendar access is not set up yet: the personal Google account still has to be signed in.",
            )
            self.assertTrue(result.speak)
        result, _ = self.call({"action": "today"}, FileNotFoundError("iris-mail"))
        self.assertEqual(result.text, "The calendar command is not installed.")
        result, _ = self.call(
            {"action": "today"}, subprocess.TimeoutExpired("iris-mail", 25)
        )
        self.assertEqual(result.text, "Calendar took too long to answer.")
        result, _ = self.call(
            {"action": "today"}, done("", "iris-mail: error: boom", 1)
        )
        self.assertEqual(result.text, "I could not read calendar.")

    def test_a_refused_add_says_why(self):
        _, do, _, _ = self.add(
            {"action": "add", "title": "x", "start": "2020-01-01T10:00"},
            done("", "iris-mail: error: the event starts in the past", 1),
        )
        result = do()
        self.assertEqual(
            result.text, "The calendar refused that: the event starts in the past."
        )


class Mail(unittest.TestCase):
    def test_important_mail(self):
        runner = FakeRunner(
            done(
                "Important mail, last 3 day(s): 1 from people\n- Asha: lunch?\nAlso: 4 automated skipped"
            )
        )
        result = run("mail", {}, make_ctx(runner))
        self.assertEqual(
            runner.cmds[0][1:],
            [
                "gmail",
                "important",
                "--days=3",
                "--format=glance",
                "--account",
                "personal",
            ],
        )
        self.assertEqual(
            result.text, "Important mail, last 3 day(s): 1 from people. Asha: lunch?."
        )
        runner = FakeRunner(done("x\n"))
        run("mail", {"days": 7}, make_ctx(runner))
        self.assertIn("--days=7", runner.cmds[0])

    def test_missing_access_is_said_plainly(self):
        runner = FakeRunner(
            done("", "iris-mail: error: Gmail is not authorised yet", 1)
        )
        result = run("mail", {}, make_ctx(runner))
        self.assertEqual(
            result.text,
            "Mail access is not set up yet: the personal Google account still has to be signed in.",
        )


DIGEST = """# T3 projects digest
generated 2026-11-26T21:30:00Z, last 14 days. Older than 15 minutes: read the live thread instead.
environments: skullsaints ok; optimuslabs (WORK) ok

## iris @skullsaints
heard as: iris
- running: "Iris" on feature/t3-orchestrator updated 2026-11-26 16:05Z. Latest: Going ahead.
- last finished: "Voiceprint Speaker Match Math" on x updated y. Latest: done
- open PRs: #38 (Iris), #37 (Iris)

## skill-scanner @optimuslabs WORK
heard as: skill scanner, skillspatrol
- waiting: "SkillsPatrol Plugin Launch" on b updated y. Latest: needs you

## ardia @skullsaints
heard as: ardia
"""
TABLE = {
    "aliases": {
        "skillspatrol": [
            {"env": "optimuslabs", "work": True, "project": "skill-scanner"}
        ],
        "ardea": [{"env": "skullsaints", "work": False, "project": "ardia"}],
    },
    "projects": [
        {"env": "skullsaints", "work": False, "project": "iris", "names": ["iris"]},
        {
            "env": "optimuslabs",
            "work": True,
            "project": "skill-scanner",
            "names": ["skill scanner"],
        },
        {
            "env": "skullsaints",
            "work": False,
            "project": "ardia",
            "names": ["ardia", "ardea"],
        },
    ],
}


def digest_ctx(digest=DIGEST, table=TABLE, now=None):
    data = pathlib.Path(tempfile.mkdtemp(prefix="iris-brain-digest-"))
    (data / "context").mkdir()
    if digest is not None:
        (data / "context" / "t3-digest.md").write_text(digest)
    if table is not None:
        (data / "context" / "t3-aliases.json").write_text(json.dumps(table))
    import datetime

    now = now or datetime.datetime(2026, 11, 26, 21, 35, tzinfo=datetime.timezone.utc)
    return make_ctx(now=now, data_dir=data)


class Projects(unittest.TestCase):
    def test_a_personal_project(self):
        result = run("project_status", {"project": "Iris"}, digest_ctx())
        self.assertEqual(
            result.text,
            "iris: running: Iris; last finished: Voiceprint Speaker Match Math; 2 open pull requests.",
        )
        self.assertFalse(result.work)
        self.assertTrue(result.speak)

    def test_a_work_project_sets_the_work_flag(self):
        for spoken in ("skills patrol", "skill scanner", "SkillsPatrol"):
            result = run("project_status", {"project": spoken}, digest_ctx())
            self.assertTrue(result.work, spoken)
            self.assertEqual(
                result.text,
                "skill-scanner: waiting on him: SkillsPatrol Plugin Launch.",
            )

    def test_a_misheard_name_and_a_quiet_project(self):
        result = run("project_status", {"project": "ardea"}, digest_ctx())
        self.assertEqual(result.text, "ardia: no recent threads.")

    def test_a_stale_digest_says_so(self):
        import datetime

        late = datetime.datetime(2026, 11, 26, 22, 0, tzinfo=datetime.timezone.utc)
        result = run("project_status", {"project": "iris"}, digest_ctx(now=late))
        self.assertTrue(result.text.endswith("That is 30 minutes old."), result.text)

    def test_unknown_or_missing_goes_to_the_agent(self):
        for ctx, name in (
            (digest_ctx(), "kubernetes"),
            (digest_ctx(digest=None), "iris"),
            (digest_ctx(table=None), "iris"),
            (digest_ctx(table={"aliases": 5}), "iris"),
        ):
            with self.assertRaises(Decline, msg=name):
                run("project_status", {"project": name}, ctx)


class Alerts(unittest.TestCase):
    def alerts(self, payload=None, **kw):
        data = pathlib.Path(tempfile.mkdtemp(prefix="iris-brain-alerts-"))
        if payload is not None:
            (data / "context").mkdir()
            (data / "context" / "alerts.json").write_text(
                payload if isinstance(payload, str) else json.dumps(payload)
            )
        return run("alerts", {}, make_ctx(data_dir=data, **kw))

    def test_not_wired_is_said_plainly(self):
        result = self.alerts()
        self.assertEqual(
            result.text,
            "Infra alerts are not wired in yet: nothing writes the alerts file I read.",
        )
        self.assertTrue(result.speak)

    def test_open_items_only(self):
        result = self.alerts(
            {
                "alerts": [
                    {"state": "firing", "summary": "disk 91% on ubuntu-dev"},
                    {"state": "resolved", "summary": "old thing"},
                    {"summary": "pve temperature"},
                ]
            }
        )
        self.assertEqual(
            result.text, "2 open infra alerts: disk 91% on ubuntu-dev; pve temperature."
        )
        self.assertFalse(result.work)

    def test_nothing_open_and_many_open(self):
        self.assertEqual(
            self.alerts({"alerts": [{"state": "resolved", "summary": "x"}]}).text,
            "No infra alerts are open.",
        )
        many = {"alerts": [{"summary": f"a{i}"} for i in range(5)]}
        self.assertEqual(
            self.alerts(many).text, "5 open infra alerts: a0; a1; a2; and 2 more."
        )

    def test_a_bad_file_is_said(self):
        for bad in ("not json", {"alerts": 5}, {"nothing": []}):
            self.assertEqual(self.alerts(bad).text, "I could not read the alerts file.")

    def test_a_reader_can_be_injected(self):
        class Reader:
            def latest(self, limit):
                return [{"summary": "from the reader"}]

        result = run("alerts", {"limit": 1}, make_ctx(alerts=Reader()))
        self.assertEqual(result.text, "1 open infra alert: from the reader.")

    def test_the_file_is_a_setting(self):
        path = pathlib.Path(tempfile.mkdtemp()) / "a.json"
        path.write_text(json.dumps({"alerts": [{"summary": "x"}]}))
        result = run("alerts", {}, make_ctx(env={"IRIS_ALERTS_FILE": str(path)}))
        self.assertEqual(result.text, "1 open infra alert: x.")


if __name__ == "__main__":
    unittest.main()

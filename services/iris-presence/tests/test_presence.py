"""Run: python3 -I services/iris-presence/tests/test_presence.py (from the repo root).

iris-presence: the phone ping classifier, the hysteresis table, override precedence and
expiry, the transition actions firing once, the sunset rule, the optional corpus pause, the
state file and the command line. The signals and every action are fakes with the same
methods as the real System (no tailscale, lamp, Matrix or clock); the few tests of the real
System use stub executables in a temporary directory and a temporary HOME.
"""

import datetime
import importlib.util
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
SCRATCH = tempfile.mkdtemp(prefix="iris-presence-test-")
os.environ["HOME"] = SCRATCH  # nothing below may read or write the real home
os.environ.pop("IRIS_DATA_DIR", None)

spec = importlib.util.spec_from_file_location(
    "iris_presence", HERE / "iris_presence.py"
)
presence = importlib.util.module_from_spec(spec)
sys.modules["iris_presence"] = presence
spec.loader.exec_module(presence)

H = 3600


def local(year, month, day, hour=0, minute=0):
    """An aware datetime for a local wall-clock time."""
    clock = datetime.datetime.combine(
        datetime.date(year, month, day), datetime.time(hour, minute)
    )
    return clock.astimezone()


T0 = local(2026, 11, 27, 12, 0).timestamp()  # local noon
LAN_PONG = "pong from iphone183 (100.93.26.64) via 192.168.0.14:41641 in 8ms\n"
DERP_PONG = "pong from iphone183 (100.93.26.64) via DERP(bom) in 918ms\n"
MOBILE_PONG = (
    "pong from iphone183 (100.93.26.64) via [2409:40f2:3f:4bab::1]:41641 in 189ms\n"
)


class Fake:
    """The same methods as presence.System; records every action."""

    def __init__(self, now=T0):
        self.t = now
        self.signal = "lan"
        self.voice = None
        self.calls = []
        self.paused = False

    def now(self):
        return self.t

    def phone(self):
        return self.signal

    def last_voice(self):
        return self.voice

    def lamp(self, *args):
        self.calls.append(("lamp", *args))

    def matrix(self, text):
        self.calls.append(("matrix", text))

    def announce(self, text):
        self.calls.append(("announce", text))

    def set_corpus_pause(self, on):
        self.paused = on
        self.calls.append(("pause", on))

    def corpus_paused(self):
        return self.paused

    def acts(self, kind):
        return [c for c in self.calls if c[0] == kind]


def make_cfg(**extra):
    data = pathlib.Path(tempfile.mkdtemp(dir=SCRATCH))
    env = {
        "IRIS_DATA_DIR": str(data),
        "CORPUS_PAUSE_FILE": str(data / "corpus-paused"),
        "IRIS_WEATHER_LATLON": "",  # no place: the clock decides, in any timezone
        **extra,
    }
    return presence.Config(env, home=SCRATCH)


def run(cfg, fake, signal, minutes, voice=None, every=2):
    """Tick every `every` minutes for `minutes` minutes with a constant signal."""
    st = None
    for _ in range(max(1, minutes // every)):
        fake.t += every * 60
        fake.signal = signal
        if voice is not None:
            fake.voice = voice(fake.t) if callable(voice) else voice
        st = presence.tick(cfg, fake)
    return st


class Classify(unittest.TestCase):
    lan = presence.ipaddress.ip_network("192.168.0.0/24")

    def test_table(self):
        rows = [
            ("home: DERP first, then the LAN path", DERP_PONG + LAN_PONG, "lan"),
            ("home: LAN only", LAN_PONG, "lan"),
            ("away: DERP", DERP_PONG, "off"),
            ("away: DERP then a mobile IPv6 address", DERP_PONG + MOBILE_PONG, "off"),
            (
                "another network's private address is not the LAN",
                "pong from x (100.1.1.1) via 192.168.1.5:41641 in 4ms\n",
                "off",
            ),
            ("no answer", 'ping "iphone183" timed out\n', "unseen"),
            (
                "lookup failure",
                'error looking up IP of "iphone183": no such host\n',
                "error",
            ),
            ("empty output", "", "error"),
        ]
        for name, text, want in rows:
            with self.subTest(name):
                self.assertEqual(presence.classify_ping(text, self.lan), want)


class Hysteresis(unittest.TestCase):
    def setUp(self):
        self.cfg, self.fake = make_cfg(), Fake()

    def test_lan_is_home_at_once(self):
        st = run(self.cfg, self.fake, "lan", 2)
        self.assertEqual(st["state"], "home")
        self.assertEqual(st["last_seen_lan"], self.fake.t)

    def test_recent_voice_is_home_at_once_even_off_the_lan(self):
        st = run(self.cfg, self.fake, "off", 2, voice=lambda t: t - 5 * 60)
        self.assertEqual(st["state"], "home")
        self.assertIn("voice", st["reason"])

    def test_old_voice_is_not_home(self):
        st = run(self.cfg, self.fake, "off", 2, voice=lambda t: t - 11 * 60)
        self.assertEqual(st["state"], "unknown")

    def test_off_lan_is_not_away_before_three_hours(self):
        st = run(self.cfg, self.fake, "off", 179)
        self.assertNotEqual(st["state"], "away")
        self.assertIn("away after 3h00m", st["reason"])

    def test_off_lan_for_three_hours_is_away(self):
        st = run(self.cfg, self.fake, "off", 3 * 60 + 2)
        self.assertEqual(st["state"], "away")

    def test_unseen_counts_like_off_the_lan(self):
        st = run(self.cfg, self.fake, "unseen", 3 * 60 + 2)
        self.assertEqual(st["state"], "away")
        self.assertIn("not answering", st["reason"])

    def test_mixed_off_and_unseen_is_one_continuous_stretch(self):
        run(self.cfg, self.fake, "off", 90)
        st = run(self.cfg, self.fake, "unseen", 92)
        self.assertEqual(st["state"], "away")

    def test_voice_inside_three_hours_blocks_away_then_releases_it(self):
        run(self.cfg, self.fake, "lan", 2)  # home, the clock is clear
        run(self.cfg, self.fake, "off", 170)  # nearly three hours off the LAN
        voice_at = self.fake.t - 30 * 60  # a voice the ticks never saw as it happened
        st = run(self.cfg, self.fake, "off", 60, voice=voice_at)
        self.assertEqual(
            st["state"], "home"
        )  # off for over 3h, but voice is under 3h old
        st = run(self.cfg, self.fake, "off", 100, voice=voice_at)
        self.assertEqual(st["state"], "away")  # now 3h without voice

    def test_unreadable_signal_never_flips_home(self):
        run(self.cfg, self.fake, "lan", 2)
        st = run(self.cfg, self.fake, "error", 8 * 60)
        self.assertEqual(st["state"], "home")
        self.assertIn("unreadable", st["reason"])

    def test_unreadable_signal_never_flips_unknown(self):
        st = run(self.cfg, self.fake, "error", 6 * 60)
        self.assertEqual(st["state"], "unknown")

    def test_unreadable_stretch_does_not_count_toward_away(self):
        run(self.cfg, self.fake, "off", 60)
        run(self.cfg, self.fake, "error", 5 * 60)
        st = run(self.cfg, self.fake, "off", 100)
        self.assertNotEqual(st["state"], "away")  # 2h40m counted
        st = run(self.cfg, self.fake, "off", 30)
        self.assertEqual(st["state"], "away")

    def test_a_gap_between_ticks_does_not_count(self):
        run(self.cfg, self.fake, "off", 60)
        self.fake.t += 5 * H  # the box was off
        st = run(self.cfg, self.fake, "off", 100)
        self.assertNotEqual(st["state"], "away")

    def test_seeing_the_phone_at_home_restarts_the_clock(self):
        run(self.cfg, self.fake, "off", 150)
        run(self.cfg, self.fake, "lan", 2)
        st = run(self.cfg, self.fake, "off", 150)
        self.assertNotEqual(st["state"], "away")

    def test_returning_home_from_away(self):
        run(self.cfg, self.fake, "off", 3 * 60 + 2)
        st = run(self.cfg, self.fake, "lan", 2)
        self.assertEqual(st["state"], "home")


class Override(unittest.TestCase):
    def setUp(self):
        self.cfg, self.fake = make_cfg(), Fake()

    def set_override(self, until):
        st = presence.load_state(self.cfg)
        st["override"] = {"state": "away", "until": until, "set": self.fake.t}
        presence.write_state(self.cfg, st)

    def test_override_wins_over_a_phone_on_the_lan(self):
        run(self.cfg, self.fake, "lan", 2)
        self.set_override(self.fake.t + 7 * 24 * H)
        st = run(self.cfg, self.fake, "lan", 4)
        self.assertEqual(st["state"], "away")
        self.assertEqual(st["auto_state"], "home")
        self.assertIn("manual override", st["reason"])

    def test_override_wins_over_recent_voice(self):
        self.set_override(self.fake.t + 24 * H)
        st = run(self.cfg, self.fake, "off", 2, voice=lambda t: t - 60)
        self.assertEqual(st["state"], "away")

    def test_override_expires_to_what_the_signals_say(self):
        self.set_override(self.fake.t + 60 * 60)
        self.assertEqual(run(self.cfg, self.fake, "lan", 30)["state"], "away")
        st = run(self.cfg, self.fake, "lan", 40)
        self.assertEqual(st["state"], "home")
        self.assertIsNone(st["override"])

    def test_override_without_an_end_lasts(self):
        self.set_override(None)
        st = run(self.cfg, self.fake, "lan", 10 * 24 * 60, every=60)
        self.assertEqual(st["state"], "away")

    def test_signals_keep_running_under_the_override(self):
        self.set_override(self.fake.t + 5 * 24 * H)
        st = run(self.cfg, self.fake, "off", 3 * 60 + 2)
        self.assertEqual(st["auto_state"], "away")

    def test_home_command_clears_the_override_and_decides_home(self):
        self.set_override(None)
        run(self.cfg, self.fake, "off", 4)
        st = presence.tick(self.cfg, self.fake, force_home=True)
        self.assertEqual(st["state"], "home")
        self.assertIsNone(st["override"])
        self.assertEqual(st["reason"], "set home by hand")
        # the normal rules apply again afterwards: the phone off the LAN does not flip it
        self.assertEqual(run(self.cfg, self.fake, "off", 60)["state"], "home")

    def test_auto_command_goes_back_to_the_signals(self):
        self.set_override(None)
        run(self.cfg, self.fake, "lan", 2)
        env = {
            "IRIS_DATA_DIR": str(self.cfg.data),
            "CORPUS_PAUSE_FILE": str(self.cfg.pause_file),
        }
        self.assertEqual(presence.main(["auto"], env=env, system=self.fake), 0)
        self.assertEqual(presence.load_state(self.cfg)["state"], "home")


class Actions(unittest.TestCase):
    def setUp(self):
        self.cfg, self.fake = make_cfg(), Fake()

    def go_away(self):
        run(self.cfg, self.fake, "lan", 2)
        return run(self.cfg, self.fake, "off", 3 * 60 + 2)

    def test_going_away_fires_once(self):
        self.go_away()
        run(self.cfg, self.fake, "off", 120)
        self.assertEqual(self.fake.acts("lamp"), [("lamp", "off")])
        lines = self.fake.acts("matrix")
        self.assertEqual(len(lines), 1)
        self.assertIn("Away mode on", lines[0][1])
        self.assertIn("come home", lines[0][1])
        self.assertEqual(self.fake.acts("announce"), [])

    def test_coming_home_fires_once_and_says_nothing_aloud(self):
        self.go_away()
        self.fake.calls.clear()
        run(self.cfg, self.fake, "lan", 20)
        self.assertEqual(len(self.fake.acts("matrix")), 1)
        self.assertIn("Welcome back", self.fake.acts("matrix")[0][1])
        self.assertEqual(self.fake.acts("announce"), [])

    def test_first_decision_of_home_does_nothing(self):
        run(self.cfg, self.fake, "lan", 10)
        self.assertEqual(self.fake.calls, [])

    def test_unknown_to_away_fires(self):
        run(self.cfg, self.fake, "off", 3 * 60 + 2)
        self.assertEqual(self.fake.acts("lamp"), [("lamp", "off")])

    def test_override_away_names_its_end_and_never_says_come_home(self):
        run(self.cfg, self.fake, "lan", 2)
        st = presence.load_state(self.cfg)
        st["override"] = {
            "state": "away",
            "until": self.fake.t + 3 * 24 * H,
            "set": self.fake.t,
        }
        presence.write_state(self.cfg, st)
        run(self.cfg, self.fake, "lan", 2)
        line = self.fake.acts("matrix")[0][1]
        self.assertIn("until", line)
        self.assertNotIn("come home", line)

    def test_lamp_comes_on_after_dark_only(self):
        for hour, lamp in ((20, [("lamp", "preset", "default")]), (12, [])):
            with self.subTest(hour=hour):
                cfg, fake = (
                    make_cfg(),
                    Fake(local(2026, 11, 27, hour, 0).timestamp()),
                )
                run(cfg, fake, "off", 3 * 60 + 2)
                fake.calls.clear()
                run(cfg, fake, "lan", 4)
                self.assertEqual(fake.acts("lamp"), lamp)
                self.assertEqual(len(fake.acts("matrix")), 1)

    def test_lamp_follows_the_sun_at_the_configured_place(self):
        ist = datetime.timezone(datetime.timedelta(hours=5.5))
        for hour, minute, lamp in (
            (17, 30, []),
            (18, 30, [("lamp", "preset", "default")]),
        ):
            with self.subTest(time=f"{hour}:{minute}"):
                cfg = make_cfg(IRIS_WEATHER_LATLON="12.97,77.59")
                fake = Fake()
                run(cfg, fake, "off", 3 * 60 + 2)
                fake.calls.clear()
                fake.t = datetime.datetime(
                    2026, 11, 28, hour, minute, tzinfo=ist
                ).timestamp()
                fake.signal = "lan"
                presence.tick(cfg, fake)
                self.assertEqual(fake.acts("lamp"), lamp)

    def test_lamp_and_matrix_can_be_switched_off(self):
        cfg = make_cfg(IRIS_PRESENCE_LAMP="0", IRIS_PRESENCE_MATRIX="0")
        run(cfg, self.fake, "off", 3 * 60 + 2)
        self.assertEqual(self.fake.calls, [])

    def test_arrival_greeting_is_off_by_default_and_can_be_enabled(self):
        cfg = make_cfg(IRIS_PRESENCE_GREET="1")
        fake = Fake(local(2026, 11, 27, 20, 0).timestamp())
        run(cfg, fake, "off", 3 * 60 + 2)
        run(cfg, fake, "lan", 4)
        self.assertEqual(fake.acts("announce"), [("announce", "Welcome back.")])

    def test_dry_run_changes_nothing(self):
        run(self.cfg, self.fake, "lan", 2)
        before = self.cfg.state_file.read_text()
        self.fake.calls.clear()
        self.fake.signal = "off"
        self.fake.t += 4 * H
        presence.tick(self.cfg, self.fake, dry_run=True)
        self.assertEqual(self.cfg.state_file.read_text(), before)
        self.assertEqual(self.fake.calls, [])


class CorpusPause(unittest.TestCase):
    def test_off_by_default(self):
        cfg, fake = make_cfg(), Fake()
        run(cfg, fake, "off", 3 * 60 + 2)
        self.assertFalse(fake.paused)
        self.assertEqual(fake.acts("pause"), [])

    def test_paused_while_away_and_resumed_on_return(self):
        cfg, fake = make_cfg(IRIS_PRESENCE_PAUSE_CORPUS="1"), Fake()
        run(cfg, fake, "off", 3 * 60 + 2)
        self.assertTrue(fake.paused)
        run(cfg, fake, "lan", 4)
        self.assertFalse(fake.paused)

    def test_a_pause_he_set_is_never_removed(self):
        cfg, fake = make_cfg(IRIS_PRESENCE_PAUSE_CORPUS="1"), Fake()
        fake.paused = True
        run(cfg, fake, "off", 3 * 60 + 2)
        run(cfg, fake, "lan", 4)
        self.assertTrue(fake.paused)
        self.assertEqual(fake.acts("pause"), [])


class Sun(unittest.TestCase):
    def test_equator_equinox(self):
        rise, sunset = presence.sun_times(datetime.date(2026, 3, 20), 0.0, 0.0)
        mid = rise + (sunset - rise) / 2
        self.assertLess(
            abs((mid - mid.replace(hour=12, minute=0, second=0)).total_seconds()),
            15 * 60,
        )
        self.assertGreater((sunset - rise).total_seconds(), 12 * H)
        self.assertLess((sunset - rise).total_seconds(), 12.2 * H)

    def test_polar_night_has_no_times(self):
        self.assertIsNone(presence.sun_times(datetime.date(2026, 12, 21), 80.0, 0.0))

    def local(self, hour, minute, zone_hours):
        tz = datetime.timezone(datetime.timedelta(hours=zone_hours))
        return datetime.datetime(2026, 11, 27, hour, minute, tzinfo=tz)

    def test_bengaluru_in_november(self):
        place = (12.97, 77.59)  # IST, sunrise about 06:15 and sunset about 17:55
        rows = [
            (5, 30, True),
            (6, 45, False),
            (17, 30, False),
            (18, 30, True),
            (23, 0, True),
        ]
        for hour, minute, dark in rows:
            with self.subTest(time=f"{hour:02d}:{minute:02d}"):
                self.assertEqual(
                    presence.is_dark(self.local(hour, minute, 5.5), place), dark
                )

    def test_dehradun_sets_earlier_than_bengaluru(self):
        place = (30.32, 78.03)  # sunset about 17:10 IST in late November
        self.assertFalse(presence.is_dark(self.local(16, 30, 5.5), place))
        self.assertTrue(presence.is_dark(self.local(17, 40, 5.5), place))

    def test_the_solar_day_follows_the_longitude_not_the_utc_date(self):
        place = (37.77, -122.42)  # 20:00 PST is 04:00 UTC the next day, and dark
        self.assertTrue(presence.is_dark(self.local(20, 0, -8), place))
        self.assertFalse(presence.is_dark(self.local(12, 0, -8), place))

    def test_without_a_place_the_clock_decides(self):
        rows = [
            (17, 59, False),
            (18, 0, True),
            (23, 0, True),
            (6, 29, True),
            (6, 30, False),
        ]
        for hour, minute, dark in rows:
            with self.subTest(time=f"{hour:02d}:{minute:02d}"):
                self.assertEqual(
                    presence.is_dark(self.local(hour, minute, 5.5), None), dark
                )

    def test_polar_day_falls_back_to_the_clock(self):
        when = self.local(12, 0, 0).replace(month=12)
        self.assertFalse(presence.is_dark(when, (80.0, 0.0)))

    def test_latlon_parsing(self):
        self.assertEqual(presence.parse_latlon("30.32,78.03"), (30.32, 78.03))
        for bad in ("", "x,y", "95,0", "1,2,3"):
            self.assertIsNone(presence.parse_latlon(bad))


class StateFile(unittest.TestCase):
    def test_written_private_and_atomically(self):
        cfg, fake = make_cfg(), Fake()
        run(cfg, fake, "lan", 2)
        mode = stat.S_IMODE(cfg.state_file.stat().st_mode)
        self.assertEqual(mode, 0o600)
        names = os.listdir(cfg.data)
        self.assertEqual([n for n in names if n.endswith(".tmp")], [])
        data = json.loads(cfg.state_file.read_text())
        for key in (
            "state",
            "since",
            "reason",
            "last_seen_lan",
            "last_voice",
            "checked",
        ):
            self.assertIn(key, data)

    def test_since_moves_only_on_a_change(self):
        cfg, fake = make_cfg(), Fake()
        first = run(cfg, fake, "lan", 2)["since"]
        self.assertEqual(run(cfg, fake, "lan", 10)["since"], first)

    def test_a_broken_state_file_is_replaced(self):
        cfg, fake = make_cfg(), Fake()
        cfg.state_file.write_text("{not json")
        self.assertEqual(run(cfg, fake, "lan", 2)["state"], "home")

    def test_status_text(self):
        cfg, fake = make_cfg(), Fake()
        self.assertIn("no decision yet", presence.render_status({}, fake.t))
        st = run(cfg, fake, "off", 3 * 60 + 2)
        text = presence.render_status(st, fake.t)
        self.assertTrue(text.startswith("away since"))
        self.assertIn("reason: phone off the LAN for 3h", text)
        self.assertIn("STALE", presence.render_status(st, fake.t + 7 * H))


class CommandLine(unittest.TestCase):
    def setUp(self):
        self.cfg, self.fake = make_cfg(), Fake()
        self.env = {
            "IRIS_DATA_DIR": str(self.cfg.data),
            "CORPUS_PAUSE_FILE": str(self.cfg.pause_file),
        }

    def main(self, *argv):
        return presence.main(list(argv), env=self.env, system=self.fake)

    def test_away_for_n_days_sets_an_override(self):
        self.assertEqual(self.main("away", "--for", "7", "days"), 0)
        ov = presence.load_state(self.cfg)["override"]
        self.assertEqual(ov["state"], "away")
        self.assertAlmostEqual(ov["until"], T0 + 7 * 86400)
        self.assertEqual(presence.load_state(self.cfg)["state"], "away")

    def test_away_until_a_weekday_is_the_start_of_that_day(self):
        self.assertEqual(self.main("away", "--until", "tuesday"), 0)  # T0 is Friday
        until = presence.local_dt(presence.load_state(self.cfg)["override"]["until"])
        self.assertEqual(until, local(2026, 12, 1, 0, 0))

    def test_away_without_an_end_then_home(self):
        self.main("away")
        self.assertIsNone(presence.load_state(self.cfg)["override"]["until"])
        self.assertEqual(self.main("home"), 0)
        st = presence.load_state(self.cfg)
        self.assertEqual((st["state"], st["override"]), ("home", None))

    def test_bad_arguments_exit_2_and_write_nothing(self):
        for argv in (
            ("away", "--until", "someday"),
            ("away", "--until", "2020-01-01"),
            ("away", "--for", "2", "--until", "tuesday"),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.main(*argv), 2)
        self.assertFalse(self.cfg.state_file.exists())

    def test_status_prints_the_decision(self):
        self.main("tick")
        self.assertEqual(self.main("status", "--json"), 0)

    def test_parse_until_forms(self):
        for text, want in (
            ("2026-12-05", local(2026, 12, 5)),
            ("2026-12-05 18:30", local(2026, 12, 5, 18, 30)),
            ("tomorrow", local(2026, 11, 28)),
            ("fri", local(2026, 12, 4)),
        ):
            with self.subTest(text=text):
                self.assertEqual(presence.parse_until(text, T0), want.timestamp())


def stub(directory, name, body):
    path = pathlib.Path(directory) / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


class RealSystem(unittest.TestCase):
    """The real System against stub executables and a temporary data directory."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=SCRATCH)
        self.log = pathlib.Path(self.dir) / "calls.log"

    def system(
        self, ping="", status='{"BackendState":"Running","Self":{"Online":true}}', **env
    ):
        ts = stub(
            self.dir,
            "tailscale",
            f"case \"$1\" in ping) cat <<'X'\n{ping}X\n;; status) echo '{status}';; esac\n",
        )
        record = f'echo "$@" >> {self.log}\n'
        settings = {
            "IRIS_DATA_DIR": str(pathlib.Path(self.dir) / "data"),
            "IRIS_PRESENCE_TAILSCALE": ts,
            "IRIS_PRESENCE_LAMP_BIN": stub(self.dir, "lamp", record),
            "IRIS_MATRIX_SEND": stub(self.dir, "matrix", record),
            # never the real journal in a test
            "IRIS_PRESENCE_JOURNALCTL": stub(self.dir, "journalctl-empty", "exit 0\n"),
            **env,
        }
        return presence.System(presence.Config(settings, home=self.dir))

    def test_phone_signals(self):
        self.assertEqual(self.system(DERP_PONG + LAN_PONG).phone(), "lan")
        self.assertEqual(self.system(DERP_PONG + MOBILE_PONG).phone(), "off")
        self.assertEqual(self.system('ping "iphone183" timed out\n').phone(), "unseen")

    def test_unseen_while_this_box_is_offline_is_not_news(self):
        system = self.system(
            'ping "iphone183" timed out\n', status='{"BackendState":"Stopped"}'
        )
        self.assertEqual(system.phone(), "error")

    def test_missing_tailscale_is_an_error_not_a_crash(self):
        system = self.system(
            IRIS_PRESENCE_TAILSCALE=str(pathlib.Path(self.dir) / "absent")
        )
        self.assertEqual(system.phone(), "error")

    def test_last_voice_reads_the_newest_line(self):
        system = self.system()
        self.assertIsNone(system.last_voice())
        index = system.cfg.corpus_index
        index.parent.mkdir(parents=True)
        index.write_text('{"ms": 1000}\n{"ms": 1795722725657, "s": 4.2}\n{broken\n')
        self.assertEqual(system.last_voice(), 1795722725.657)

    def test_last_voice_takes_the_newer_of_corpus_and_commands(self):
        journal = (
            "1795756085.773780 box bash[1]: t=268.0 SHADOW name wake kws=yes\n"
            "1795756213.887396 box python3[2]: 10:40:13 local pause (54 ms)\n"
            "not a stamp line\n"
        )
        jc = stub(self.dir, "journalctl", f"cat <<'X'\n{journal}X\n")
        system = self.system(IRIS_PRESENCE_JOURNALCTL=jc)
        self.assertEqual(system.last_command(), 1795756213.887396)
        index = system.cfg.corpus_index
        index.parent.mkdir(parents=True)
        index.write_text('{"ms": 1795722725657}\n')
        self.assertEqual(system.last_voice(), 1795756213.887396)  # the command is newer
        index.write_text('{"ms": 1795799999000}\n')
        self.assertEqual(system.last_voice(), 1795799999.0)  # now the voice is newer
        broken = stub(self.dir, "journalctl2", "exit 1\n")
        self.assertIsNone(self.system(IRIS_PRESENCE_JOURNALCTL=broken).last_command())

    def test_lamp_and_matrix_commands(self):
        system = self.system()
        system.lamp("preset", "default")
        room = system.cfg.data / "voice-notes-room"
        room.parent.mkdir(parents=True, exist_ok=True)
        system.matrix("hello")  # no room file: the home room
        room.write_text("!abc:example.org\n")
        system.matrix("hello again")
        lines = self.log.read_text().splitlines()
        self.assertEqual(lines[0], "preset default")
        self.assertEqual(lines[1], "-q --timeout 30 --to matrix hello")
        self.assertEqual(
            lines[2], "-q --timeout 30 --to matrix:!abc:example.org hello again"
        )

    def test_announce_goes_through_a_temporary_name(self):
        system = self.system()
        system.announce("Welcome back.")
        spool = system.cfg.data / "voice-spool"
        files = [p.name for p in spool.iterdir()]
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith(".json") and not files[0].startswith("."))
        self.assertEqual(
            json.loads((spool / files[0]).read_text()), {"announce": "Welcome back."}
        )

    def test_corpus_pause_file(self):
        system = self.system(
            CORPUS_PAUSE_FILE=str(pathlib.Path(self.dir) / "cfg/corpus-paused")
        )
        system.set_corpus_pause(True)
        self.assertTrue(system.corpus_paused())
        system.set_corpus_pause(False)
        self.assertFalse(system.corpus_paused())

    def test_env_file_fills_only_missing_keys(self):
        path = pathlib.Path(self.dir) / "env"
        path.write_text(
            "# c\nIRIS_WEATHER_LATLON=1.5,2.5\nIRIS_PLACE='Town'\nIRIS_PRESENCE_PHONE=other\n"
        )
        env = {"IRIS_PRESENCE_PHONE": "mine"}
        presence.load_env_file(path, env)
        self.assertEqual(
            env,
            {
                "IRIS_PRESENCE_PHONE": "mine",
                "IRIS_WEATHER_LATLON": "1.5,2.5",
                "IRIS_PLACE": "Town",
            },
        )


if __name__ == "__main__":
    unittest.main()

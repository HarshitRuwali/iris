"""Run: python3 -I services/iris-presence/tests/test_presence.py (from the repo root).

iris-presence: the phone ping classifier, the hysteresis table, override precedence and
expiry, the transition actions firing once, the sunset rule, the optional corpus pause, the
state file and the command line. The signals and every action are fakes with the same
methods as the real System (no tailscale, lamp, Matrix or clock); the few tests of the real
System use stub executables in a temporary directory and a temporary HOME.
"""

import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
import unittest.mock
from unittest import mock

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
LAN_PONG = "pong from my-phone (100.64.0.6) via 192.168.0.14:41641 in 8ms\n"
DERP_PONG = "pong from my-phone (100.64.0.6) via DERP(nyc) in 918ms\n"
MOBILE_PONG = "pong from my-phone (100.64.0.6) via [2001:db8::1]:41641 in 189ms\n"


class Fake:
    """The same methods as presence.System; records every action."""

    def __init__(self, now=T0):
        self.t = now
        self.signal = "lan"
        self.voice = None
        self.calls = []
        self.paused = False
        self.pong_ip = None  # the LAN address the ping answered from
        self.macs = {}  # address -> the Wi-Fi address the neighbour table holds
        self.on_lan = None  # (address, state) the learned MAC is found at, or None

    def now(self):
        return self.t

    def phone(self):
        return self.signal

    def last_voice(self):
        return self.voice

    def phone_lan_ip(self):
        return self.pong_ip

    def neighbour_mac(self, ip):
        return self.macs.get(ip)

    def mac_on_lan(self, mac, ip):
        self.calls.append(("mac_on_lan", mac, ip))
        return self.on_lan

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
        "IRIS_PRESENCE_PHONE": "my-phone",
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
            ("no answer", 'ping "my-phone" timed out\n', "unseen"),
            (
                "lookup failure",
                'error looking up IP of "my-phone": no such host\n',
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

    def test_a_return_after_an_absence_ends_the_override(self):
        """He said he was away, left (the signals said away under the override) and
        came back: the phone on the LAN ends the override, with or without a date, and
        the arrival actions run once."""
        for until in (None, self.fake.t + 30 * 24 * H):
            with self.subTest(until=until):
                self.cfg, self.fake = make_cfg(), Fake()
                run(self.cfg, self.fake, "lan", 4)
                self.set_override(until)
                st = run(self.cfg, self.fake, "lan", 30)  # still packing
                self.assertEqual(st["state"], "away")
                st = run(self.cfg, self.fake, "off", 3 * 60 + 4)
                self.assertEqual((st["state"], st["auto_state"]), ("away", "away"))
                self.assertTrue(st["override"]["left"])
                st = run(self.cfg, self.fake, "lan", 2)
                self.assertEqual((st["state"], st["override"]), ("home", None))
                self.assertNotIn("manual override", st["reason"])
                lines = [c[1] for c in self.fake.acts("matrix")]
                self.assertEqual(sum("Welcome back" in x for x in lines), 1)

    def test_a_return_seen_only_by_the_wifi_address_ends_the_override(self):
        self.set_override(None)
        run(self.cfg, self.fake, "off", 3 * 60 + 4)
        st = presence.load_state(self.cfg)
        st.update(phone_lan_ip="192.168.0.14", phone_lan_mac=PHONE_MAC)
        presence.write_state(self.cfg, st)
        self.fake.on_lan = ("192.168.0.14", "REACHABLE")
        st = run(self.cfg, self.fake, "unseen", 2)
        self.assertEqual((st["state"], st["override"]), ("home", None))

    def test_a_voice_does_not_end_the_override_after_an_absence(self):
        """A voice in the room is not proof he is back (it may not be his): the
        override holds until the phone is seen, or he says so."""
        self.set_override(None)
        run(self.cfg, self.fake, "off", 3 * 60 + 4)
        st = run(self.cfg, self.fake, "off", 4, voice=lambda t: t - 60)
        self.assertEqual((st["state"], st["auto_state"]), ("away", "home"))
        self.assertIsNotNone(st["override"])

    def test_a_short_absence_does_not_end_the_override(self):
        """The phone unseen for less than the away time is a sleeping phone, not a
        trip: seeing it again leaves the override alone."""
        run(self.cfg, self.fake, "lan", 4)
        self.set_override(None)
        run(self.cfg, self.fake, "unseen", 60)
        st = run(self.cfg, self.fake, "lan", 4)
        self.assertEqual(st["state"], "away")
        self.assertNotIn("left", st["override"])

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
            "IRIS_PRESENCE_PHONE": "my-phone",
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

    def test_override_away_names_its_end_and_both_ways_to_end_it(self):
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
        self.assertIn("say 'I'm back' or come home", line)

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
        # Nairobi, UTC+3: sunset about 15:26 UTC (18:26 local) on 28 November
        zone = datetime.timezone(datetime.timedelta(hours=3))
        for hour, minute, lamp in (
            (18, 0, []),
            (19, 0, [("lamp", "preset", "default")]),
        ):
            with self.subTest(time=f"{hour}:{minute}"):
                cfg = make_cfg(IRIS_WEATHER_LATLON="-1.29,36.82")
                fake = Fake()
                run(cfg, fake, "off", 3 * 60 + 2)
                fake.calls.clear()
                fake.t = datetime.datetime(
                    2026, 11, 28, hour, minute, tzinfo=zone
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

    def test_nairobi_in_november(self):
        # UTC+3: sunrise 03:14 UTC (06:14 local) and sunset 15:25 UTC (18:25 local)
        place = (-1.29, 36.82)
        rows = [
            (5, 30, True),
            (6, 45, False),
            (18, 0, False),
            (19, 0, True),
            (23, 0, True),
        ]
        for hour, minute, dark in rows:
            with self.subTest(time=f"{hour:02d}:{minute:02d}"):
                self.assertEqual(
                    presence.is_dark(self.local(hour, minute, 3), place), dark
                )

    def test_greenwich_sets_earlier_than_nairobi(self):
        # UTC: sunrise about 07:37 and sunset about 15:58 in late November
        place = (51.48, 0.0)
        self.assertFalse(presence.is_dark(self.local(15, 30, 0), place))
        self.assertTrue(presence.is_dark(self.local(16, 30, 0), place))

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
                    presence.is_dark(self.local(hour, minute, 0), None), dark
                )

    def test_polar_day_falls_back_to_the_clock(self):
        when = self.local(12, 0, 0).replace(month=12)
        self.assertFalse(presence.is_dark(when, (80.0, 0.0)))

    def test_latlon_parsing(self):
        self.assertEqual(presence.parse_latlon("51.48,0.0"), (51.48, 0.0))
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
            "IRIS_PRESENCE_PHONE": "my-phone",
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

    def test_no_phone_setting_does_nothing_and_exits_0(self):
        del self.env["IRIS_PRESENCE_PHONE"]
        for argv in (("tick",), ("home",), ("auto",), ("away", "--for", "2", "days")):
            for value in (None, "", "  "):
                with self.subTest(argv=argv, value=value):
                    if value is not None:
                        self.env["IRIS_PRESENCE_PHONE"] = value
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        self.assertEqual(self.main(*argv), 0)
                    self.assertIn("IRIS_PRESENCE_PHONE is not set", err.getvalue())
                    self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertEqual(self.fake.calls, [])  # no lamp, no Matrix line, no greeting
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


PHONE_MAC = "e2:00:5e:00:53:61"  # a private (locally administered) Wi-Fi address
TABLE = """\
192.168.0.9 dev wlan1 lladdr 02:00:5e:00:53:09  used 81466/10049/9989probes 4 STALE
192.168.0.11 dev wlan1  used 14737/15069/14733probes 6 FAILED
192.168.0.1 dev wlan1 lladdr 02:00:5e:00:53:01  ref 1 used 219/0/219probes 1 REACHABLE
fe80::5eff:fe00:5301 dev wlan1 lladdr 02:00:5e:00:53:01 router  ref 1 used 1/0/1probes 4 REACHABLE
"""


def entry(ip, mac, state, confirmed):
    return {"ip": ip, "mac": mac, "state": state, "confirmed": confirmed}


class Wifi(unittest.TestCase):
    """The Wi-Fi (neighbour table) signal: learned from a LAN pong, then used when the phone
    does not answer. Fake System: the table lookups are fields of the fake."""

    def setUp(self):
        self.cfg = make_cfg()
        self.fake = Fake()
        self.fake.pong_ip = "192.168.0.14"
        self.fake.macs = {"192.168.0.14": PHONE_MAC}

    def learn(self):
        st = run(self.cfg, self.fake, "lan", 2)
        self.assertEqual(st["phone_lan_mac"], PHONE_MAC)
        self.fake.calls.clear()
        return st

    def test_a_lan_pong_records_the_address_and_the_mac(self):
        st = self.learn()
        self.assertEqual(st["phone_lan_ip"], "192.168.0.14")
        self.assertEqual(st["state"], "home")
        self.assertEqual(
            json.loads(self.cfg.state_file.read_text())["phone_lan_mac"], PHONE_MAC
        )

    def test_a_pong_without_a_mac_learns_nothing_and_keeps_the_old_one(self):
        self.learn()
        self.fake.macs = {}  # the table has no entry this time
        st = run(self.cfg, self.fake, "lan", 2)
        self.assertEqual(st["phone_lan_mac"], PHONE_MAC)
        self.assertEqual(st["phone_lan_ip"], "192.168.0.14")

    def test_no_learned_mac_means_no_lookup_and_the_old_rules(self):
        st = run(self.cfg, self.fake, "unseen", 3 * 60 + 2)
        self.assertNotIn("phone_lan_mac", st)
        self.assertEqual(self.fake.acts("mac_on_lan"), [])
        self.assertEqual(st["state"], "away")

    def test_mac_found_at_a_new_address_is_home_and_the_address_follows(self):
        self.learn()
        self.fake.on_lan = ("192.168.0.31", "REACHABLE")  # the DHCP lease changed
        st = run(self.cfg, self.fake, "unseen", 5 * 60)
        self.assertEqual(st["state"], "home")
        self.assertIn("Wi-Fi address", st["reason"])
        self.assertEqual(st["phone_lan_ip"], "192.168.0.31")
        self.assertEqual(
            self.fake.acts("mac_on_lan")[-1],
            ("mac_on_lan", PHONE_MAC, "192.168.0.31"),  # next time from the new one
        )

    def test_a_sleeping_phone_never_turns_away_overnight(self):
        self.learn()
        self.fake.on_lan = ("192.168.0.14", "STALE")
        st = run(self.cfg, self.fake, "unseen", 8 * 60)
        self.assertEqual(st["state"], "home")
        self.assertEqual(st["last_seen_lan"], self.fake.t)
        self.assertIsNone(st["not_home_since"])

    def test_a_failed_entry_adds_nothing_and_away_comes_on_time(self):
        self.learn()
        self.fake.on_lan = None  # FAILED or gone: mac_on_lan found no answer
        st = run(self.cfg, self.fake, "unseen", 3 * 60 - 2)
        self.assertEqual(st["state"], "home")
        st = run(self.cfg, self.fake, "unseen", 4)
        self.assertEqual(st["state"], "away")

    def test_the_wifi_signal_restarts_the_away_clock(self):
        self.learn()
        run(self.cfg, self.fake, "off", 2 * 60)
        self.fake.on_lan = ("192.168.0.14", "REACHABLE")
        st = run(self.cfg, self.fake, "off", 2)
        self.assertIsNone(st["not_home_since"])
        self.fake.on_lan = None
        st = run(self.cfg, self.fake, "off", 2 * 60)
        self.assertEqual(st["state"], "home")  # a fresh 3 hours, not the old one

    def test_wifi_evidence_beats_an_unreadable_ping(self):
        self.learn()
        self.fake.on_lan = ("192.168.0.14", "REACHABLE")
        st = run(self.cfg, self.fake, "error", 2)
        self.assertEqual(st["state"], "home")

    def test_an_unreadable_ping_with_no_wifi_evidence_still_keeps_the_state(self):
        self.learn()
        st = run(self.cfg, self.fake, "error", 4 * 60)
        self.assertEqual(st["state"], "home")
        self.assertIn("unreadable", st["reason"])

    def test_a_ping_on_the_lan_does_not_look_at_the_table(self):
        self.learn()
        run(self.cfg, self.fake, "lan", 2)
        self.assertEqual(self.fake.acts("mac_on_lan"), [])

    def test_a_rotated_mac_is_learned_again_on_the_next_lan_pong(self):
        self.learn()
        self.fake.macs = {"192.168.0.14": "ba:11:22:33:44:55"}
        st = run(self.cfg, self.fake, "lan", 2)
        self.assertEqual(st["phone_lan_mac"], "ba:11:22:33:44:55")

    def test_a_rotated_mac_with_no_pong_is_not_found_and_away_comes(self):
        self.learn()
        self.fake.on_lan = None  # the phone now shows a different address
        st = run(self.cfg, self.fake, "unseen", 3 * 60 + 2)
        self.assertEqual(st["state"], "away")
        self.assertEqual(st["phone_lan_mac"], PHONE_MAC)  # the old one is kept

    def test_the_override_still_wins_over_the_wifi_signal(self):
        self.learn()
        self.fake.on_lan = ("192.168.0.14", "REACHABLE")
        st = presence.load_state(self.cfg)
        st["override"] = {"state": "away", "until": None, "set": self.fake.t}
        presence.write_state(self.cfg, st)
        st = run(self.cfg, self.fake, "unseen", 2)
        self.assertEqual(st["state"], "away")
        self.assertEqual(st["auto_state"], "home")

    def test_status_says_whether_the_address_was_learned(self):
        self.assertIn("not learned", presence.render_status({"state": "home"}, T0))
        st = self.learn()
        self.assertIn("learned at 192.168.0.14", presence.render_status(st, T0))


class NeighbourParsing(unittest.TestCase):
    def test_parse_real_ip_s_neigh_lines(self):
        got = presence.parse_neigh(TABLE + "garbage line\n")
        self.assertEqual(
            [(e["ip"], e["mac"], e["state"], e["confirmed"]) for e in got],
            [
                ("192.168.0.9", "02:00:5e:00:53:09", "STALE", 10049),
                ("192.168.0.11", None, "FAILED", 15069),
                ("192.168.0.1", "02:00:5e:00:53:01", "REACHABLE", 0),
                ("fe80::5eff:fe00:5301", "02:00:5e:00:53:01", "REACHABLE", 0),
            ],
        )

    def test_without_s_there_is_no_confirmation_time(self):
        got = presence.parse_neigh(
            "192.168.0.1 dev wlan1 lladdr 02:00:5e:00:53:01 REACHABLE \n"
        )
        self.assertIsNone(got[0]["confirmed"])

    def test_answered(self):
        fresh = presence.NEIGH_FRESH_S
        rows = [
            ("REACHABLE", 0, True),
            ("STALE", fresh, True),
            ("STALE", fresh + 1, False),
            ("STALE", None, False),
            ("DELAY", 0, False),
            ("PROBE", 0, False),
            ("FAILED", 0, False),
            ("INCOMPLETE", 0, False),
        ]
        for state, confirmed, want in rows:
            with self.subTest(state=state, confirmed=confirmed):
                self.assertEqual(
                    presence.answered(
                        entry("192.168.0.14", PHONE_MAC, state, confirmed)
                    ),
                    want,
                )

    def test_pong_lan_ip_takes_the_lan_path_only(self):
        lan = presence.ipaddress.ip_network("192.168.0.0/24")
        self.assertEqual(
            presence.pong_lan_ip(DERP_PONG + LAN_PONG, lan), "192.168.0.14"
        )
        self.assertIsNone(presence.pong_lan_ip(DERP_PONG + MOBILE_PONG, lan))
        self.assertIsNone(presence.pong_lan_ip("", lan))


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
            "IRIS_PRESENCE_PHONE": "my-phone",
            "IRIS_PRESENCE_TAILSCALE": ts,
            "IRIS_PRESENCE_LAMP_BIN": stub(self.dir, "lamp", record),
            # the text arrives on stdin, so a line starting with a dash is not an option
            "IRIS_MATRIX_SEND": stub(
                self.dir, "matrix", record + f"cat >> {self.log}; echo >> {self.log}\n"
            ),
            # never the real journal in a test
            "IRIS_PRESENCE_JOURNALCTL": stub(self.dir, "journalctl-empty", "exit 0\n"),
            **env,
        }
        return presence.System(presence.Config(settings, home=self.dir))

    def test_phone_signals(self):
        self.assertEqual(self.system(DERP_PONG + LAN_PONG).phone(), "lan")
        self.assertEqual(self.system(DERP_PONG + MOBILE_PONG).phone(), "off")
        self.assertEqual(self.system('ping "my-phone" timed out\n').phone(), "unseen")

    def neigh_system(self, *frames, route="default via 192.168.0.1 dev wlan1\n"):
        """A System whose `ip` prints the next frame of the table on each full listing (the
        last one repeats) and whose `ping` logs its argument to ping.log."""
        for n, frame in enumerate(frames):
            (pathlib.Path(self.dir) / f"neigh.{n}").write_text(frame)
        last = len(frames) - 1
        body = (
            f'D={self.dir}\n[ "$1" = "-4" ] && {{ printf %s {json.dumps(route)}; exit 0; }}\n'
            f'if [ -n "$4" ]; then n=$(cat $D/cnt 2>/dev/null || echo 0); '
            f'[ "$n" -gt {last} ] && n={last}; grep "^$4 " $D/neigh.$n; exit 0; fi\n'
            f"n=$(cat $D/cnt 2>/dev/null || echo 0); echo $((n+1)) > $D/cnt\n"
            f'[ "$n" -gt {last} ] && n={last}; cat $D/neigh.$n\n'
        )
        return self.system(
            IRIS_PRESENCE_IP=stub(self.dir, "ip", body),
            IRIS_PRESENCE_PING=stub(
                self.dir, "ping", f'echo "$@" >> {self.dir}/ping.log\nexit 1\n'
            ),
        )

    def pings(self):
        path = pathlib.Path(self.dir) / "ping.log"
        return path.read_text().splitlines() if path.exists() else []

    def test_phone_remembers_the_lan_address_of_the_pong(self):
        system = self.system(DERP_PONG + LAN_PONG)
        self.assertEqual(system.phone(), "lan")
        self.assertEqual(system.phone_lan_ip(), "192.168.0.14")
        other = self.system(DERP_PONG + MOBILE_PONG)
        self.assertEqual(other.phone(), "off")
        self.assertIsNone(other.phone_lan_ip())

    def test_neighbour_mac_reads_the_table_for_one_address(self):
        phone = f"192.168.0.14 dev wlan1 lladdr {PHONE_MAC}  used 5/5/5probes 1 REACHABLE \n"
        system = self.neigh_system(TABLE + phone)
        self.assertEqual(system.neighbour_mac("192.168.0.14"), PHONE_MAC)
        self.assertIsNone(system.neighbour_mac("192.168.0.11"))  # FAILED: no address
        self.assertIsNone(system.neighbour_mac("192.168.0.77"))  # not in the table

    def test_the_gateways_mac_is_never_learned(self):
        # a proxy-ARP router answers for every address: its MAC would keep him home for good
        proxied = "192.168.0.14 dev wlan1 lladdr 02:00:5e:00:53:01  used 5/5/5probes 1 REACHABLE \n"
        system = self.neigh_system(TABLE + proxied)
        self.assertIsNone(system.neighbour_mac("192.168.0.14"))
        self.assertIsNone(system.neighbour_mac("192.168.0.1"))

    def test_mac_found_at_a_new_address_is_pinged_and_confirmed(self):
        stale = f"192.168.0.31 dev wlan1 lladdr {PHONE_MAC}  used 90/280/90probes 1 STALE \n"
        gone = "192.168.0.14 dev wlan1  used 9/9/9probes 3 FAILED \n"
        system = self.neigh_system(TABLE + gone + stale)
        self.assertEqual(
            system.mac_on_lan(PHONE_MAC, "192.168.0.14"), ("192.168.0.31", "STALE")
        )
        self.assertEqual(
            self.pings(),
            [
                "-c 1 -W 1 192.168.0.14",
                "-c 1 -W 1 192.168.0.31",
            ],  # the learned and the new
        )

    def test_a_failed_entry_is_not_the_phone(self):
        failed = "192.168.0.14 dev wlan1  used 9/9/9probes 3 FAILED \n"
        system = self.neigh_system(TABLE + failed)
        self.assertIsNone(system.mac_on_lan(PHONE_MAC, "192.168.0.14"))
        self.assertEqual(self.pings(), ["-c 1 -W 1 192.168.0.14"])  # once

    def test_an_old_stale_entry_is_not_proof(self):
        old = (
            f"192.168.0.14 dev wlan1 lladdr {PHONE_MAC}  used 9/9000/9probes 1 STALE \n"
        )
        system = self.neigh_system(TABLE + old)
        self.assertIsNone(system.mac_on_lan(PHONE_MAC, "192.168.0.14"))

    def test_an_entry_still_probing_is_waited_for_then_counts_when_reachable(self):
        mid = (
            f"192.168.0.14 dev wlan1 lladdr {PHONE_MAC}  used 1/9000/1probes 1 DELAY \n"
        )
        done = f"192.168.0.14 dev wlan1 lladdr {PHONE_MAC}  used 1/0/1probes 1 REACHABLE \n"
        system = self.neigh_system(mid, mid, done)
        with mock.patch.object(presence, "pause") as sleep:
            got = system.mac_on_lan(PHONE_MAC, "192.168.0.14")
        self.assertEqual(got, ("192.168.0.14", "REACHABLE"))
        self.assertGreaterEqual(sleep.call_count, 1)

    def test_a_probe_that_never_ends_stops_waiting_and_is_not_proof(self):
        stuck = (
            f"192.168.0.14 dev wlan1 lladdr {PHONE_MAC}  used 1/9000/1probes 1 PROBE \n"
        )
        system = self.neigh_system(stuck)
        with mock.patch.object(presence, "pause") as sleep:
            self.assertIsNone(system.mac_on_lan(PHONE_MAC, "192.168.0.14"))
        self.assertEqual(sleep.call_count, presence.NEIGH_SETTLE_S)

    def test_the_learned_address_and_the_table_address_are_pinged_once(self):
        same = f"192.168.0.14 dev wlan1 lladdr {PHONE_MAC}  used 1/0/1probes 1 REACHABLE \n"
        system = self.neigh_system(same)
        system.mac_on_lan(PHONE_MAC, "192.168.0.14")
        self.assertEqual(self.pings(), ["-c 1 -W 1 192.168.0.14"])

    def test_an_ipv6_entry_is_evidence_but_is_never_pinged(self):
        v6 = f"fe80::1 dev wlan1 lladdr {PHONE_MAC}  used 1/100/1probes 1 STALE \n"
        system = self.neigh_system(v6)
        self.assertEqual(system.mac_on_lan(PHONE_MAC, None), ("fe80::1", "STALE"))
        self.assertEqual(self.pings(), [])

    def test_no_address_and_no_entry_means_no_ping(self):
        system = self.neigh_system(TABLE)
        self.assertIsNone(system.mac_on_lan(PHONE_MAC, None))
        self.assertEqual(self.pings(), [])

    def test_at_most_two_pings_and_never_an_ipv6_one(self):
        many = (
            "".join(
                f"192.168.0.{n} dev wlan1 lladdr {PHONE_MAC}  used 1/2000/1probes 1 STALE \n"
                for n in (20, 21, 22)
            )
            + f"fe80::1 dev wlan1 lladdr {PHONE_MAC}  used 1/2000/1probes 1 STALE \n"
        )
        system = self.neigh_system(many)
        system.mac_on_lan(PHONE_MAC, "192.168.0.14")
        self.assertEqual(len(self.pings()), 2)
        self.assertNotIn(":", " ".join(self.pings()))

    def test_a_missing_ip_command_is_no_evidence_not_a_crash(self):
        system = self.system(IRIS_PRESENCE_IP=str(pathlib.Path(self.dir) / "absent"))
        self.assertIsNone(system.mac_on_lan(PHONE_MAC, "192.168.0.14"))
        self.assertIsNone(system.neighbour_mac("192.168.0.14"))

    def test_a_whole_tick_with_the_real_system(self):
        reach = f"192.168.0.31 dev wlan1 lladdr {PHONE_MAC}  used 1/0/1probes 1 REACHABLE \n"
        system = self.neigh_system(reach)
        system.cfg.data.mkdir(parents=True)
        presence.write_state(
            system.cfg,
            {
                "phone_lan_mac": PHONE_MAC,
                "phone_lan_ip": "192.168.0.14",
                "state": "home",
            },
        )
        done = presence.tick(system.cfg, system)
        self.assertEqual(done["state"], "home")
        self.assertEqual(done["phone_lan_ip"], "192.168.0.31")
        self.assertIn("Wi-Fi address", done["reason"])

    def test_unseen_while_this_box_is_offline_is_not_news(self):
        system = self.system(
            'ping "my-phone" timed out\n', status='{"BackendState":"Stopped"}'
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
        self.assertEqual(
            lines[1:3], ["-q --timeout 30 --to matrix --text-only -", "hello"]
        )
        self.assertEqual(
            lines[3:5],
            [
                "-q --timeout 30 --to matrix:!abc:example.org --text-only -",
                "hello again",
            ],
        )

    def test_matrix_text_goes_on_stdin_not_in_argv(self):
        system = self.system()
        system.matrix("--help me, I am a dash line")
        lines = self.log.read_text().splitlines()
        self.assertEqual(lines[0], "-q --timeout 30 --to matrix --text-only -")
        self.assertEqual(lines[1], "--help me, I am a dash line")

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

    def test_announce_never_replaces_another_writers_file(self):
        system = self.system()
        spool = system.cfg.data / "voice-spool"
        spool.mkdir(parents=True)
        (spool / "1000000.json").write_text("the listener's session")
        with unittest.mock.patch("time.time", return_value=1000.0):
            system.announce("Welcome back.")
        self.assertEqual((spool / "1000000.json").read_text(), "the listener's session")
        names = sorted(p.name for p in spool.iterdir())
        self.assertEqual(names, ["1000000.json", "1000001.json"])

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

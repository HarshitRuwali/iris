"""Run: python3 -I services/iris-voice-relay/tests/test_focus.py (from the repo root).

Checks the follow-ups that depend on the focus (the subject of the last action: lamp, music,
timer or hermes): they run locally while the focus is in force and only for a wake or follow
session; the newest action wins; the focus lapses after IRIS_CONTEXT_S; "stop" follows it;
"again" repeats the last step; a garbled one-to-three word follow-up gets one short question
instead of going to Hermes; lamp mishearings are repaired; and every local action lands in
the shared history. Everything is stubbed: the lamp, playerctl and the timers are fakes, and
the lamp's state file is in a temporary directory (nothing is sent to the real lamp).
"""

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).resolve().parent.parent / (name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


intents = load("iris_intents")
m = load("iris_voice_relay")
m.log = lambda *a: None
LAMP = "/home/test/.local/bin/iris-lamp"
WINDOW = m.CONTEXT_DEFAULT_S
NOW = 1_800_000_000.0  # the fake clock's start


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


class Fake:
    """One runner for the lamp command and playerctl: records every argv. Soloist is not
    installed, so playerctl answers (a Spotify player at volume 0.5)."""

    def __init__(self):
        self.lamp, self.player = [], []

    def __call__(self, cmd, **kwargs):
        if cmd[0] == LAMP:
            self.lamp.append(cmd[1:])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] != "playerctl":
            raise FileNotFoundError(cmd[0])
        self.player.append(cmd[1:])
        out = "spotify" if cmd[1] == "-l" else "0.5"
        return subprocess.CompletedProcess(cmd, 0, out, "")


class FakeTimer:
    """A threading.Timer that never fires."""

    def __init__(self, seconds, fn, args=()):
        self.seconds, self.cancelled, self.daemon = seconds, False, False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


class Case:
    """A relay with fake handlers, a fake clock and a lamp state file of its own."""

    def __init__(self, window=None):
        os.environ["IRIS_LAMP_BIN"] = LAMP
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-focus-test-"))
        os.environ["IRIS_LAMP_STATE"] = str(tmp / "lamp-state.json")
        if window:
            os.environ["IRIS_CONTEXT_S"] = str(window)
        else:
            os.environ.pop("IRIS_CONTEXT_S", None)
        self.state = tmp / "lamp-state.json"
        self.clock = [NOW]
        self.fake = Fake()
        r = self.r = m.Relay()
        r.local.runner = self.fake
        r.threads, r.started = [], []
        r.local.spawn = lambda fn: (
            r.threads.append(threading.Thread(target=fn)),
            r.threads[-1].start(),
        )
        r.start_run = lambda req, session=None, test=False, fast=True: r.started.append(
            req.text
        )
        r.focus.clock = lambda: self.clock[0]
        r.timers.timer = FakeTimer

    def lamp_commanded(self, ago, mode=None, power=True):
        """The lamp state file as the daemon leaves it, `ago` seconds before now."""
        self.state.write_text(json.dumps({"power": power, "mode": mode}))
        at = self.clock[0] - ago
        os.utime(self.state, (at, at))

    def tick(self, seconds):
        self.clock[0] += seconds

    def say(self, text, origin="follow"):
        self.r.on_session(text, pathlib.Path("/nonexistent.wav"), origin=origin)
        while self.r.threads:
            self.r.threads.pop().join(5)
        return self

    def spoken(self):
        return [item[1] for item in self.r.voice._q]

    def history(self):
        return [(h["role"], h["content"]) for h in self.r.recent_history()]


def lamp_after(text, ago=10, mode=None, origin="follow"):
    c = Case()
    c.lamp_commanded(ago, mode)
    c.say(text, origin)
    return c


LAMP_FOLLOW_UPS = {
    "chill": ["party", "chill"],
    "Chill.": ["party", "chill"],
    "disco": ["party", "disco"],
    "party": ["party", "party"],
    "now chill": ["party", "chill"],
    "rainbow": ["party", "rainbow"],
    "breathe": ["party", "breathe"],
    "red": ["preset", "red"],
    "make it warm": ["preset", "warm"],
    "set it to cozy": ["preset", "cozy"],
    "go blue": ["preset", "blue"],
    "candle": ["preset", "candle"],
    "back to normal": ["preset", "default"],
    "normal": ["preset", "default"],
    "default": ["preset", "default"],
    "warm": ["preset", "warm"],
    "brighter": ["brightness", "up"],
    "a bit brighter": ["brightness", "up"],
    "dimmer": ["brightness", "down"],
    "dim": ["brightness", "down"],
    "50 percent": ["brightness", "50"],
    "make it 30 percent": ["brightness", "30"],
    "on": ["on"],
    "turn it off": ["off"],
    "off": ["off"],
    "music mode": ["music"],
    # mishearings of a lamp word, a party word and a name one edit away
    "chilled": ["party", "chill"],
    "chilly": ["party", "chill"],
    "shill": ["party", "chill"],
    "sunsat": ["preset", "sunset"],
    "make it lavander": ["preset", "lavender"],
    "brightter": ["brightness", "up"],
}


def test_lamp_follow_ups_run_inside_the_window():
    for text, argv in LAMP_FOLLOW_UPS.items():
        for origin in ("follow", "wake"):
            c = lamp_after(text, origin=origin)
            check(
                c.fake.lamp == [argv], f"{text!r} {origin}: want {argv}, {c.fake.lamp}"
            )
            check(c.r.started == [], f"{text!r} went to Hermes")
            check(c.spoken() == [], f"{text!r} was spoken: {c.spoken()}")


def test_lamp_follow_ups_do_nothing_outside_the_window_or_for_the_tv():
    for text in LAMP_FOLLOW_UPS:
        if text in (
            "on",
            "off",
            "party",
            "disco",
            "default",
            "turn it off",
            "music mode",
        ):
            continue  # some of these are commands of their own (see below)
        c = lamp_after(text, ago=WINDOW + 5)
        check(c.fake.lamp == [], f"{text!r} ran outside the window: {c.fake.lamp}")
        c = Case()
        c.say(text)
        check(c.fake.lamp == [], f"{text!r} ran with no lamp command: {c.fake.lamp}")
    for text in LAMP_FOLLOW_UPS:
        for origin in ("heard", "armed"):
            c = lamp_after(text, origin=origin)
            check(c.fake.lamp == [], f"{text!r} ran for a {origin} session")
            check(c.r.started == [] and c.spoken() == [], f"{text!r} {origin} spoke")


def test_a_window_of_the_lamp_state_file_mtime_is_the_lamp_focus():
    # whoever commanded the lamp (Hermes with the skill, the shell) moves the state file
    c = Case()
    c.lamp_commanded(WINDOW - 1)
    c.say("chill")
    check(c.fake.lamp == [["party", "chill"]], f"{c.fake.lamp}")
    c = Case()
    c.lamp_commanded(WINDOW + 1)
    c.say("chill")
    check(c.fake.lamp == [] and c.r.started == ["chill"], f"{c.fake.lamp}")
    c = Case(window=30)  # IRIS_CONTEXT_S
    c.lamp_commanded(20)
    c.say("chill")
    check(c.fake.lamp == [["party", "chill"]], "a 30 s window")
    c = Case(window=30)
    c.lamp_commanded(40)
    c.say("chill")
    check(c.fake.lamp == [], "40 s is past a 30 s window")
    os.environ.pop("IRIS_CONTEXT_S", None)


def test_stop_follows_the_focus():
    # a party or music mode on the lamp in the window: stop ends it
    for mode in ("party", "chill", "music"):
        c = lamp_after("stop", mode=mode)
        check(c.fake.lamp == [["party", "off"]], f"stop in {mode}: {c.fake.lamp}")
        check(c.fake.player == [], "stop touched the player")
    # a static look: stop keeps its old meaning (cut off speech), the lamp is left alone
    c = lamp_after("stop", mode=None)
    check(
        c.fake.lamp == [] and c.fake.player == [], "stop moved the lamp or the player"
    )
    check(c.r.started == [], "stop went to Hermes")
    # the party is over the window: stop is not the party's
    c = lamp_after("stop", ago=WINDOW + 5, mode="party")
    check(c.fake.lamp == [], f"stop ended a party outside the window: {c.fake.lamp}")
    # music playing and an expired lamp command: stop never steals to the lamp
    c = Case()
    c.lamp_commanded(WINDOW + 60, mode="party")
    c.r.focus.note("music")
    c.tick(WINDOW + 1)
    c.say("stop")
    check(c.fake.lamp == [], "stop reached the lamp after the focus lapsed")
    check(c.fake.player == [], "stop paused the music with no music focus")
    # "stop" in the music focus pauses; in a timer focus it stays the speech stop
    c = Case()
    c.say("next song")
    c.say("stop")
    check(["-p", "spotify", "pause"] in c.fake.player, f"{c.fake.player}")
    c = Case()
    c.say("set a timer for 10 minutes")
    c.say("stop")
    check(len(c.r.timers.items) == 1, "stop cancelled the timer")
    # a heard session never stops the party
    c = lamp_after("stop", mode="party", origin="heard")
    check(c.fake.lamp == [], "the TV stopped the party")
    # the explicit phrase still works anywhere
    c = Case()
    c.say("stop the party")
    check(c.fake.lamp == [["party", "off"]], "stop the party")


def test_the_newest_action_is_the_focus():
    c = Case()
    c.lamp_commanded(100)
    c.r.focus.note("music")  # at NOW: newer than the lamp command
    c.say("chill")  # music focus: no lamp, and the garbled prompt is the music's
    check(c.fake.lamp == [], f"an older lamp focus won: {c.fake.lamp}")
    check(c.spoken() == ["Louder or quieter?"], f"{c.spoken()}")
    c = Case()
    c.r.focus.note("music")
    c.tick(30)
    c.lamp_commanded(-30 + 0)  # the lamp commanded after the music
    os.utime(c.state, (NOW + 40, NOW + 40))
    c.tick(15)
    c.say("chill")
    check(
        c.fake.lamp == [["party", "chill"]], f"a newer lamp command lost: {c.fake.lamp}"
    )
    c = Case()
    c.lamp_commanded(5)
    c.tick(2)
    c.r.focus.note("hermes")  # Hermes was asked something since
    c.say("chill")
    check(c.fake.lamp == [] and c.r.started == ["chill"], "hermes focus did not win")
    c = Case()
    c.say("lamp warm")  # a local lamp command, then music
    c.tick(3)
    c.say("next song")
    c.tick(3)
    c.say("brighter")  # the focus is music: brighter is not the lamp's now
    check(c.fake.lamp == [["preset", "warm"]], f"{c.fake.lamp}")


def test_music_follow_ups():
    c = Case()
    c.say("next song")
    c.say("another one")
    c.say("back")
    c.say("louder")
    c.say("again")
    c.say("a bit more")
    nexts = [x for x in c.fake.player if x[-1] == "next"]
    check(len(nexts) == 2, f"next twice: {c.fake.player}")
    check(["-p", "spotify", "previous"] in c.fake.player, "back")
    ups = [x for x in c.fake.player if x[-1].endswith("+")]
    check(len(ups) == 3, f"louder, again, a bit more: {c.fake.player}")
    check(c.r.started == [], "a music follow-up went to Hermes")
    # the music focus lapses
    c = Case()
    c.say("next song")
    c.tick(WINDOW + 1)
    c.say("another one")
    check(c.r.started == ["another one"], "the music focus outlived the window")
    # "again" repeats only a step of the same subject
    c = Case()
    c.say("lamp brighter")
    c.tick(2)
    c.say("next song")
    c.say("again")
    nexts = [x for x in c.fake.player if x[-1] == "next"]
    check(len(nexts) == 2, "again repeated the wrong subject's step")
    # the lamp commanded by someone else since the relay's own step: nothing to repeat
    c = Case()
    c.say("lamp brighter")
    c.tick(m.STEP_SLACK_S + 5)
    c.lamp_commanded(0)
    c.say("again")
    check(
        c.fake.lamp == [["brightness", "up"]],
        f"again repeated a stale step: {c.fake.lamp}",
    )
    check(c.spoken() == ["Which light setting?"], f"{c.spoken()}")


def test_again_repeats_the_lamp_step_while_the_lamp_is_the_focus():
    c = Case()
    c.say("lamp brighter")
    c.lamp_commanded(0)  # the daemon's write for that command
    c.say("again")
    c.say("a bit more")
    check(c.fake.lamp == [["brightness", "up"]] * 3, f"{c.fake.lamp}")
    c = Case()
    c.say("dim the lights")
    c.lamp_commanded(0)
    c.say("more")
    check(c.fake.lamp == [["brightness", "down"]] * 2, f"{c.fake.lamp}")
    c = Case()
    c.say("lamp warm")
    c.lamp_commanded(0)
    c.say("again")  # warm is not a step: nothing to repeat, the lamp asks
    check(c.fake.lamp == [["preset", "warm"]], f"{c.fake.lamp}")


def test_timer_follow_ups():
    c = Case()
    c.say("set a timer for 10 minutes")
    c.say("add five minutes")
    item = c.r.timers.items[-1]
    check(item["seconds"] == 900 and len(c.r.timers.items) == 1, f"{item}")
    check(c.spoken()[-1] == "Timer extended: 15 minutes left.", f"{c.spoken()}")
    c.say("how long left")
    check("15 minutes left on the timer" in c.spoken()[-1], f"{c.spoken()}")
    c.say("cancel it")
    check(c.r.timers.items == [], "cancel it kept the timer")
    c.say("add five minutes")
    check(c.spoken()[-1] == "No timer is running.", f"{c.spoken()}")
    c = Case()
    c.say("set a timer for 10 minutes")
    c.tick(WINDOW + 1)
    c.say("cancel it")  # outside the window "cancel it" is the old speech stop
    check(len(c.r.timers.items) == 1, "the timer focus outlived the window")


def test_garbled_follow_ups_get_one_short_question():
    for text in ("I'm", "See it's it.", "hmm yes"):
        c = lamp_after(text)
        check(c.spoken() == ["Which light setting?"], f"{text!r}: {c.spoken()}")
        check(c.r.started == [] and c.fake.lamp == [], f"{text!r} ran or went on")
    c = Case()
    c.say("next song")
    c.say("I'm")
    check(c.spoken() == ["Louder or quieter?"], f"{c.spoken()}")
    c = Case()
    c.say("set a timer for 10 minutes")
    c.say("I'm")
    check(c.spoken()[-1] == "Sorry, what about the timer?", f"{c.spoken()}")


def test_the_question_is_narrow():
    # four words, a question or request, no focus, or the TV: as before
    for text in (
        "I think it is",
        "what's the weather",
        "tell me more",
        "play jazz now",
    ):
        c = lamp_after(text)
        check(c.spoken() == [] and c.r.started == [text], f"{text!r}: {c.spoken()}")
    c = Case()
    c.say("I'm")
    check(c.spoken() == [] and c.r.started == ["I'm"], "asked with no focus")
    c = lamp_after("I'm", ago=WINDOW + 5)
    check(c.spoken() == [] and c.r.started == ["I'm"], "asked past the window")
    c = lamp_after("I'm", origin="heard")
    check(c.spoken() == [] and c.r.started == [], "the TV was asked")
    c = Case()
    c.r.focus.note("hermes")
    c.say("I'm")
    check(c.spoken() == [] and c.r.started == ["I'm"], "hermes focus asked")


def test_her_own_questions_match_no_command():
    for q in intents.FOCUS_PROMPTS.values():
        for origin in ("wake", "follow", "heard", "armed"):
            check(intents.match(q, origin) is None, f"her question {q!r} matches")
            check(intents.context_match(q, origin, "lamp") is None, f"{q!r} in context")


def test_lamp_mishearings_are_repaired_for_lamp_phrases_only():
    for text, argv in {
        "Change the lamb to party more.": ["party", "party"],
        "the lump on": ["on"],
        "turn the lamps off": ["off"],
        "lamb chilly": ["party", "chill"],
        "make the lamp sunsat": ["preset", "sunset"],
        "party more": ["party", "party"],
    }.items():
        c = Case()
        c.say(text, "wake")
        check(c.fake.lamp == [argv], f"{text!r}: want {argv}, {c.fake.lamp}")
    # no lamp word and no window: no repair, no lamp
    for text in (
        "sunsat",
        "chilly",
        "lamb",
        "the lump",
        "light",
        "right",
        "night shift",
    ):
        c = Case()
        c.say(text)
        check(c.fake.lamp == [], f"{text!r} ran the lamp: {c.fake.lamp}")
    # a plain word one edit from a name is not turned into one
    c = lamp_after("make it right")
    check(c.fake.lamp == [], f"right became a look: {c.fake.lamp}")
    # the TV may not run the repaired phrase either
    for origin in ("heard", "armed"):
        c = Case()
        c.say("Change the lamb to party more.", origin)
        check(c.fake.lamp == [], f"{origin} ran a repaired lamp phrase")


def test_the_matcher_itself_refuses_the_tv():
    for origin in ("heard", "armed", None, "other"):
        for subject, text in (
            ("lamp", "chill"),
            ("music", "another one"),
            ("timer", "cancel it"),
        ):
            check(
                intents.context_match(text, origin, subject, True, "volume_up") is None,
                f"{text!r} matched for {origin}",
            )
        req = m.Utterance("I'm", origin=origin or "heard")
        c = Case()
        c.r.focus.note("lamp")
        check(c.r.focus_prompt(req) is None, f"the TV was asked ({origin})")
        check(c.r.context_intent(req) is None, f"the TV got a focus intent ({origin})")


def test_a_hermes_run_takes_the_focus():
    c = Case()
    c.lamp_commanded(5)
    c.r.post_run = lambda body: ("rid", None, "sid")
    real = m.RunWatcher
    m.RunWatcher = lambda *a: type("W", (), {"run": lambda self: None})()
    try:
        c.tick(1)
        c.r.launch_run(
            m.Utterance("tell me a story", origin="wake"), None, False, None, None
        )
    finally:
        m.RunWatcher = real
    check(c.r.focus.active()[0] == "hermes", f"{c.r.focus.active()}")
    c.say("chill")
    check(c.fake.lamp == [], "the lamp kept the focus after a Hermes run")


def test_music_and_other_commands_are_not_stolen_by_the_lamp_window():
    for text, want in {
        "play some music": ["-p", "spotify", "play"],
        "next song": ["-p", "spotify", "next"],
        "stop the music": ["-p", "spotify", "pause"],
        "pause": ["-p", "spotify", "pause"],
    }.items():
        c = lamp_after(text, mode="party")
        check(c.fake.lamp == [], f"{text!r} reached the lamp")
        check(
            any(x[: len(want)] == want for x in c.fake.player),
            f"{text!r}: {c.fake.player}",
        )
    c = lamp_after("what time is it", mode="party")
    check(c.fake.lamp == [] and len(c.spoken()) == 1, "the time")


def test_every_local_action_is_in_the_history():
    c = Case()
    c.say("party mode", "wake")
    c.lamp_commanded(0, mode="party")
    c.say("chill")
    c.say("brighter")
    c.say("stop")
    c.say("next song")
    c.say("I'm")
    c.say("set a timer for 10 minutes")
    c.say("add five minutes")
    c.say("cancel it")
    said = [content for role, content in c.history()]
    for text in (
        "party mode",
        "Lamp in party mode.",
        "Lamp in chill mode.",
        "Lamp brighter.",
        "Lamp party mode off.",
        "Skipped.",
        "Louder or quieter?",
        "Timer extended: 15 minutes left.",
        "Timer cancelled.",
    ):
        check(text in said, f"history lacks {text!r}: {said}")
    check("I'm" in said, "the garbled words are not in the history")


def test_the_focus_comes_from_the_handler_that_ran():
    c = Case()
    for text in ("lamp warm", "next song", "set a timer for 10 minutes"):
        c.say(text)
        c.tick(1)
    check(c.r.focus.subject == "timer", c.r.focus.subject)
    # a failed lamp command is not an action on the lamp
    c = Case()
    c.fake.__class__ = type(
        "Down",
        (Fake,),
        {
            "__call__": lambda self, cmd, **k: subprocess.CompletedProcess(
                cmd, 1, "", "x"
            )
        },
    )
    c.say("lamp on")
    check(
        c.r.focus.subject is None,
        f"a failed command set the focus: {c.r.focus.subject}",
    )
    # the focus is read, never written, by a test session
    c = Case()
    c.r.on_session("lamp on", pathlib.Path("/x.wav"), test=True, origin="wake")
    check(c.r.focus.subject is None, "a test session set the focus")


test_lamp_follow_ups_run_inside_the_window()
test_lamp_follow_ups_do_nothing_outside_the_window_or_for_the_tv()
test_a_window_of_the_lamp_state_file_mtime_is_the_lamp_focus()
test_stop_follows_the_focus()
test_the_newest_action_is_the_focus()
test_music_follow_ups()
test_again_repeats_the_lamp_step_while_the_lamp_is_the_focus()
test_timer_follow_ups()
test_garbled_follow_ups_get_one_short_question()
test_the_question_is_narrow()
test_her_own_questions_match_no_command()
test_lamp_mishearings_are_repaired_for_lamp_phrases_only()
test_the_matcher_itself_refuses_the_tv()
test_a_hermes_run_takes_the_focus()
test_music_and_other_commands_are_not_stolen_by_the_lamp_window()
test_every_local_action_is_in_the_history()
test_the_focus_comes_from_the_handler_that_ran()
print(
    "ok: the focus (lamp, music, timer, hermes), its window, stop, again, the question and the history"
)

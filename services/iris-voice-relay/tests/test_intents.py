"""Run: python3 -I services/iris-voice-relay/tests/test_intents.py (from the repo root).

Checks the local fast path: iris_intents.match (pure matching) and how the relay uses it.
A matched command never starts a Hermes run, a handler that cannot do it hands the request
to Hermes, and a test session never runs a handler. Everything is stubbed: playerctl is a
fake runner (and a fake `soloist ctl`), and subprocess.run / Popen raise if anything real is reached.
"""

import datetime
import importlib.util
import json
import os
import pathlib
import subprocess
import tempfile
import threading
import time


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).resolve().parent.parent / (name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


intents = load("iris_intents")
m = load("iris_voice_relay")

POSITIVE = {
    "time": [
        "What time is it?",
        "What's the time?",
        "time",
        "Hey Iris what time is it?",
        "Iris, what's the time right now?",
        "Can you tell me the time please?",
    ],
    "date": [
        "What's the date?",
        "What day is it?",
        "What's today's date?",
        "What is today's date",
    ],
    "pause": [
        "pause",
        "Iris, pause the music.",
        "Pause the music",
        "stop the music",
        "Stop the song.",
        "Could you pause the music for me?",
    ],
    "resume": [
        "resume",
        "continue the music",
        "continue playing the song",
        "Okay, continue it.",
        "unpause",
        "Resume the music.",
    ],
    "play_music": [
        "Play some songs from Spotify for me.",
        "play music",
        "play some songs",
        "Play songs from Spotify",
        "play Spotify",
        "play",
        "Play the music.",
        "Play my music.",
        "Can you play some music please?",
    ],
    "next": [
        "Okay, next song please.",
        "next song",
        "next track",
        "skip the song",
        "Skip this song.",
    ],
    "previous": ["previous", "previous song", "go back a song", "last song"],
    "now_playing": [
        "What's playing?",
        "what song is this",
        "What is playing right now",
    ],
    "volume_up": ["volume up", "louder", "Turn it up.", "a bit louder"],
    "volume_down": ["volume down", "quieter", "Turn it down", "Please turn it down."],
    "set_volume": [
        "volume 40",
        "Set volume to 40 percent",
        "Volume to 30 percent.",
        "Set the volume to 40%",
        "volume 100",
        "volume 0",
    ],
    "mute": ["mute", "Mute the music."],
    "unmute": ["unmute", "Unmute the music."],
    "thanks": ["thanks", "Thank you.", "Cheers!", "Thanks, Iris."],
    "goodbye": ["bye", "good night", "Goodbye."],
    "stop_speech": [
        "stop",
        "Never mind.",
        "cancel",
        "shut up",
        "be quiet",
        "Hey Iris, stop.",
    ],
}
NEGATIVE = [
    "Pause the music and check the alerts.",
    "pause the music and check alerts",
    "Play Bohemian Rhapsody.",
    "Play some music by Queen",
    "Play some songs from my workout playlist",
    "Why is the music so loud?",
    "What time is the meeting tomorrow?",
    "What time is it in Tokyo?",
    "Next week remind me to call mom.",
    "There's some sort of me.",
    "Stop the gateway.",
    "Volume 150",
    "Turn the TV up",
    "What's the weather?",
    "Thanks for checking the alerts",
    "Good night to the kids",
    "Continue.",
    "Okay, continue.",
    "Next.",
    "Skip.",
    "Go back.",
    "Back.",
    "Continue with the report",
    "",
    "okay",
    "please",
]


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def test_bare_play_needs_a_wake_phrase():
    for origin in (None, "wake"):
        want = (
            intents.match("Play.") if origin is None else intents.match("Play.", origin)
        )
        check(want is not None and want.name == "play_music", f"Play. for {origin}")
    for origin in ("follow", "armed", "heard"):
        check(
            intents.match("Play.", origin) is None, f"bare Play. matched for {origin}"
        )
        got = intents.match("Play some music.", origin)
        check(got is not None and got.name == "play_music", f"play some music {origin}")


def test_matching():
    for name, texts in POSITIVE.items():
        for t in texts:
            got = intents.match(t)
            check(
                got is not None and got.name == name, f"{t!r}: want {name}, got {got}"
            )
    for t in NEGATIVE:
        check(
            intents.match(t) is None, f"{t!r} must go to Hermes, got {intents.match(t)}"
        )
    check(intents.match("Set volume to 40 percent").args == {"n": "40"}, "volume arg")
    check(intents.match("volume 40%").args == {"n": "40"}, "volume % arg")


# ---- relay level ---------------------------------------------------------------------------

REAL_RUN, REAL_POPEN = subprocess.run, subprocess.Popen


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


class FakePlayerctl:
    """A fake `playerctl`: `players` is what -l lists; `title` what metadata returns."""

    def __init__(
        self,
        players=("spotify",),
        title="Song",
        volume="0.5",
        status="Playing",
    ):
        self.players, self.title, self.volume = list(players), title, volume
        self.status = status
        self.cmds = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(cmd)
        if cmd[0] != "playerctl":  # soloist is not installed
            raise FileNotFoundError(cmd[0])
        args = [a for a in cmd[1:] if a not in ("-p",)]
        if cmd[1] == "-l":
            out = "\n".join(self.players)
            return subprocess.CompletedProcess(cmd, 0 if self.players else 1, out, "")
        if not self.players:
            return subprocess.CompletedProcess(cmd, 1, "", "No players found")
        out = (
            self.title
            if "xesam:title" in args
            else f"{self.status}\t{self.title}\tArtist"
            if "--format" in args
            else self.volume
            if args[-1:] == ["volume"]
            else ""
        )
        return subprocess.CompletedProcess(cmd, 0, out, "")


SOLOIST = m.soloist_bin()
SOLOIST_NOW = (
    "Take Me To Church - Hozier\n"
    "  playing | 3:09 / 4:01 | vol 50% | shuffle:on\n"
    "  from: Crying Sad Mix\n"
)


class FakeSoloist:
    """A fake `soloist ctl`: `active` is the status line, `now` what `ctl now` prints
    (a volume change rewrites its "vol N%"). Every other command succeeds silently. A
    playerctl call is recorded in `cmds` too and gets a "no players" answer."""

    def __init__(self, active="yes", now=SOLOIST_NOW, missing=False):
        self.active, self.now, self.missing = active, now, missing
        self.cmds = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(cmd)
        if cmd[0] == "playerctl":
            return subprocess.CompletedProcess(cmd, 1, "", "No players found")
        if self.missing:
            raise FileNotFoundError(cmd[0])
        verb = cmd[2]
        out = {
            "status": f"soloist: running (pid 1)\n  logged in: yes\n"
            f"  active device: {self.active}\n",
            "now": self.now,
        }.get(verb, "")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def soloist_cmds(self):
        return [c for c in self.cmds if c[0] == SOLOIST and c[2] != "status"]


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-intents-test-"))
    m.SPOOL = tmp / "spool"
    m.SPOOL.mkdir()
    m.ARM, m.SPEAKING, m.BARGE = (m.SPOOL / n for n in (".arm", ".speaking", ".barge"))
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")  # never a real synthesiser
    return tmp


def new_relay(fake):
    """A relay whose local handlers use `fake` and whose threads can be joined."""
    r = m.Relay()
    r.local.runner = fake
    r.threads = []
    r.local.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn)),
        r.threads[-1].start(),
    )
    r.started = []

    def start_run(req, session=None, test=False):
        r.started.append((req.text, test))

    r.start_run = start_run
    return r


def say_to(r, text, test=False, origin="wake"):
    r.on_session(text, pathlib.Path("/nonexistent.wav"), test=test, origin=origin)
    for t in r.threads:
        t.join(5)


def queued(r):
    return [item[1] for item in r.voice._q]


def test_local_reply_skips_hermes():
    fake = FakePlayerctl()
    r = new_relay(fake)
    say_to(r, "Iris, pause the music.")
    check(r.started == [], f"matched intent started a run: {r.started}")
    check(
        ["playerctl", "-p", "spotify", "pause"] in fake.cmds,
        f"cmds {fake.cmds}",
    )
    check(queued(r) == ["Paused."], f"spoken {r.voice._q}")
    posts = [r.voice._posts.get_nowait()[0] for _ in range(2)]
    check(posts == ["You: Iris, pause the music.", "Iris: Paused."], f"posts {posts}")
    check(
        [h["content"] for h in r.recent_history()]
        == ["Iris, pause the music.", "Paused."],
        f"history {r.history}",
    )


def test_unmatched_goes_to_hermes():
    fake = FakePlayerctl()
    r = new_relay(fake)
    say_to(r, "Pause the music and check the alerts.")
    check(
        r.started == [("Pause the music and check the alerts.", False)], f"{r.started}"
    )
    check(fake.cmds == [] and r.voice._q == [], "unmatched request ran a handler")


def test_local_reply_not_held_behind_a_run():
    r = new_relay(FakePlayerctl())
    r.runs["r1"] = {"session": "s", "text": "slow", "seq": 1, "started": time.time()}
    r.voice.say("hermes reply", 2)
    # the real path: Local.finish picks the seq
    r.local.finish(m.Utterance("pause"), "Paused.")
    item = r.voice._next_item()
    check(
        item is not None and item[:2] == (0, "Paused."),
        "local reply was held behind a running request",
    )


def test_play_declines_to_hermes():
    for fake in (FakePlayerctl(players=()), FakePlayerctl(title="")):
        r = new_relay(fake)
        say_to(r, "Play some songs from Spotify for me.")
        check(
            r.started == [("Play some songs from Spotify for me.", False)],
            f"{r.started}",
        )
        check(r.voice._q == [], "declined request was also answered locally")
        check(r.history == [], "declined request recorded as local")
        check(not any(c[-1] == "play" for c in fake.cmds), f"play ran: {fake.cmds}")
    fake = FakePlayerctl()
    r = new_relay(fake)
    say_to(r, "play some music")
    check(r.started == [] and queued(r) == ["Playing."], f"{r.started} {r.voice._q}")
    check(["playerctl", "-p", "spotify", "play"] in fake.cmds, f"{fake.cmds}")


def test_generic_play_only_on_spotify():
    fake = FakePlayerctl(players=("firefox.instance1",))
    r = new_relay(fake)
    say_to(r, "play some music")
    check(r.started == [("play some music", False)], f"{r.started}")
    check(
        r.voice._q == [] and not any(c[-1] == "play" for c in fake.cmds), f"{fake.cmds}"
    )
    say_to(r, "resume")  # other media commands still use the default player
    check(["playerctl", "play"] in fake.cmds, f"{fake.cmds}")
    check(queued(r) == ["Playing."], f"{queued(r)}")
    r = new_relay(FakePlayerctl(players=("spotify",)))
    say_to(r, "play music")
    check(r.started == [] and queued(r) == ["Playing."], f"{r.started} {queued(r)}")


def test_player_choice():
    fake = FakePlayerctl(players=("firefox.instance1", "spotify"))
    _, chosen = m.PlayerctlPlayer(new_relay(fake).local.run_cmd).players()
    check(chosen == "spotify", f"spotify not preferred: {chosen}")
    fake = FakePlayerctl(players=("firefox.instance1",))
    check(
        m.PlayerctlPlayer(new_relay(fake).local.run_cmd).players()[1] is None,
        "default player not used",
    )
    r = new_relay(FakePlayerctl(players=()))
    say_to(r, "pause")
    check(queued(r) == ["No music player is running."], f"{queued(r)}")


def raised(exc_type, fn):
    """The exc_type that fn() raised, or None."""
    try:
        fn()
    except exc_type as e:
        return e
    return None


def soloist_local(**kwargs):
    fake = FakeSoloist(**kwargs)
    return fake, new_relay(fake).local


def test_soloist_chosen_when_active():
    fake, local = soloist_local()
    check(isinstance(local.backend(), m.SoloistPlayer), "active device yes: Soloist")
    check(fake.cmds == [[SOLOIST, "ctl", "status"]], f"status only: {fake.cmds}")
    for active in ("no", "maybe"):
        _, local = soloist_local(active=active)
        check(
            isinstance(local.backend(), m.PlayerctlPlayer),
            f"active {active}: playerctl",
        )


def test_playerctl_when_soloist_missing_or_down():
    _, local = soloist_local(missing=True)
    check(isinstance(local.backend(), m.PlayerctlPlayer), "missing binary")
    r = new_relay(FakePlayerctl())  # the playerctl fake raises for the soloist binary
    say_to(r, "pause the music")
    check(queued(r) == ["Paused."], f"{queued(r)}")

    def down(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "not running")

    check(isinstance(new_relay(down).local.backend(), m.PlayerctlPlayer), "daemon down")

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 3)

    check(isinstance(new_relay(slow).local.backend(), m.PlayerctlPlayer), "timeout")
    fake, local = soloist_local(active="no")
    err = raised(m.PlayerError, lambda: local.do_pause(None))  # no MPRIS players
    check(err is not None, "playerctl path not taken")
    check(
        fake.cmds[-1] == ["playerctl", "-l"],
        f"playerctl path under Soloist off: {fake.cmds}",
    )


def test_soloist_commands_build_the_argv():
    fake, local = soloist_local()
    for handler, want in (
        ("pause", [SOLOIST, "ctl", "pause"]),
        ("next", [SOLOIST, "ctl", "next"]),
        ("previous", [SOLOIST, "ctl", "prev"]),
        ("play", [SOLOIST, "ctl", "play"]),
        ("resume", [SOLOIST, "ctl", "play"]),
    ):
        fake.cmds.clear()
        getattr(local, "do_" + handler)(None)
        check(want in fake.cmds, f"{handler}: {fake.cmds}")
        check(not any(c[0] == "playerctl" for c in fake.cmds), f"{handler} playerctl")
    check(local.do_set_volume(intents.match("volume 40")) == "Volume set to 40.", "set")
    check(fake.cmds[-1] == [SOLOIST, "ctl", "volume", "40"], f"{fake.cmds[-1]}")
    check(local.do_mute(None) == "Muted.", "mute")
    check(fake.cmds[-1] == [SOLOIST, "ctl", "volume", "0"], f"{fake.cmds[-1]}")
    check(local.do_unmute(None) == "Unmuted.", "unmute")
    check(
        fake.cmds[-1] == [SOLOIST, "ctl", "volume", "50"], f"restored: {fake.cmds[-1]}"
    )
    local.do_set_volume(intents.match("volume 0"))
    local.do_mute(None)  # already silent: keeps the volume remembered by the first mute
    local.do_unmute(None)
    check(fake.cmds[-1] == [SOLOIST, "ctl", "volume", "50"], f"{fake.cmds[-1]}")


def test_soloist_binary_from_env():
    saved = dict(m.os.environ)
    try:
        m.os.environ["SOLOIST_BIN"] = "/opt/s/soloist"
        check(m.soloist_bin() == "/opt/s/soloist", m.soloist_bin())
        m.os.environ["SOLOIST_BIN"] = "~/x/soloist"
        check(m.soloist_bin() == str(pathlib.Path.home() / "x/soloist"), "expanduser")
        del m.os.environ["SOLOIST_BIN"]
        check(m.soloist_bin().endswith("/.local/bin/soloist"), m.soloist_bin())
        check("~" not in m.soloist_bin(), "default not expanded")
    finally:
        m.os.environ.clear()
        m.os.environ.update(saved)


def test_soloist_now_playing():
    _, local = soloist_local()
    check(
        local.do_now_playing(None) == "Playing Take Me To Church by Hozier.",
        local.do_now_playing(None),
    )
    paused = SOLOIST_NOW.replace("playing |", "paused |")
    check(
        soloist_local(now=paused)[1].do_now_playing(None)
        == "Paused on Take Me To Church by Hozier.",
        "paused",
    )
    dashed = (
        "Hey - Remastered - Pixies\n  playing | 0:01 / 3:00 | vol 5% | shuffle:off\n"
    )
    check(
        soloist_local(now=dashed)[1].do_now_playing(None)
        == "Playing Hey - Remastered by Pixies.",
        "title with a dash",
    )
    check(
        soloist_local(now="")[1].do_now_playing(None) == "Nothing is playing.",
        "nothing loaded",
    )


def test_soloist_volume_steps():
    for vol, up, down in ((50, 60, 40), (95, 100, 85), (5, 15, 0)):
        now = SOLOIST_NOW.replace("vol 50%", f"vol {vol}%")
        fake, local = soloist_local(now=now)
        check(local.do_volume_up(None) == f"Volume set to {up}.", f"up from {vol}")
        check(fake.cmds[-1] == [SOLOIST, "ctl", "volume", str(up)], f"{fake.cmds[-1]}")
        check(local.do_volume_down(None) == f"Volume set to {down}.", f"down {vol}")
        check(
            fake.cmds[-1] == [SOLOIST, "ctl", "volume", str(down)], f"{fake.cmds[-1]}"
        )
    fake, local = soloist_local(now="")
    err = raised(m.SoloistError, lambda: local.do_volume_up(None))
    check(err is not None, "volume step with nothing loaded did not raise")
    check(fake.soloist_cmds() == [[SOLOIST, "ctl", "now"]], f"{fake.soloist_cmds()}")


def test_soloist_play_declines_when_nothing_loaded():
    fake = FakeSoloist(now="")
    r = new_relay(fake)
    say_to(r, "play some music")
    check(r.started == [("play some music", False)], f"{r.started}")
    check(r.voice._q == [] and r.history == [], "declined request answered locally")
    check(
        [SOLOIST, "ctl", "play"] not in fake.cmds,
        f"play ran with nothing loaded: {fake.cmds}",
    )
    fake = FakeSoloist()
    r = new_relay(fake)
    say_to(r, "play some music")
    check(r.started == [] and queued(r) == ["Playing."], f"{r.started} {queued(r)}")
    check([SOLOIST, "ctl", "play"] in fake.cmds, f"{fake.cmds}")


def test_soloist_failure_is_spoken():
    def failing(cmd, **kw):
        if cmd[2] == "status":
            return subprocess.CompletedProcess(cmd, 0, "  active device: yes\n", "")
        return subprocess.CompletedProcess(cmd, 10, "", "build expired")

    r = new_relay(failing)
    say_to(r, "pause the music")
    check(queued(r) == ["Spotify isn't responding."], f"{queued(r)}")


def test_test_mode_runs_nothing():
    fake = FakePlayerctl()
    r = new_relay(fake)
    subprocess.run, subprocess.Popen = forbidden, forbidden
    try:
        r.local.runner = forbidden
        say_to(r, "pause the music", test=True)
        say_to(r, "Play some songs from Spotify", test=True)
        say_to(r, "stop", test=True)
        say_to(r, "check the alerts", test=True)
    finally:
        subprocess.run, subprocess.Popen = REAL_RUN, REAL_POPEN
    check(r.started == [("check the alerts", True)], f"test mode starts: {r.started}")
    check(r.voice._q == [] and r.history == [], "test mode spoke or recorded history")
    check(
        r.voice._posts.empty() and not r.threads,
        "test mode posted or spawned a handler",
    )


def test_yes_no_has_priority():
    fake = FakePlayerctl()
    r = new_relay(fake)
    answers = []
    r.answer_approval = lambda rid, choice: answers.append((rid, choice))
    q = m.new_question("approval", "r7", "s7", "Restart it? Yes or no?")
    r.add_question(q)
    q["spoken_at"] = time.time() - 1  # its prompt has been said
    say_to(r, "stop")  # "stop" answers the open question as no, it does not stop speech
    check(answers == [("r7", "deny")], f"{answers}")
    check(
        fake.cmds == [] and r.voice._q == [], "yes/no answer also ran a local handler"
    )


def test_stop_speech():
    r = new_relay(FakePlayerctl())
    say_to(r, "never mind")
    check(not m.BARGE.exists() and r.voice._q == [], "stop while silent did something")
    m.SPEAKING.touch()
    say_to(r, "shut up")
    check(m.BARGE.exists(), "stop while speaking did not raise the barge flag")
    check(r.voice._q == [] and r.voice._posts.qsize() == 2, "stop should say nothing")
    check(r.history[-1][2] == "(stopped talking)", f"{r.history}")


def test_replies():
    r = new_relay(FakePlayerctl(volume="0.55"))
    local = r.local
    for hm, want in (
        ((14, 15), "It's 2:15."),
        ((14, 0), "It's 2 o'clock."),
        ((0, 5), "It's 12:05."),
    ):
        local.now = lambda hm=hm: datetime.datetime(
            2026, 10, 14, *hm, tzinfo=datetime.UTC
        )
        check(local.do_time(None) == want, f"time {hm}: {local.do_time(None)}")
    check(local.do_date(None) == "It's Wednesday, October 14.", local.do_date(None))
    check(local.do_set_volume(intents.match("volume 40")) == "Volume set to 40.", "set")
    check(
        ["playerctl", "-p", "spotify", "volume", "0.40"] in local.runner.cmds,
        "set cmd",
    )
    local.do_mute(None)
    local.do_unmute(None)
    check(
        local.runner.cmds[-1][-2:] == ["volume", "0.55"],
        f"unmute restored {local.runner.cmds[-1]}",
    )
    check(local.do_goodbye(intents.match("good night")) == "Sleep well.", "night")
    check(local.do_goodbye(intents.match("bye")) == "Talk soon.", "goodbye")


def test_volume_step_announces_the_target():
    for vol, up, down in (("0.55", 65, 45), ("0.95", 100, 85), ("0.05", 15, 0)):
        local = new_relay(FakePlayerctl(volume=vol)).local
        check(local.do_volume_up(None) == f"Volume set to {up}.", f"up from {vol}")
        check(local.do_volume_down(None) == f"Volume set to {down}.", f"down {vol}")
        reads = [c for c in local.runner.cmds if c[-1] == "volume"]
        check(len(reads) == 2, f"volume re-read after the step: {local.runner.cmds}")
        check(
            ["playerctl", "-p", "spotify", "volume", "0.1+"] in local.runner.cmds,
            "step command",
        )
    local = new_relay(FakePlayerctl(volume="loud")).local
    check(local.do_volume_up(None) == "Done.", "unreadable volume")


HEARD_RUNS = [  # a media command with a media word: runs for heard and armed
    "stop the song",
    "next song",
    "previous track",
    "louder",
    "volume down",
    "volume 40",
    "pause the music",
    "resume the music",
    "mute the music",
    "unmute the music",
    "what song is this",
]
HEARD_DROPPED = [  # no media word, or an intent heard sessions never run
    "pause",
    "next",
    "mute",
    "unmute",
    "resume",
    "turn it up",
    "what is playing",
    "stop",
    "stop playing",
    "play",
    "play some music",
    "thanks",
    "good night",
    "what time is it",
    "what is the date",
    "She was supposed to talk about the box",
]


def armed_relay():
    fake = FakePlayerctl()
    return new_relay(fake), fake


def test_heard_command_rule():
    for text in HEARD_RUNS:
        check(intents.heard_command(text) is not None, f"{text!r} should run")
    for text in HEARD_DROPPED:
        check(intents.heard_command(text) is None, f"{text!r} must be dropped")
    for name in ("time", "date", "play_music", "thanks", "goodbye", "stop_speech"):
        intent = intents.Intent(name, name, {}, "music")
        check(not intents.allowed(intent, "heard"), f"{name} allowed for heard")
        check(not intents.allowed(intent, "armed"), f"{name} allowed for armed")
        check(intents.allowed(intent, "wake"), f"{name} not allowed for wake")
    check(
        intents.allowed(intents.Intent("pause", "pause", {}, "pause"), "heard"),
        "pause not in the heard set",
    )
    for name in sorted(intents.HEARD_OK):  # every heard intent is a real row
        check(any(row[0] == name for row in intents.INTENTS), f"unknown intent {name}")


def test_friday_is_a_wake_word_at_the_start():
    for text, want in (
        ("Friday, pause the music", "pause"),
        ("Hey Friday, pause the music.", "pause"),
        ("Hi Friday what time is it", "time"),
        ("Okay Friday, next song", "next"),
        ("OK Friday, next song", "next"),
        ("Pause the music, Iris", "pause"),
        ("friday can you turn it up", "volume_up"),
        ("Hey Iris, Friday, mute", "mute"),
    ):
        got = intents.match(text)
        check(got is not None and got.name == want, f"{text!r}: want {want}, got {got}")
    check(intents.match("Friday") is None, "a bare name is not a command")
    check(intents.match("Friday, why is the music so loud") is None, "compound")
    # a trailing "Friday" is an everyday word, not a wake: it is not stripped, so the
    # sentence is no longer a whole-utterance command
    for text in (
        "Pause the music, Friday",
        "Pause the music on Friday",
        "Next song Friday",
        "What time is it Friday",
    ):
        check(intents.match(text) is None, f"{text!r} matched locally")
    check("friday" not in intents.TRAIL, "friday must not be a trailing wake word")
    check("friday" in intents.LEAD, "friday must be a leading wake word")


def test_follow_runs_local_commands_but_not_bare_play():
    r, _ = armed_relay()
    say_to(r, "pause the music", origin="follow")
    check(r.started == [] and queued(r) == ["Paused."], f"{r.started} {r.voice._q}")
    say_to(r, "Play.", origin="follow")
    check(r.started == [("Play.", False)], f"bare play on follow: {r.started}")


def test_origin_comes_from_the_session_file():
    check(m.session_origin(None) == "heard", "missing origin must be the least trusted")
    check(m.session_origin(None, test=True) == "wake", "test file without origin")
    for o in m.ORIGINS:
        check(m.session_origin(o) == o, f"origin {o}")
        check(m.session_origin(o, test=True) == o, f"test file, origin {o}")
    for weird in ("weird", "", "WAKE", 5):
        check(m.session_origin(weird) == "heard", f"{weird!r}: not the most restricted")
        check(m.session_origin(weird, test=True) == "heard", f"test {weird!r}")
    r, _ = armed_relay()
    notes = m.NOTES = m.SPOOL.parent / "notes"
    notes.mkdir(exist_ok=True)
    sessions = (  # (extra json fields, text)
        ({}, "what time is it"),  # no origin: heard, which may not ask the time
        ({"origin": None}, "what time is it"),  # null: the same
        ({"origin": "wake"}, "mute"),
        ({"origin": "armed"}, "unmute"),  # no media word: dropped
        ({"origin": "heard"}, "unmute the music"),
        ({"origin": "weird"}, "Next"),  # unknown counts as heard: dropped
    )
    for i, (extra, text) in enumerate(sessions):
        job = m.SPOOL / f"{i}.json"
        job.write_text(json.dumps({"text": text, "audio": f"{i}.wav", **extra}))
        (m.SPOOL / f"{i}.wav").write_bytes(b"RIFF")
        r.take_job(job)
        for t in r.threads:
            t.join(5)
    check(r.started == [], f"a no-wake session reached Hermes: {r.started}")
    check(
        queued(r) == ["Muted.", "Unmuted."],
        f"origin lost in take_job: {queued(r)}",
    )
    kept = sorted(f.name for f in notes.iterdir())
    check(kept == ["2.json", "2.wav", "4.json", "4.wav"], f"{kept}")
    # a test file written by a person may leave the origin out: that is a wake session
    job = m.SPOOL / "6.json"
    job.write_text(
        json.dumps({"text": "check the alerts", "audio": "6.wav", "test": 1})
    )
    r.take_job(job)
    check(r.started == [("check the alerts", True)], f"test file: {r.started}")


def local_replies():
    """Every string a local handler can speak, from the real handlers and tables."""
    replies = set(m.THANKS_REPLIES) | {m.LOST_REPLY, "Done."}
    for exc in (OSError(), FileNotFoundError(), m.PlayerError(), m.SoloistError()):
        replies.add(m.failure_reply(exc))
    replies.add(m.failure_reply(subprocess.TimeoutExpired("x", 1)))
    for title, status in (("", "Playing"), ("Song", "Playing"), ("Song", "Paused")):
        local = new_relay(FakePlayerctl(title=title, status=status)).local
        replies.add(local.do_now_playing(None))
    for now in (SOLOIST_NOW, SOLOIST_NOW.replace("playing |", "paused |"), ""):
        replies.add(soloist_local(now=now)[1].do_now_playing(None))
    local = new_relay(FakePlayerctl()).local
    for name in ("pause", "play", "resume", "next", "previous", "mute", "unmute"):
        replies.add(getattr(local, "do_" + name)(None))
    for vol in ("0.00", "0.55", "1.00"):
        local = new_relay(FakePlayerctl(volume=vol)).local
        replies |= {local.do_volume_up(None), local.do_volume_down(None)}
    for text in ("volume 0", "volume 40", "volume 100"):
        replies.add(local.do_set_volume(intents.match(text)))
    local.now = lambda: datetime.datetime(2026, 10, 14, 9, 5, tzinfo=datetime.UTC)
    replies |= {local.do_time(None), local.do_date(None)}
    for text in ("bye", "good night"):
        replies.add(local.do_goodbye(intents.match(text)))
    return replies


def clip_phrases():
    """The ack and working clip texts in phrases/ack.txt and phrases/working.txt."""
    phrases = pathlib.Path(__file__).resolve().parent.parent / "phrases"
    out = set()
    for name in ("ack.txt", "working.txt"):
        lines = (
            line.rstrip("\r") for line in (phrases / name).read_text().splitlines()
        )
        out |= {line for line in lines if line.strip()}
    return out


def test_iris_does_not_trigger_herself():
    clips = clip_phrases()
    check(len(clips) > 10, f"clip phrases not found in phrases/: {clips}")
    for phrase in sorted(local_replies() | clips):
        for origin in m.ORIGINS:
            got = intents.match(phrase, origin)
            check(got is None, f"her own words {phrase!r} match {got}")
        got = intents.heard_command(phrase)
        check(got is None, f"her own words {phrase!r} match as heard: {got}")


def test_env():
    env = m.local_env()
    check(
        env["DBUS_SESSION_BUS_ADDRESS"].startswith("unix:path=/run/user/"),
        "dbus address",
    )
    check("DISPLAY" in env, "display")


sandbox()
test_matching()
test_local_reply_skips_hermes()
test_unmatched_goes_to_hermes()
test_local_reply_not_held_behind_a_run()
test_play_declines_to_hermes()
test_generic_play_only_on_spotify()
test_player_choice()
test_soloist_chosen_when_active()
test_playerctl_when_soloist_missing_or_down()
test_soloist_commands_build_the_argv()
test_soloist_binary_from_env()
test_soloist_now_playing()
test_soloist_volume_steps()
test_soloist_play_declines_when_nothing_loaded()
test_soloist_failure_is_spoken()
test_test_mode_runs_nothing()
test_yes_no_has_priority()
test_stop_speech()
test_replies()
test_volume_step_announces_the_target()
test_bare_play_needs_a_wake_phrase()
test_heard_command_rule()
test_friday_is_a_wake_word_at_the_start()
test_follow_runs_local_commands_but_not_bare_play()
test_origin_comes_from_the_session_file()
test_iris_does_not_trigger_herself()
test_env()
n = sum(len(v) for v in POSITIVE.values()) + len(NEGATIVE)
print(f"ok: {n} phrases and the relay fast path")

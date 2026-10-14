"""Run: python3 -I python/voice-relay/test_intents.py (from the repo root).

Checks the local fast path: iris_intents.match (pure matching) and how the relay uses it.
A matched command never starts a Hermes run, a handler that cannot do it hands the request
to Hermes, and a test session never runs a handler. Everything is stubbed: playerctl is a
fake runner, and subprocess.run / Popen raise if anything real is reached.
"""

import datetime
import importlib.util
import json
import pathlib
import re
import subprocess
import tempfile
import threading
import time


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).with_name(name + ".py")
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
    for origin in ("follow", "armed"):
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
        players=("spotifyd.instance42",),
        title="Song",
        volume="0.5",
        status="Playing",
    ):
        self.players, self.title, self.volume = list(players), title, volume
        self.status = status
        self.cmds = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(cmd)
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


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-intents-test-"))
    m.SPOOL = tmp / "spool"
    m.SPOOL.mkdir()
    m.ARM, m.SPEAKING, m.BARGE = (m.SPOOL / n for n in (".arm", ".speaking", ".barge"))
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
    r.start_run = lambda text, session=None, test=False: r.started.append((text, test))
    return r


def say_to(r, text, test=False, origin="wake"):
    r.on_session(text, pathlib.Path("/nonexistent.wav"), test=test, origin=origin)
    for t in r.threads:
        t.join(5)


def queued(r):
    return [text for _, text in r.voice._q]


def test_local_reply_skips_hermes():
    fake = FakePlayerctl()
    r = new_relay(fake)
    say_to(r, "Iris, pause the music.")
    check(r.started == [], f"matched intent started a run: {r.started}")
    check(
        ["playerctl", "-p", "spotifyd.instance42", "pause"] in fake.cmds,
        f"cmds {fake.cmds}",
    )
    check(r.voice._q == [(0, "Paused.")], f"spoken {r.voice._q}")
    posts = [r.voice._posts.get_nowait()[0] for _ in range(2)]
    check(posts == ["You: Iris, pause the music.", "Iris: Paused."], f"posts {posts}")
    check(
        [h["content"] for h in r.history] == ["Iris, pause the music.", "Paused."],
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
    r.local.finish("pause", "Paused.")  # the real path: Local.finish picks the seq
    check(
        r.voice._next_item() == (0, "Paused."),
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
    check(
        r.started == [] and r.voice._q == [(0, "Playing.")], f"{r.started} {r.voice._q}"
    )
    check(
        ["playerctl", "-p", "spotifyd.instance42", "play"] in fake.cmds, f"{fake.cmds}"
    )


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
    fake = FakePlayerctl(players=("firefox.instance1", "spotify", "spotifyd.i9"))
    _, chosen = new_relay(fake).local.players()
    check(chosen == "spotifyd.i9", f"spotifyd not preferred: {chosen}")
    fake = FakePlayerctl(players=("firefox.instance1", "spotify"))
    check(new_relay(fake).local.players()[1] == "spotify", "spotify not preferred")
    fake = FakePlayerctl(players=("firefox.instance1",))
    check(new_relay(fake).local.players()[1] is None, "default player not used")
    r = new_relay(FakePlayerctl(players=()))
    say_to(r, "pause")
    check(queued(r) == ["No music player is running."], f"{queued(r)}")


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
    r.yesno = m.new_question("approval", "r7", "s7")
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
    check(r.history[-1]["content"] == "(stopped talking)", f"{r.history}")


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
        ["playerctl", "-p", "spotifyd.instance42", "volume", "0.40"]
        in local.runner.cmds,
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
            ["playerctl", "-p", "spotifyd.instance42", "volume", "0.1+"]
            in local.runner.cmds,
            "step command",
        )
    local = new_relay(FakePlayerctl(volume="loud")).local
    check(local.do_volume_up(None) == "Done.", "unreadable volume")


ARMED_LOCAL = [  # side-effect-free: still answered locally for an armed session
    "What time is it?",
    "What's the date?",
    "What's playing?",
]
ARMED_TO_HERMES = [  # everything with a side effect or a reply of its own
    "pause the music",
    "stop the music",
    "next song",
    "go back a song",
    "resume",
    "play some music",
    "volume up",
    "volume 40",
    "mute",
    "unmute",
    "thanks",
    "good night",
]


def armed_relay():
    fake = FakePlayerctl()
    return new_relay(fake), fake


def test_armed_runs_only_read_only_intents():
    for text in ARMED_TO_HERMES:
        r, fake = armed_relay()
        say_to(r, text, origin="armed")
        check(
            r.started == [(text, False)],
            f"armed {text!r} not sent to Hermes: {r.started}",
        )
        check(fake.cmds == [] and r.voice._q == [], f"armed {text!r} ran locally")
        r, fake = armed_relay()  # the same phrase from a wake session stays local
        say_to(r, text, origin="wake")
        check(r.started == [], f"wake {text!r} should be local: {r.started}")
    for text in ARMED_LOCAL:
        r = new_relay(FakePlayerctl(title="Spotify Song"))
        say_to(r, text, origin="armed")
        check(r.started == [], f"armed {text!r} should stay local: {r.started}")
        check(len(r.voice._q) == 1, f"armed {text!r} not answered: {r.voice._q}")


def test_armed_stop_speech_still_works():
    r, _ = armed_relay()
    m.SPEAKING.touch()
    try:
        say_to(r, "be quiet", origin="armed")
        check(m.BARGE.exists() and r.started == [], "armed stop did not cut speech")
    finally:
        m.SPEAKING.unlink(missing_ok=True)
        m.BARGE.unlink(missing_ok=True)


def test_follow_runs_local_commands_but_not_bare_play():
    r, _ = armed_relay()
    say_to(r, "pause the music", origin="follow")
    check(
        r.started == [] and r.voice._q == [(0, "Paused.")], f"{r.started} {r.voice._q}"
    )
    say_to(r, "Play.", origin="follow")
    check(r.started == [("Play.", False)], f"bare play on follow: {r.started}")


def test_origin_comes_from_the_session_file():
    check(m.session_origin(None) == "wake", "missing origin is wake")
    for o in m.ORIGINS:
        check(m.session_origin(o) == o, f"origin {o}")
    check(m.session_origin("weird") == "armed", "unknown origin is the most restricted")
    r, _ = armed_relay()
    notes = m.NOTES = m.SPOOL.parent / "notes"
    notes.mkdir(exist_ok=True)
    for i, (extra, text) in enumerate(
        (({}, "pause"), ({"origin": "wake"}, "mute"), ({"origin": "armed"}, "unmute"))
    ):
        job = m.SPOOL / f"{i}.json"
        job.write_text(json.dumps({"text": text, "audio": f"{i}.wav", **extra}))
        r.take_job(job)
        for t in r.threads:
            t.join(5)
    check(r.started == [("unmute", False)], f"origin lost in take_job: {r.started}")
    check(queued(r) == ["Paused.", "Muted."], f"{queued(r)}")


def local_replies():
    """Every string a local handler can speak, from the real handlers and tables."""
    replies = set(m.THANKS_REPLIES) | {m.LOST_REPLY, "Done."}
    for exc in (OSError(), FileNotFoundError(), m.PlayerError()):
        replies.add(m.failure_reply(exc))
    replies.add(m.failure_reply(subprocess.TimeoutExpired("x", 1)))
    for title, status in (("", "Playing"), ("Song", "Playing"), ("Song", "Paused")):
        local = new_relay(FakePlayerctl(title=title, status=status)).local
        replies.add(local.do_now_playing(None))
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
    """The ack and working clip texts listed in deploy/voice/make-clips.sh."""
    script = pathlib.Path(__file__).resolve().parents[2] / "deploy/voice/make-clips.sh"
    out = set()
    for line in script.read_text().splitlines():
        if re.match(r"(ack|working)_texts=\(", line):
            out |= set(re.findall(r'"([^"]*)"', line))
    return out


def test_iris_does_not_trigger_herself():
    clips = clip_phrases()
    check(len(clips) > 10, f"clip phrases not found in make-clips.sh: {clips}")
    for phrase in sorted(local_replies() | clips):
        for origin in m.ORIGINS:
            got = intents.match(phrase, origin)
            check(got is None, f"her own words {phrase!r} match {got}")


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
test_test_mode_runs_nothing()
test_yes_no_has_priority()
test_stop_speech()
test_replies()
test_volume_step_announces_the_target()
test_bare_play_needs_a_wake_phrase()
test_armed_runs_only_read_only_intents()
test_armed_stop_speech_still_works()
test_follow_runs_local_commands_but_not_bare_play()
test_origin_comes_from_the_session_file()
test_iris_does_not_trigger_herself()
test_env()
n = sum(len(v) for v in POSITIVE.values()) + len(NEGATIVE)
print(f"ok: {n} phrases and the relay fast path")

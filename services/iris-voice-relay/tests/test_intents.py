"""Run: python3 -I services/iris-voice-relay/tests/test_intents.py (from the repo root).

Checks the local fast path: iris_intents.match (pure matching) and how the relay uses it.
A matched command never starts a Hermes run, a handler that cannot do it hands the request
to Hermes, and a test session never runs a handler. Everything is stubbed: playerctl is a
fake runner (and a fake `soloist ctl`), and subprocess.run / Popen raise if anything real is reached.
"""

import ast
import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time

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

# The phrase tables are data shared with the Rust crate (libs/iris-intents, which reads the same
# file): see "about" in the file for the layout.
FIXTURE = (
    pathlib.Path(__file__).resolve().parents[3]
    / "libs"
    / "iris-intents"
    / "tests"
    / "fixtures"
    / "cases.json"
)
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))


def case_rows(*groups):
    """The fixture's `cases` rows of these groups."""
    return [r for r in CASES["cases"] if r["group"] in groups]


def case_texts(*groups):
    """The texts of those rows, each once, in order."""
    return list(dict.fromkeys(r["text"] for r in case_rows(*groups)))


def run_case(row):
    """What match() answers for one fixture row."""
    playing = (lambda: True) if row.get("playing") else None
    return intents.match(row["text"], row.get("origin", "wake"), playing)


def run_context(row):
    """What context_match() answers for one row of the fixture's `context` list."""
    return intents.context_match(
        row["text"],
        row.get("origin", "wake"),
        row["subject"],
        row.get("lamp_party", False),
        row.get("last_step"),
    )


# The heard rows that need no music (a `playing` row is a bent phrase, see
# test_heard_command_tests_the_media_word_on_what_was_said).
HEARD_RUNS = [r["text"] for r in CASES["heard"] if r["runs"] and not r.get("playing")]
HEARD_DROPPED = [
    r["text"] for r in CASES["heard"] if not r["runs"] and not r.get("playing")
]


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def test_matching():
    for row in CASES["cases"]:
        got = run_case(row)
        want = row["want"]
        seen = None if got is None else {"name": got.name, "args": got.args}
        check(seen == want, f"{row}: want {want}, got {seen}")
    check(intents.match("volume 40%").args == {"n": "40"}, "volume % arg")
    got = intents.match("Iris, play Yellow by Coldplay on Spotify, please.")
    check(got.args == {"q": "yellow by coldplay"}, f"name arg: {got}")
    check(intents.match("play the next song").name == "next", "play the next song")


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
        if cmd[0].endswith(
            "iris-lamp"
        ):  # the lamp answers; its replies are tested apart
            return subprocess.CompletedProcess(cmd, 0, "", "")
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


TRACK_LINE = '{"uri": "spotify:track:4cOdK2wGLETKBW3PvgPWqT", "name": "Love Story", "artist": "Taylor Swift"}'


class FakeSearch:
    """Wraps a player fake: a run of the track search helper answers `answer` (stdout,
    exit code) and is recorded in `searches` as (query, timeout); every other command
    goes to the wrapped fake."""

    def __init__(self, inner, answer=(TRACK_LINE, 0)):
        self.inner, self.answer, self.searches = inner, answer, []

    def __call__(self, cmd, **kwargs):
        if cmd[1:2] == ["-I"] and cmd[2].endswith("iris_spotify_search.py"):
            self.searches.append((" ".join(cmd[3:]), kwargs.get("timeout")))
            out, code = self.answer
            return subprocess.CompletedProcess(
                cmd, code, out, "no login" if code else ""
            )
        return self.inner(cmd, **kwargs)

    @property
    def cmds(self):
        return self.inner.cmds


def sandbox():
    os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-intents-test-"))
    m.SPOOL = tmp / "spool"
    m.SPOOL.mkdir()
    m.ARM, m.SPEAKING, m.BARGE, m.MIC_SILENT, m.FOLLOW, m.DUCK, m.PENDING = (
        m.SPOOL / n
        for n in (
            ".arm",
            ".speaking",
            ".barge",
            ".mic-silent",
            ".follow",
            ".duck",
            ".pending",
        )
    )
    os.environ["IRIS_BG_DIR"] = str(tmp / "background")  # never the real one
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")  # never a real synthesiser
    return tmp


def new_relay(fake):
    """A relay whose local handlers use `fake` and whose threads can be joined."""
    r = m.Relay()
    r.voiceprint = m.VoiceprintGate(
        lambda wav: 0.5
    )  # his voice, whatever the recording
    r.local.runner = fake
    r.threads = []
    r.local.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn)),
        r.threads[-1].start(),
    )
    r.started = []

    def start_run(req, session=None, test=False, fast=True):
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
    check(queued(r) == [], f"a music command was spoken: {r.voice._q}")
    posts = [r.voice._posts.get_nowait()[0] for _ in range(2)]
    check(posts == ["You: Iris, pause the music.", "Iris: Paused."], f"posts {posts}")
    check(
        [h["content"] for h in r.recent_history()]
        == ["Iris, pause the music.", "Paused."],
        f"history {r.history}",
    )


def test_a_failed_music_command_is_spoken():
    r = new_relay(FakePlayerctl(players=()))  # no player: pause raises PlayerError
    say_to(r, "Iris, pause the music.")
    check(len(queued(r)) == 1, f"the failure was not spoken: {queued(r)}")
    check(queued(r)[0] not in ("Paused.", ""), f"{queued(r)}")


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
    check(r.started == [] and queued(r) == [], f"{r.started} {r.voice._q}")
    check(r.history[-1][2] == "Playing.", f"{r.history}")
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
    check(queued(r) == [] and r.history[-1][2] == "Playing.", f"{queued(r)}")
    r = new_relay(FakePlayerctl(players=("spotify",)))
    say_to(r, "play music")
    check(r.started == [] and queued(r) == [], f"{r.started} {queued(r)}")
    check(r.history[-1][2] == "Playing.", f"{r.history}")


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
    check(queued(r) == [] and r.history[-1][2] == "Paused.", f"{queued(r)}")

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
    """Nothing loaded on the active Soloist: no bare resume; the daylist starts instead."""
    fake = FakeSoloist(now="")
    r = new_relay(fake)
    say_to(r, "play some music")
    check(r.started == [], f"went to Hermes: {r.started}")
    check(r.history[-1][2] == "Playing your daylist.", f"{r.history}")
    check(
        [SOLOIST, "ctl", "play"] not in fake.cmds
        and [SOLOIST, "ctl", "play", m.DAYLIST_URI] in fake.cmds,
        f"a bare play ran, or no daylist: {fake.cmds}",
    )
    fake = FakeSoloist()
    r = new_relay(fake)
    say_to(r, "play some music")
    check(r.started == [] and queued(r) == [], f"{r.started} {queued(r)}")
    check(r.history[-1][2] == "Playing.", f"{r.history}")
    check([SOLOIST, "ctl", "play"] in fake.cmds, f"{fake.cmds}")


def test_soloist_takes_over_when_another_device_is_active():
    """Soloist has a track loaded but is not the active device: "play songs" makes it the
    active device and resumes the track, in that order, and is answered locally."""
    for words in ("play some songs", "resume"):
        fake = FakeSoloist(active="no")
        r = new_relay(fake)
        say_to(r, words)
        check(r.started == [] and queued(r) == [], f"{words}: {r.started} {queued(r)}")
        check(r.history[-1][2] == "Playing.", f"{words}: {r.history}")
        played = [
            c[2:] for c in fake.soloist_cmds() if c[2] in ("activate", "volume", "play")
        ]
        check(
            played == [["activate"], ["volume", "50"], ["play"]],
            f"{words}: activate, keep the volume, then play: {fake.cmds}",
        )
    # nothing loaded and not active: the daylist starts on Soloist, nothing to Hermes
    fake = FakeSoloist(active="no", now="")
    r = new_relay(fake)
    say_to(r, "play some songs")
    check(r.started == [] and queued(r) == [], f"daylist: {r.started} {queued(r)}")
    check(r.history[-1][2] == "Playing your daylist.", f"{r.history}")
    started = [c[2:] for c in fake.soloist_cmds() if c[2] in ("activate", "play")]
    check(
        started == [["activate"], ["play", m.DAYLIST_URI]],
        f"activate, then the daylist: {fake.cmds}",
    )
    # the setting empty: Hermes, and Soloist is left alone
    saved = {"IRIS_DAYLIST_URI": os.environ.get("IRIS_DAYLIST_URI")}
    os.environ["IRIS_DAYLIST_URI"] = ""
    try:
        fake = FakeSoloist(active="no", now="")
        r = new_relay(fake)
        say_to(r, "play some songs")
    finally:
        restore_env(saved)
    check(r.started == [("play some songs", False)], f"daylist off: {r.started}")
    check(
        not any(c[2] in ("activate", "play") for c in fake.soloist_cmds()),
        f"Soloist driven with the daylist off: {fake.cmds}",
    )
    # daemon missing: Hermes, no crash
    r = new_relay(FakeSoloist(missing=True))
    say_to(r, "play some songs")
    check(r.started == [("play some songs", False)], f"missing: {r.started}")


ARTIST_LINE = '{"uri": "spotify:artist:4kI8Ie27vjvonwaB2ePh8T", "name": "Portugal. The Man", "artist": "Portugal. The Man"}'


def test_play_artist_plays_the_artist_on_soloist():
    """ "Play songs by <name>" searches for an artist (--artist) and plays its URI on
    Soloist, taking over when another device is active; Hermes's job when nothing matched."""
    saved = {"HERMES_PYTHON": os.environ.get("HERMES_PYTHON")}
    os.environ["HERMES_PYTHON"] = sys.executable
    try:
        for active in ("yes", "no"):
            fake = FakeSearch(FakeSoloist(active=active), (ARTIST_LINE, 0))
            r = new_relay(fake)
            say_to(r, "Iris, play some songs by Portugal the Man.")
            check(r.started == [], f"{active}: went to Hermes: {r.started}")
            check(
                fake.searches == [("--artist portugal the man", m.SEARCH_CMD_S)],
                f"{active}: {fake.searches}",
            )
            want = [SOLOIST, "ctl", "play", "spotify:artist:4kI8Ie27vjvonwaB2ePh8T"]
            check(want in fake.cmds, f"{active}: artist not played: {fake.cmds}")
            took_over = [SOLOIST, "ctl", "activate"] in fake.cmds
            check(took_over == (active == "no"), f"{active}: activate: {fake.cmds}")
            check(r.history[-1][2] == "Playing Portugal. The Man.", f"{r.history}")
            check(queued(r) == [], f"a working play was spoken: {queued(r)}")
        fake = FakeSearch(FakeSoloist(), ("{}", 0))
        r = new_relay(fake)
        say_to(r, "play songs by nobody at all")
        check(r.started == [("play songs by nobody at all", False)], f"{r.started}")
    finally:
        restore_env(saved)


# Invented playlist names (one acronym): never a real list.
PLAYLISTS = [
    {"name": n, "uri": f"spotify:playlist:{i:02d}"}
    for i, n in enumerate(
        [
            "Calm soothing",
            "ABC",
            "Chill Hindi",
            "Hindi",
            "Only for Deep Focus",
            "Deep Focus  - music for studying, concentration & work",
            "Just ORBIT",
            "orbit songs to scream to",
            "Gym Workout Devotional",
            "Road Trip Anthems",
            "Late Night Drive",
            "Morning Run",
            "Covers",
            "Moody",
            "4",
            "3",
            "Waay tooo backkk.....",
        ]
    )
]


def playlist_named(query):
    found = intents.match_playlist(query, PLAYLISTS)
    return found["name"] if found else None


def test_match_playlist_on_a_fixture_list():
    """The matcher on made-up names: a spelling or a sound close to the name (an acronym said
    as letters, as the recogniser wrote it, or as a number), the query inside a longer name,
    and no match when nothing is close or two names are as close."""
    for query, want in (
        ("abc", "ABC"),
        ("a b c", "ABC"),
        ("ay bee see", "ABC"),
        ("abs", "ABC"),
        ("chill hindi", "Chill Hindi"),
        ("hindi", "Hindi"),
        ("deep focus", "Only for Deep Focus"),
        ("orbit", "Just ORBIT"),
        ("orbit songs to scream to", "orbit songs to scream to"),
        ("road trip anthems", "Road Trip Anthems"),
        ("roadtrip anthems", "Road Trip Anthems"),
        ("late night drive", "Late Night Drive"),
        ("late night drives", "Late Night Drive"),
        ("four", "4"),
        ("3", "3"),
        ("three", "3"),
        ("WAY TOO BACK", "Waay tooo backkk....."),
    ):
        check(playlist_named(query) == want, f"{query!r}: {playlist_named(query)!r}")
    for query in (
        "party mix",  # nothing is near it
        "workout morning",  # two names hold one of the words
        "a",  # one character: only an exact name
        "5",
        "",
        "the",
    ):
        check(playlist_named(query) is None, f"{query!r}: {playlist_named(query)!r}")
    # the score and the margin are what the spec says: accepted at 0.70 and a lead of 0.05
    check(intents.PLAYLIST_ACCEPT == 0.70 and intents.PLAYLIST_MARGIN == 0.05, "spec")
    check(intents.playlist_score("abc", "ABC") == 1.0, "an exact name is 1.0")
    check(
        intents.playlist_score("deep focus", "Only for Deep Focus") >= 0.9,
        "the query as whole words inside a name scores at least 0.9",
    )
    check(
        intents.plain_name("Mo\u00f6d \U0001f600 Mix!") == "mood mix",
        "emoji and accents",
    )
    check(intents.plain_name("Four to ten") == "4 to 10", "number words become digits")
    # a name that sounds alike but is another name is not taken when two are as near
    two = [{"name": "Chill Mix", "uri": "a"}, {"name": "Chill Mixes", "uri": "b"}]
    check(intents.match_playlist("chill mixs", two) is None, "two names as close")
    # the same name twice (two playlists of one name) is one choice
    dup = [{"name": "ABC", "uri": "a"}, {"name": "abc", "uri": "b"}]
    check(intents.match_playlist("abc", dup)["uri"] == "a", "the first of a name")


def test_a_number_in_a_name_must_be_the_number_said():
    """Digits are part of a name: "daily mix three" is not "Daily Mix 1", and a name with a
    number is never taken for the same name without or with another one."""
    lists = [
        {"name": n, "uri": f"u{i}"}
        for i, n in enumerate(
            ["Daily Mix 1", "Daily Mix 2", "Chill", "Chill 2", "Top 50", "Party 2025"]
        )
    ]
    for query, want in (
        ("daily mix three", None),  # no such mix: not Daily Mix 1
        ("daily mix two", "Daily Mix 2"),
        ("daily mix 1", "Daily Mix 1"),
        ("chill 3", None),
        ("chill 2", "Chill 2"),
        ("top ten", None),
        (
            "top fifty",
            None,
        ),  # only the words to twenty are numbers: "fifty" stays a word
        ("top 50", "Top 50"),
        ("party 2019", None),
        ("party 2025", "Party 2025"),
    ):
        got = intents.match_playlist(query, lists)
        check((got or {}).get("name") == want, f"{query!r}: {got}")
    check(intents.playlist_score("chill 3", "Chill 2") == 0.0, "other digits score 0")
    check(intents.playlist_score("chill", "Chill 2") == 0.0, "no digits against digits")
    check(intents.playlist_score("chill 2", "Chill") == 0.0, "digits against none")
    # an acronym name keeps its spoken forms when the digits agree
    check(
        intents.match_playlist("a b c 2", [{"name": "ABC 2", "uri": "x"}]) is not None,
        "ABC 2 said as letters",
    )


def test_an_exact_name_wins_outright():
    """A name said exactly is taken without a lead over the next name, unless two lists have
    that exact name."""
    for query, names, want in (
        ("chill", ["Chill", "Chill 2"], "Chill"),
        ("workout", ["Workout Mix", "Workout"], "Workout"),
        ("top five", ["Top 5", "Top 50"], "Top 5"),
        ("daily mix one", ["Daily Mix 1", "Daily Mix 2"], "Daily Mix 1"),
        ("chill 2", ["Chill", "Chill 2"], "Chill 2"),
    ):
        lists = [{"name": n, "uri": f"u{i}"} for i, n in enumerate(names)]
        got = intents.match_playlist(query, lists)
        check((got or {}).get("name") == want, f"{query!r} in {names}: {got}")
    # two lists of the exact name are the same name to the voice: the first, as before
    two = [{"name": "Chill", "uri": "a"}, {"name": "chill", "uri": "b"}]
    check(intents.match_playlist("chill", two)["uri"] == "a", "the first of two")
    # and an exact name does not need to clear the margin that a near name does
    close = [{"name": "Chill Mix", "uri": "a"}, {"name": "Chill Mixes", "uri": "b"}]
    check(
        intents.match_playlist("chill mixs", close) is None,
        "near names still need a lead",
    )


def test_a_one_character_name_is_said_exactly():
    """ "I" and "U" are playlists too, but "eye" and "you" are no way to ask for them."""
    lists = [
        {"name": "I", "uri": "a"},
        {"name": "U", "uri": "b"},
        {"name": "Rain", "uri": "c"},
    ]
    for query in ("eye", "you", "why", "ay"):
        got = intents.match_playlist(query, lists)
        check(got is None, f"{query!r}: {got}")
    check(intents.match_playlist("i", lists)["uri"] == "a", "the exact name")
    check(intents.match_playlist("u", lists)["uri"] == "b", "the exact name")
    for query in ("eye", "you"):
        for p in lists[:2]:
            check(intents.playlist_score(query, p["name"]) == 0.0, f"{query} {p}")


def test_a_place_in_the_queue_is_not_a_playlist_name():
    """A misheard verb is one word that is not a transport word or a no, and "next", "last"
    and the like name no playlist ("switch to the next playlist" is the player's)."""
    for text in (
        "stop from the playlist abc",
        "pause from the playlist abc",
        "skip from the playlist abc",
        "next from the playlist abc",
        "not from the playlist abc",
        "don't from the playlist abc",
        "no from the playlist abc",
        "switch to the next playlist",
        "switch to the previous playlist",
        "play the next playlist",
        "play the last playlist",
        "play another playlist",
        "put on the next playlist",
        "play from the playlist next",
        "play the playlist another",
        "play the playlist the next",
        "play from the playlist previous",
    ):
        got = intents.match(text, "wake")
        check(got is None or got.name != "play_playlist", f"{text!r}: {got}")
    for text, q in (
        ("leave from the playlist abc", "abc"),
        ("play the playlist next level", "next level"),
        ("play my last night playlist", "last night"),
    ):
        got = intents.match(text, "wake")
        check(got is not None and got.name == "play_playlist", f"{text!r}: {got}")
        check(got.args["q"] == q, f"{text!r}: {got.args}")


def test_play_list_is_one_word_after_the_same_words_everywhere():
    """The relay joins "play list" into "playlist" after the, my, a, from, this and that, and
    the heard rule uses exactly that: "from play list abc" is a playlist request in both."""
    for before in ("the", "my", "a", "from", "this", "that"):
        got = intents.normalize(f"{before} play list abc")
        check(got == f"{before} playlist abc", f"{before}: {got!r}")
    check(intents.normalize("of play list abc") == "of play list abc", "other words")
    check(intents.normalize("play list abc") == "play list abc", "nothing before it")
    got = intents.heard_command("from play list abc", None, lambda: True)
    check(got is not None and got.name == "play_playlist", f"heard: {got}")
    got = intents.match("Iris, play from play list abc", "wake")
    check(got is not None and got.args["q"] == "abc", f"wake: {got}")
    check(
        intents.heard_command("of play list abc", None, lambda: True) is None,
        "a play list after other words is no playlist request",
    )


class FakePlaylists:
    """Wraps a player fake: the search helper's --playlists run answers `playlists` (a list,
    or None for a failure) and is counted in `fetches`; other commands go on to `inner`."""

    def __init__(self, inner, playlists=PLAYLISTS):
        self.inner, self.playlists, self.fetches = inner, playlists, 0

    def __call__(self, cmd, **kwargs):
        if cmd[1:2] == ["-I"] and cmd[2].endswith("iris_spotify_search.py"):
            check(cmd[3:] == ["--playlists"], f"{cmd}")
            self.fetches += 1
            if self.playlists is None:
                return subprocess.CompletedProcess(cmd, 1, "", "no login")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.playlists), "")
        return self.inner(cmd, **kwargs)

    @property
    def cmds(self):
        return self.inner.cmds


def with_playlist_env(fn):
    saved = {k: os.environ.get(k) for k in ("HERMES_PYTHON", "IRIS_PLAYLIST_CACHE_S")}
    os.environ["HERMES_PYTHON"] = sys.executable
    try:
        fn()
    finally:
        restore_env(saved)


def test_play_playlist_plays_one_of_his_playlists_on_soloist():
    """ "Play the playlist X" resolves X against his list (fetched once and cached, refetched
    for a miss at most once a minute), starts its URI on Soloist, and says nothing; no match,
    no list or a Soloist that fails is Hermes's."""

    def run():
        fake = FakePlaylists(FakeSoloist(active="no"))
        r = new_relay(fake)
        say_to(r, "Iris, play from the play list a b c.")
        check(r.started == [], f"went to Hermes: {r.started}")
        want = [SOLOIST, "ctl", "play", "spotify:playlist:01"]
        check(want in fake.cmds, f"playlist not played: {fake.cmds}")
        check([SOLOIST, "ctl", "activate"] in fake.cmds, "Soloist did not take over")
        check(r.history[-1][2] == "Playing ABC.", f"{r.history}")
        check(queued(r) == [], f"a working play was spoken: {queued(r)}")
        say_to(r, "play my chill hindi playlist")
        check(fake.fetches == 1, f"the list was not cached: {fake.fetches}")
        check(
            [SOLOIST, "ctl", "play", "spotify:playlist:02"] in fake.cmds,
            f"{fake.cmds}",
        )
        # a miss refetches, but not twice within a minute
        say_to(r, "play the playlist zzzz qqqq")
        check(fake.fetches == 2, f"a miss did not refetch: {fake.fetches}")
        check(r.started == [("play the playlist zzzz qqqq", False)], f"{r.started}")
        say_to(r, "play the playlist xxxx wwww")
        check(fake.fetches == 2, f"refetched within a minute: {fake.fetches}")
        # a list older than IRIS_PLAYLIST_CACHE_S is fetched again
        os.environ["IRIS_PLAYLIST_CACHE_S"] = "5"
        r.local.playlists_at -= 10
        say_to(r, "play the playlist abc")
        check(fake.fetches == 3, f"an old list was kept: {fake.fetches}")
        # no list at all, a failing Soloist: Hermes's
        broken = FakePlaylists(FakeSoloist(), None)
        r = new_relay(broken)
        say_to(r, "play the playlist abc")
        check(r.started == [("play the playlist abc", False)], f"{r.started}")
        check(broken.fetches == 1, "one try")
        say_to(r, "play the playlist abc")
        check(broken.fetches == 1, "a broken helper is not run for every command")
        down = FakePlaylists(FakeSoloist(missing=True))
        r = new_relay(down)
        say_to(r, "play the playlist abc")
        check(r.started == [("play the playlist abc", False)], f"{r.started}")

    with_playlist_env(run)


def test_a_heard_playlist_needs_a_music_context():
    """Without a wake phrase a playlist request runs only inside a music context: a wake or
    follow session ran a music command within IRIS_MUSIC_CONTEXT_S, or the player is playing
    now. Outside it the session is dropped, as every other command that is not in HEARD_OK."""

    def run():
        idle = "Nothing - Nobody\n  paused | 0:00 / 3:00 | vol 50% | shuffle:on\n"
        text = "play from the playlist abc"
        # no context: a heard session is dropped
        fake = FakePlaylists(FakeSoloist(now=idle))
        r = new_relay(fake)
        say_to(r, text, origin="heard")
        check(r.started == [] and fake.fetches == 0, f"{r.started} {fake.fetches}")
        check(
            not fake.cmds
            or all(c[2] in ("status", "now") for c in fake.cmds if c[0] == SOLOIST),
            f"{fake.cmds}",
        )
        check(r.history == [], f"a dropped session was remembered: {r.history}")
        # the player is playing: runs
        fake = FakePlaylists(FakeSoloist())
        r = new_relay(fake)
        say_to(r, text, origin="heard")
        want = [SOLOIST, "ctl", "play", "spotify:playlist:01"]
        check(want in fake.cmds, f"playing now is a context: {fake.cmds}")
        # a wake session ran a music command lately: runs even when paused
        for origin in ("wake", "follow"):
            fake = FakePlaylists(FakeSoloist(now=idle))
            r = new_relay(fake)
            say_to(r, "play some music", origin=origin)
            check(r.focus.music_recent(), f"{origin}: the music context did not open")
            say_to(r, text, origin="heard")
            check(want in fake.cmds, f"{origin}: after music: {fake.cmds}")
            # and lapses after IRIS_MUSIC_CONTEXT_S
            r.focus.music_at -= m.MUSIC_CONTEXT_DEFAULT_S + 5
            check(not r.focus.music_recent(), "the context did not lapse")
            fake.cmds.clear()
            say_to(r, text, origin="heard")
            check(want not in fake.cmds, f"{origin}: after it lapsed: {fake.cmds}")
        # a heard command that is not a music command does not open the context
        fake = FakePlaylists(FakeSoloist(now=idle))
        r = new_relay(fake)
        say_to(r, "next song", origin="heard")
        check(not r.focus.music_recent(), "a heard command opened the context")
        # a wake session's lamp command does not either
        say_to(r, "turn the lamp on", origin="wake")
        check(not r.focus.music_recent(), "a lamp command opened the context")
        # the other commands keep to HEARD_OK: no context lets a heard timer run
        say_to(r, "set a timer for 5 minutes", origin="heard")
        check(r.started == [], "dropped, not handed to Hermes")
        fake = FakePlaylists(FakeSoloist())
        r = new_relay(fake)
        say_to(r, "play the playlist abc", origin="armed")
        check(want in fake.cmds, f"armed sessions are the same: {fake.cmds}")
        # the env value
        os.environ["IRIS_MUSIC_CONTEXT_S"] = "30"
        check(m.music_context_s() == 30, "IRIS_MUSIC_CONTEXT_S")
        os.environ["IRIS_MUSIC_CONTEXT_S"] = "nope"
        check(m.music_context_s() == m.MUSIC_CONTEXT_DEFAULT_S, "a bad value")

    saved = os.environ.get("IRIS_MUSIC_CONTEXT_S")
    try:
        with_playlist_env(run)
    finally:
        restore_env({"IRIS_MUSIC_CONTEXT_S": saved})


def test_a_heard_playlist_must_be_his_voice():
    """A session without a wake phrase that would run a playlist request is scored first, with
    the wake gate's threshold: his voice runs it, another voice or no answer drops it (fail
    closed), and nothing else from a heard session, nor a wake session, is scored for it."""

    def run():
        text = "play from the playlist abc"
        want = [SOLOIST, "ctl", "play", "spotify:playlist:01"]
        logs = []
        saved_log = m.log
        m.log = logs.append
        try:
            for origin in ("heard", "armed"):
                for score, runs in (
                    (0.5, True),
                    (0.12, True),
                    (0.11, False),
                    (-0.2, False),
                    (None, False),
                ):
                    asked = []
                    fake = FakePlaylists(FakeSoloist())
                    r = new_relay(fake)
                    r.voiceprint = m.VoiceprintGate(
                        lambda wav, s=score, a=asked: a.append(wav) or s
                    )
                    logs.clear()
                    say_to(r, text, origin=origin)
                    got = want in fake.cmds
                    check(
                        got == runs, f"{origin} score {score}: played={got} {fake.cmds}"
                    )
                    check(
                        len(asked) == 1, f"{origin} {score}: scored {len(asked)} times"
                    )
                    check(
                        r.history == [] or runs,
                        f"{origin} {score}: a drop was remembered",
                    )
                    check(
                        any(
                            "reason=no-wake" in l and l.startswith("voiceprint: ")
                            for l in logs
                        ),
                        f"{origin} {score}: no voiceprint line: {logs}",
                    )
                    check(
                        any("dropped, not his voice" in l for l in logs) == (not runs),
                        f"{origin} {score}: {logs}",
                    )
                    check(
                        fake.fetches == (1 if runs else 0),
                        f"{origin} {score}: fetched {fake.fetches}",
                    )
        finally:
            m.log = saved_log

    with_playlist_env(run)
    # the scorer being off is "no answer": the heard playlist never runs then
    saved = os.environ.get("IRIS_VOICEPRINT_SOCKET")
    os.environ["IRIS_VOICEPRINT_SOCKET"] = "off"
    try:

        def off():
            fake = FakePlaylists(FakeSoloist())
            r = new_relay(fake)
            r.voiceprint = m.VoiceprintGate()  # the real scorer, switched off
            say_to(r, "play from the playlist abc", origin="heard")
            check(
                [SOLOIST, "ctl", "play", "spotify:playlist:01"] not in fake.cmds,
                f"played with the gate off: {fake.cmds}",
            )

        with_playlist_env(off)
    finally:
        restore_env({"IRIS_VOICEPRINT_SOCKET": saved})


def test_only_a_heard_playlist_is_scored_without_a_wake_phrase():
    """The other commands of a session without a wake phrase are not scored, nor is a wake or
    follow playlist request for this reason."""

    def run():
        text = "play from the playlist abc"
        want = [SOLOIST, "ctl", "play", "spotify:playlist:01"]
        # the other commands of a session without a wake phrase are not scored
        asked = []
        fake = FakePlaylists(FakeSoloist())
        r = new_relay(fake)
        r.voiceprint = m.VoiceprintGate(lambda wav: asked.append(wav) or -1.0)
        say_to(r, "next song", origin="heard")
        check(asked == [], f"a transport command was scored: {asked}")
        check(
            any(c[:3] == [SOLOIST, "ctl", "next"] or "next" in c for c in fake.cmds),
            f"{fake.cmds}",
        )
        # a session that is not music at all is dropped as before, unscored
        say_to(r, "turn the lamp on", origin="heard")
        check(asked == [], f"a dropped session was scored: {asked}")
        # a wake or follow session is judged for the reasons it always was: not for this
        for origin in ("wake", "follow"):
            asked = []
            fake = FakePlaylists(FakeSoloist())
            r = new_relay(fake)
            r.voiceprint = m.VoiceprintGate(lambda wav, a=asked: a.append(wav) or -1.0)
            say_to(r, text, origin=origin)
            check(want in fake.cmds and asked == [], f"{origin}: {asked} {fake.cmds}")

    with_playlist_env(run)


def test_the_heard_gate_is_allowed_with_a_context_probe():
    """`allowed` asks the probe only for an intent that can use it, and only once."""
    asked = []

    def probe():
        asked.append(1)
        return True

    playlist = intents.Intent("play_playlist", "play_playlist", {"q": "x"}, "x")
    check(intents.allowed(playlist, "wake"), "wake runs any intent")
    check(not intents.allowed(playlist, "heard"), "no probe: not allowed")
    check(not intents.allowed(playlist, "heard", lambda: False), "no context")
    check(intents.allowed(playlist, "heard", probe), "context")
    check(asked == [1], f"the probe ran {asked}")
    other = intents.Intent("timer_set", "timer_set", {}, "x")
    check(
        not intents.allowed(other, "heard", probe), "a timer needs no context to fail"
    )
    check(asked == [1], "the probe was asked for an intent that cannot use it")
    text = "play from the playlist abc"
    check(intents.heard_command(text) is None, "dropped without a probe")
    check(intents.heard_command(text, None, lambda: False) is None, "no context")
    got = intents.heard_command(text, None, lambda: True)
    check(got is not None and got.name == "play_playlist", f"{got}")
    # a playlist request still needs the media word of what was said: "playlist" is one
    check("playlist" in intents.MEDIA_WORDS, "playlist is a media word")
    check(intents.heard_command("play the abc", None, lambda: True) is None, "no media")


def restore_env(saved):
    """Put the environment variables in `saved` (name -> value or None) back."""
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_play_named_finds_the_track_and_plays_it_on_soloist():
    """ "Play <name>" searches once with Hermes's Python, plays the URI on Soloist, posts
    the reply without speaking it, and declines to Hermes when it cannot."""
    saved = {"HERMES_PYTHON": os.environ.get("HERMES_PYTHON")}
    os.environ["HERMES_PYTHON"] = sys.executable
    try:
        fake = FakeSearch(FakeSoloist())
        r = new_relay(fake)
        say_to(r, "Iris, play Love Story by Taylor Swift.")
        check(r.started == [], f"named play started a run: {r.started}")
        check(
            fake.searches == [("love story by taylor swift", m.SEARCH_CMD_S)],
            f"{fake.searches}",
        )
        want = [SOLOIST, "ctl", "play", "spotify:track:4cOdK2wGLETKBW3PvgPWqT"]
        check(want in fake.cmds, f"not played by URI: {fake.cmds}")
        check(queued(r) == [], f"a working play was spoken: {queued(r)}")
        check(r.history[-1][2] == "Playing Love Story by Taylor Swift.", f"{r.history}")
        # Soloist not the active device: it takes over, keeps its volume, plays the track.
        fake = FakeSearch(FakeSoloist(active="no"))
        r = new_relay(fake)
        say_to(r, "play Love Story")
        check(r.started == [], f"inactive Soloist went to Hermes: {r.started}")
        steps = [c[2:] for c in fake.cmds if c[0] == SOLOIST and c[2] != "status"][1:]
        check(
            steps == [["activate"], ["volume", "50"], want[2:]],
            f"take over, then play the URI: {fake.cmds}",
        )
        # Nothing found, a failed search, Soloist down, no Hermes Python: Hermes's job.
        cases = [
            (FakeSearch(FakeSoloist(), ("{}", 0)), sys.executable, 1),
            (FakeSearch(FakeSoloist(), ("", 1)), sys.executable, 1),
            (FakeSearch(FakeSoloist(missing=True)), sys.executable, 1),
            (FakeSearch(FakeSoloist()), "/nonexistent/python", 0),
        ]
        for fake, python, searches in cases:
            os.environ["HERMES_PYTHON"] = python
            r = new_relay(fake)
            say_to(r, "play Love Story")
            check(r.started == [("play Love Story", False)], f"{r.started}")
            check(len(fake.searches) == searches, f"searches: {fake.searches}")
            check(
                not any(c[2:3] == ["play"] for c in fake.cmds), f"played: {fake.cmds}"
            )
            check(
                queued(r) == [] and r.history == [], "declined request answered locally"
            )
        # A test session searches nothing and plays nothing.
        os.environ["HERMES_PYTHON"] = sys.executable
        fake = FakeSearch(FakeSoloist())
        r = new_relay(fake)
        say_to(r, "Iris, play Yellow.", test=True)
        check(fake.searches == [] and fake.cmds == [], f"test session ran: {fake.cmds}")
    finally:
        restore_env(saved)


TIMERS_MADE = []  # every FakeTimer, in the order it was made


class FakeTimer:
    """A threading.Timer that fires only when the test says so (`fire()`)."""

    def __init__(self, seconds, fn, args=()):
        self.seconds, self.fn, self.args = seconds, fn, args
        self.daemon = False
        self.cancelled = False
        TIMERS_MADE.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.fn(*self.args)


def posts(r):
    return [p[0] for p in list(r.voice._posts.queue)]


def test_timers_and_reminders():
    """Timers are local: set, cancelled and read without Hermes, and when one is due its
    line is spoken and posted; a count the matcher does not know goes to Hermes."""
    TIMERS_MADE.clear()
    r = new_relay(forbidden)
    r.timers.timer = FakeTimer
    say_to(r, "Iris, set a timer for 10 minutes.")
    check(
        r.started == [] and queued(r) == ["Timer set for 10 minutes."], f"{queued(r)}"
    )
    check(
        len(TIMERS_MADE) == 1 and TIMERS_MADE[0].seconds == 600,
        f"{TIMERS_MADE}",
    )
    say_to(r, "Remind me in 90 seconds to check the oven.")
    check(
        queued(r)[-1] == "Reminder in 1 minute 30 seconds: check the oven.",
        f"{queued(r)}",
    )
    say_to(r, "how long is left on the timer")
    check(queued(r)[-1].endswith(" left on the timer."), f"{queued(r)}")
    check(
        queued(r)[-1].startswith("1 minute"), f"the soonest, not the first: {queued(r)}"
    )
    TIMERS_MADE[1].fire()  # the reminder is due
    check(queued(r)[-1] == "Reminder: check the oven.", f"{queued(r)}")
    check("Iris: Reminder: check the oven." in posts(r), f"{posts(r)}")
    say_to(r, "cancel the timer")
    check(
        queued(r)[-1] == "Timer cancelled." and TIMERS_MADE[0].cancelled,
        f"{queued(r)}",
    )
    TIMERS_MADE[0].fire()  # a cancelled timer that fires anyway says nothing
    check(queued(r)[-1] == "Timer cancelled.", f"cancelled timer spoke: {queued(r)}")
    say_to(r, "cancel the timer")
    check(queued(r)[-1] == "No timer is running.", f"{queued(r)}")
    say_to(r, "set a 5 minute timer")
    TIMERS_MADE[-1].fire()
    check(queued(r)[-1] == "Your 5 minute timer is done.", f"{queued(r)}")
    check(r.started == [], f"a timer went to Hermes: {r.started}")
    say_to(r, "set a timer for 999 hours")  # more than a day: Hermes's cron
    check(r.started == [("set a timer for 999 hours", False)], f"{r.started}")
    check(
        m.duration_words(3600) == "1 hour"
        and m.duration_words(5400) == "1 hour 30 minutes",
        "words",
    )
    check(m.duration_words(600, plural=False) == "10 minute", "singular words")


def test_hermes_python_from_facts():
    """Without HERMES_PYTHON, the newest installs/*/facts.json names the environment."""
    saved = {k: os.environ.get(k) for k in ("HERMES_PYTHON", "HERMES_HOME")}
    home = pathlib.Path(tempfile.mkdtemp(prefix="iris-hermes-home-"))
    try:
        os.environ.pop("HERMES_PYTHON", None)
        os.environ["HERMES_HOME"] = str(home)
        check(m.hermes_python() is None, "no facts.json: expected None")
        old = home / "installs/old"
        new = home / "installs/new"
        for d in (old, new):  # both runnable: only the newer facts.json may win
            (d / "venv/bin").mkdir(parents=True)
            (d / "venv/bin/python").write_text("")
            (d / "venv/bin/python").chmod(0o755)
            (d / "facts.json").write_text(
                json.dumps({"packages": {"venv": {"environment": str(d / "venv")}}})
            )
        os.utime(old / "facts.json", (1, 1))
        check(m.hermes_python() == str(new / "venv/bin/python"), f"{m.hermes_python()}")
        (new / "venv/bin/python").unlink()  # the newest that cannot run is skipped
        check(m.hermes_python() == str(old / "venv/bin/python"), f"{m.hermes_python()}")
        (new / "facts.json").write_text("not json")  # unreadable: the next one is used
        check(m.hermes_python() == str(old / "venv/bin/python"), f"{m.hermes_python()}")
        (old / "venv/bin/python").unlink()
        check(m.hermes_python() is None, "nothing runnable must give None")
        os.environ["HERMES_PYTHON"] = "/nonexistent/python"
        check(m.hermes_python() is None, "HERMES_PYTHON that cannot run must give None")
    finally:
        restore_env(saved)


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
    before = len(local.runner.cmds)
    check(local.do_goodbye(intents.match("good night")) == "Sleep well.", "night")
    check(
        any(
            c[-1:] == ["off"] and "iris-lamp" in c[0]
            for c in local.runner.cmds[before:]
        ),
        f"good night turns the lamp off: {local.runner.cmds[before:]}",
    )
    before = len(local.runner.cmds)
    got = local.do_good_morning(intents.match("good morning"))
    check(got == "Good morning, sir.", f"morning: {got}")
    check(
        local.runner.cmds[before:][-1][1:] == ["preset", "default"],
        f"good morning turns the lamp on warm: {local.runner.cmds[before:]}",
    )
    before = len(local.runner.cmds)
    check(local.do_goodbye(intents.match("bye")) == "Talk soon.", "goodbye")
    check(
        not any("iris-lamp" in c[0] for c in local.runner.cmds[before:]),
        "bye leaves the lamp alone",
    )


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


def test_heard_command_tests_the_media_word_on_what_was_said():
    """A bent alias runs a command whose text holds a media word ("or all" is "pause the
    music"), but a session without a wake phrase needs the media word in the words it SAID:
    the rewritten text must not satisfy it. The fixture's `heard` rows say which phrases run
    (and as which intent), with `playing` for a bent one; a bent phrase that is dropped is
    still the command for `match`, and the `bent-heard` rows hold that answer."""
    playing = lambda: True
    rows = [r for r in CASES["heard"] if r.get("playing") or "name" in r]
    check(len(rows) >= 9, "the heard rows with music or a name were not read")
    for row in rows:
        text = row["text"]
        got = intents.heard_command(text, playing if row.get("playing") else None)
        if row["runs"]:
            check(got is not None, f"{text!r} said a media word: {got}")
            check("name" not in row or got.name == row["name"], f"{text!r}: {got}")
            continue
        check(got is None, f"{text!r} said no media: {got}")
        alias = intents.match(text, "heard", playing)
        check(alias is not None and alias.name == "pause", f"{text!r}: alias {alias}")


def test_a_context_row_is_no_intent_the_listener_can_send():
    """intent_problem refuses a name that is not a row of INTENTS before it looks at the
    arguments, so the context row timer_add never reaches missing_arg: the timer check there
    is for timer_set alone."""
    args = {"n": "5", "u": "minutes"}
    check(
        intents.intent_problem({"name": "timer_add", "args": args}) == "unknown name",
        "timer_add reached the argument check",
    )
    check(
        intents.intent_problem({"name": "timer_set", "args": args}) == "",
        "a valid timer_set was refused",
    )
    check(
        intents.intent_problem({"name": "timer_set", "args": {"n": "5"}})
        == "missing duration",
        "timer_set without a unit was accepted",
    )


def test_friday_is_a_wake_word_at_the_start():
    """The fixture's `friday` rows: "Friday" is a wake word at the start of an utterance, and a
    trailing one is an everyday word that keeps the sentence from being a whole command."""
    for row in case_rows("friday"):
        got = run_case(row)
        want = row["want"]
        check(
            (got.name if got else None) == (want["name"] if want else None),
            f"{row['text']!r}: want {want}, got {got}",
        )
    check("friday" not in intents.TRAIL, "friday must not be a trailing wake word")
    check("friday" in intents.LEAD, "friday must be a leading wake word")


def test_follow_runs_local_commands_but_not_bare_play():
    r, _ = armed_relay()
    say_to(r, "pause the music", origin="follow")
    check(r.started == [] and r.history[-1][2] == "Paused.", f"{r.started} {r.history}")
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
        [h[2] for h in r.history] == ["Muted.", "Unmuted."] and queued(r) == [],
        f"origin lost in take_job: {r.history} {queued(r)}",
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
    replies = set(m.THANKS_REPLIES) | {m.LOST_REPLY, "Done.", m.LAMP_FAILED}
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
    os.environ["HERMES_PYTHON"] = sys.executable
    fake, local = soloist_local()
    local.runner = FakeSearch(fake)
    replies.add(local.do_play_named(intents.match("play love story")))
    os.environ.pop("HERMES_PYTHON")
    for vol in ("0.00", "0.55", "1.00"):
        local = new_relay(FakePlayerctl(volume=vol)).local
        replies |= {local.do_volume_up(None), local.do_volume_down(None)}
    for text in ("volume 0", "volume 40", "volume 100"):
        replies.add(local.do_set_volume(intents.match(text)))
    local.now = lambda: datetime.datetime(2026, 10, 14, 9, 5, tzinfo=datetime.UTC)
    replies |= {local.do_time(None), local.do_date(None)}
    for text in ("bye", "good night"):
        replies.add(local.do_goodbye(intents.match(text)))
    return replies | timer_replies()


def timer_replies():
    """Every string the timer handlers and a due timer or reminder can say."""
    r = new_relay(forbidden)
    r.timers.timer = FakeTimer
    replies = set()
    for text in ("set a timer for 10 minutes", "remind me in an hour to call mom"):
        replies.add(r.local.do_timer_set(intents.match(text)))
    replies.add(r.local.do_timer_left(None))
    for _ in range(3):
        replies.add(r.local.do_timer_cancel(None))
    for item in ({"what": "", "seconds": 600}, {"what": "call mom", "seconds": 60}):
        r.timers.items.append(item)
        r.timers.fire(item)
    return replies | set(queued(r))


PHRASES = pathlib.Path(__file__).resolve().parent.parent / "phrases"


def phrase_lines(name):
    """The lines of phrases/<name> by the rule make-clips.sh reads them with: a trailing
    CR is dropped, blank and whitespace-only lines are skipped."""
    lines = (line.rstrip("\r") for line in (PHRASES / name).read_text().splitlines())
    return [line for line in lines if line.strip()]


def progress_phrases():
    """(kind, text) of every line of phrases/progress.txt, which holds kind|text."""
    return [tuple(line.split("|", 1)) for line in phrase_lines("progress.txt")]


def clip_phrases():
    """The texts of the clips: phrases/ack.txt and working.txt (one phrase a line) and the
    text part of phrases/progress.txt (kind|text)."""
    out = set()
    for name in ("ack.txt", "working.txt"):
        out |= set(phrase_lines(name))
    return out | {text for _, text in progress_phrases()}


def spoken_notices():
    """Fixed sentences the relay says that no clip file holds. (The mic notices are only
    posted to the room, never spoken, so they are not here.)"""
    return {m.NOT_CAUGHT}


def test_progress_phrases_are_well_formed_and_match_the_kinds():
    lines = phrase_lines("progress.txt")
    check(lines, "phrases/progress.txt is empty")
    kinds = []
    for line in lines:
        check(line.count("|") == 1, f"want exactly one | in {line!r}")
        kind, text = line.split("|")
        check(re.fullmatch(r"[a-z_]+", kind) is not None, f"kind {kind!r} in {line!r}")
        check(
            text.strip() == text and text.endswith(".") and len(text) > 1,
            f"text {text!r} must be non-empty, trimmed and end with a full stop",
        )
        check(chr(0x2014) not in text, f"an em dash in {line!r}")
        kinds.append(kind)
    check(len(kinds) == len(set(kinds)), f"a kind appears twice: {kinds}")
    produced = {kind for _, kind in m.PROGRESS_KINDS}
    check(
        set(kinds) == produced,
        f"progress.txt and PROGRESS_KINDS differ: only in the file "
        f"{sorted(set(kinds) - produced)}, only in the relay {sorted(produced - set(kinds))}",
    )
    # every kind is reachable: a tool of that kind gets it from progress_kind
    probes = {
        "web": "web_search",
        "mail": "gmail_search",
        "calendar": "calendar_list",
        "files": "read_file",
        "music": "spotify_playback",
        "memory": "session_search",
        "terminal": "terminal",
        "home": "homeassistant_call_service",
        "schedule": "cronjob",
    }
    check(set(probes) == produced, f"probe table out of date: {sorted(produced)}")
    for kind, tool in probes.items():
        check(m.progress_kind(tool) == kind, f"{tool} is not {kind}")


def test_iris_does_not_trigger_herself():
    clips = clip_phrases()
    check(len(clips) > 10, f"clip phrases not found in phrases/: {clips}")
    check(
        {text for _, text in progress_phrases()} <= clips,
        "the progress texts are not checked",
    )
    check(
        not m.NOT_CAUGHT.lower().startswith("friday"), "NOT_CAUGHT starts with Friday"
    )
    for phrase in sorted(local_replies() | clips | spoken_notices()):
        for origin in m.ORIGINS:
            got = intents.match(phrase, origin)
            check(got is None, f"her own words {phrase!r} match {got}")
        got = intents.heard_command(phrase)
        check(got is None, f"her own words {phrase!r} match as heard: {got}")


def test_aliases_fix_the_words_the_recogniser_gets_wrong():
    """aliases.json: each "replace" entry turns a misheard word into the one said, whole
    words only and in any case, before the patterns run. The fixture's `aliases` rows give
    what `alias` makes of each phrase (the one function that applies the table), `alias-play`
    rows what `match` reads from a play request."""
    table = intents.ALIASES.table
    check(len(table) > 0, "the alias table did not load")
    for row in CASES["aliases"]:
        got = intents.alias(intents.normalize(row["text"]))
        check(got == row["want"], f"{row['text']!r}: want {row['want']!r}, got {got!r}")
    # every entry of the table is exercised by some phrase of the fixture
    said = " ".join(f" {intents.normalize(r['text'])} " for r in CASES["aliases"])
    untested = sorted(k for k in table if f" {k} " not in said)
    check(not untested, f"an alias without a test: {untested}")
    for row in case_rows("alias-play"):
        if row["want"]["name"] == "play_music":
            got = run_case(row)
            check(got is not None and got.name == "play_music", f"{row['text']}: {got}")


def test_aliases_never_rewrite_a_play_request():
    """A song or artist name is free text: "play lamb of god" stays a search for "lamb of god"
    (and so do "laps" and "lump" in a title), while the same word in a command is aliased."""
    for row in case_rows("alias-play"):
        got = run_case(row)
        if row["want"]["name"] == "play_music":
            check(got.name == "play_music", f"the service name is aliased: {got}")
            continue
        check(
            got is not None and got.name == row["want"]["name"], f"{row['text']}: {got}"
        )
        check(got.args == row["want"]["args"], f"{row['text']}: the name was rewritten")
        check("lamp" not in got.text, f"{row['text']}: {got.text}")


def replacement_tables(tree):
    """The line of every literal word-for-word replacement table in the parsed module: a
    dict of two or more string-to-string entries, or a tuple or list of two or more
    (string or compiled pattern, replacement string) pairs."""

    def is_str(node):
        return isinstance(node, ast.Constant) and isinstance(node.value, str)

    def is_pattern(node):
        compiled = (
            isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "compile"
        )
        return is_str(node) or compiled

    def is_pair(node):
        return (
            isinstance(node, ast.Tuple)
            and len(node.elts) == 2
            and is_pattern(node.elts[0])
            and is_str(node.elts[1])
        )

    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            pairs = list(zip(node.keys, node.values))
            if len(pairs) >= 2 and all(k and is_str(k) and is_str(v) for k, v in pairs):
                found.append(node.lineno)
        elif isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) >= 2:
            if all(is_pair(e) for e in node.elts):
                found.append(node.lineno)
    return found


def test_aliases_never_rewrite_the_text_of_a_reminder():
    """What a reminder is about is free text like a song name: "remind me in 5 minutes to
    feed the lamb" is a reminder to feed the lamb, never the lamp. And every slot of every
    intent is either free text, listed in FREE_TEXT, or a fixed alternation the aliases may
    repair (a number, a unit, a look, a party mode): a free slot added without an entry in
    FREE_TEXT fails here. The `reminder` rows of the fixture hold the phrases."""
    rows = case_rows("reminder")
    check(len(rows) >= 5, "the reminder rows were not read")
    for row in rows:
        said, what = row["text"], row["want"]["args"]["what"]
        got = run_case(row)
        check(got is not None and got.name == "timer_set", f"{said!r}: {got}")
        check(
            got.args.get("what") == what, f"{said!r}: stored {got.args.get('what')!r}"
        )
    got = intents.match(
        "remind me in 5 minutes to feed the lamb", aliases=intents.NO_ALIASES
    )
    check(got.args["what"] == "feed the lamb", f"{got}")
    # the slots of every intent: free text (a dot-star body) against FREE_TEXT
    free, fixed = set(), set()
    for name, patterns, _ in intents.INTENTS:
        for pattern in patterns:
            for slot, body in re.findall(r"\(\?P<(\w+)>([^()]*)\)", pattern.pattern):
                (free if ".+" in body or ".*" in body else fixed).add(slot)
    check(
        free == set(intents.FREE_TEXT),
        f"free slots {sorted(free)}, FREE_TEXT {sorted(intents.FREE_TEXT)}",
    )
    check(fixed == {"n", "u", "half", "look", "mode"}, f"fixed slots {sorted(fixed)}")


def test_no_table_of_misheard_words_lives_in_the_module():
    """aliases.json is the one table of what the recogniser writes wrong and nothing else
    rewrites a transcript for matching: no dict or list of word-for-word replacements may
    sit in iris_intents.py (it once held a second one, MISHEARD, that disagreed with the
    file), and without the table a misheard lamp word is not repaired anywhere. (What stays
    in code is the one-edit repair of a look name, which is why "chilly" and "shill", one
    edit from "chill", are not in this list.)"""
    tree = ast.parse(pathlib.Path(intents.__file__).read_text())
    check(replacement_tables(tree) == [], f"lines {replacement_tables(tree)}")
    # the scan sees what it is meant to see
    seen = ast.parse(
        'X = (("a", "b"), (re.compile("c"), "d"))\nY = {"a": "b", "c": "d"}'
    )
    check(len(replacement_tables(seen)) == 2, f"{replacement_tables(seen)}")
    check(replacement_tables(ast.parse('Z = {"a": 1, "b": 2}')) == [], "ints are fine")
    # with no alias table nothing repairs a misheard word, in a command or in the lamp focus
    for text in (
        "turn on the lamb",
        "turn on the lump",
        "turn the laps off",
        "change the lamp to party more",
        "change the lamp to chilled",
    ):
        got = intents.match(text, "wake", aliases=intents.NO_ALIASES)
        check(got is None, f"{text!r} was repaired without the table: {got}")
    saved = intents.ALIASES
    intents.ALIASES = intents.NO_ALIASES
    try:
        for word in ("chilled", "lamb chilled"):
            got = intents.context_match(word, "wake", intents.LAMP_SUBJECT)
            check(got is None, f"{word!r} in the lamp focus was repaired: {got}")
    finally:
        intents.ALIASES = saved


def test_aliases_json_holds_every_lamp_mishearing():
    """The lamp mishearings the code used to repair on its own are rows of aliases.json now,
    and the lamp, party mode and chill words work through them."""
    table = intents.ALIASES.table
    want = {"lamb": "lamp", "lump": "lamp", "laps": "lamp"}
    want.update({w: "chill" for w in ("chilled", "chilly", "shill")})
    want.update({f"{mode} more": f"{mode} mode" for mode in intents.PARTY_MODES})
    for said, meant in want.items():
        check(
            table.get(said) == meant, f"{said!r}: {table.get(said)!r}, want {meant!r}"
        )
    # the phrases are the fixture's `lamp-alias` rows (the lamp's plural included: a lamp name
    # already, no mishearing) and its `context` rows, the follow-ups in a focus
    rows = case_rows("lamp-alias")
    check(len(rows) >= 10, "the lamp-alias rows were not read")
    for row in rows:
        text, want = row["text"], row["want"]
        got = run_case(row)
        check(
            (got.name if got else None) == (want or {}).get("name"), f"{text!r}: {got}"
        )
    check(len(CASES["context"]) >= 5, "the context rows were not read")
    for row in CASES["context"]:
        got = run_context(row)
        seen = None if got is None else {"name": got.name, "args": got.args}
        check(seen == row["want"], f"{row}: want {row['want']}, got {seen}")


def test_a_bent_pause_needs_the_music_and_the_whole_utterance():
    """ "Or the songs." is a pause with the music playing and nothing else: it does not
    match without `playing`, when `playing` says no, or inside a longer sentence."""
    slips = [r["text"] for r in case_rows("bent") if r.get("playing")]
    check(len(slips) > 10, "the bent rows were not read")
    for row in case_rows("bent"):
        text = row["text"]
        if not row.get("playing"):
            check(
                intents.match(text, "wake") is None, f"{text!r} matched without playing"
            )
            check(
                intents.match(text, "wake", lambda: False) is None,
                f"{text!r}: music is off",
            )
            continue
        calls = []

        def yes(calls=calls):
            calls.append(1)
            return True

        got = intents.match(text, "wake", yes)
        check(got is not None and got.name == "pause", f"{text!r}: {got}")
        check(calls == [1], f"{text!r}: playing() asked {len(calls)} times")
    heard = intents.heard_command("Yeah it is all songs.", lambda: True)
    check(heard is not None and heard.name == "pause", f"heard origin: {heard}")
    check(
        intents.heard_command("Yeah it is all songs.") is None, "heard, nothing playing"
    )


def test_a_longer_sentence_is_not_a_bent_pause():
    for text in case_texts("bent-longer"):
        calls = []
        got = intents.match(text, "wake", lambda calls=calls: calls.append(1) or True)
        check(got is None, f"{text!r} must not pause: {got}")
        check(calls == [], f"{text!r}: the player was asked for nothing")
    # a command that already matches never asks the player
    calls = []
    got = intents.match("pause the music", "wake", lambda: calls.append(1) or True)
    check(got.name == "pause" and calls == [], f"{got} {calls}")


def test_a_malformed_or_missing_alias_file(tmp=None):
    with tempfile.TemporaryDirectory() as d:
        missing = intents.load_aliases(os.path.join(d, "nope.json"))
        check(missing == intents.NO_ALIASES, "a missing file means no aliases")
        check(
            intents.alias("turn on the lamb", missing) == "turn on the lamb",
            "no aliases",
        )
        bad = os.path.join(d, "bad.json")
        with open(bad, "w") as f:
            f.write("{not json")
        raised = False
        try:
            intents.load_aliases(bad)
        except ValueError:
            raised = True
        check(raised, "a malformed file must raise")
        own = os.path.join(d, "own.json")
        with open(own, "w") as f:
            json.dump({"replace": {"Foo Bar": "Time"}}, f)
        table = intents.load_aliases(own)
        check(
            intents.alias("what foo bar is it", table) == "what time is it",
            "case, phrase",
        )
        check(
            intents.match("What foo bar is it", aliases=table).name == "time",
            "an alias reaches the patterns",
        )


LAMP = "/home/test/.local/bin/iris-lamp"


class FakeLamp:
    """A fake `iris-lamp`: records the argv, answers with `code` (and `err` on stderr), can be
    missing or hang. Every other command is a failure of the test."""

    def __init__(self, code=0, err="", missing=False, hang=False):
        self.code, self.err, self.missing, self.hang = code, err, missing, hang
        self.cmds, self.timeouts = [], []

    def __call__(self, cmd, **kwargs):
        check(cmd[0] == LAMP, f"a lamp command ran {cmd}")
        self.cmds.append(cmd[1:])
        self.timeouts.append(kwargs.get("timeout"))
        if self.missing:
            raise FileNotFoundError(cmd[0])
        if self.hang:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
        return subprocess.CompletedProcess(cmd, self.code, "", self.err)


LAMP_COMMANDS = {
    "lamp on": ["on"],
    "turn off the lights": ["off"],
    "turn the lamp": ["toggle"],
    "turn on the lamps": ["on"],
    "lamp brighter": ["brightness", "up"],
    "dim the lights": ["brightness", "down"],
    "lamp 40 percent": ["brightness", "40"],
    "lamp warm": ["preset", "warm"],
    "lamp default": ["preset", "default"],
    "make the light red": ["preset", "red"],
    "night light": ["preset", "night"],
    "party mode": ["party", "party"],
    "disco mode": ["party", "disco"],
    "the lamp rainbow": ["party", "rainbow"],
    "stop the party": ["party", "off"],
    "music mode on the lamp": ["music"],
}


def test_lamp_commands_run_the_cli_silently():
    os.environ["IRIS_LAMP_BIN"] = LAMP
    try:
        for text, argv in LAMP_COMMANDS.items():
            fake = FakeLamp()
            r = new_relay(fake)
            say_to(r, text)
            check(r.started == [], f"{text!r} started a Hermes run")
            check(fake.cmds == [argv], f"{text!r}: want {argv}, got {fake.cmds}")
            check(fake.timeouts == [m.LAMP_CMD_S], f"{text!r}: timeout {fake.timeouts}")
            check(queued(r) == [], f"{text!r} spoke on success: {queued(r)}")
    finally:
        os.environ.pop("IRIS_LAMP_BIN")


def test_a_lamp_that_does_not_answer_is_one_short_sentence():
    os.environ["IRIS_LAMP_BIN"] = LAMP
    try:
        for fake in (
            FakeLamp(code=1, err="The lamp didn't answer"),
            FakeLamp(code=2, err="bad"),
            FakeLamp(missing=True),
            FakeLamp(hang=True),
        ):
            r = new_relay(fake)
            say_to(r, "lamp on")
            check(queued(r) == ["The lamp didn't answer."], f"{queued(r)}")
            check(r.started == [], "a lamp failure went to Hermes")
    finally:
        os.environ.pop("IRIS_LAMP_BIN")


def test_the_lamp_command_comes_from_the_environment():
    check(m.lamp_bin().endswith("/.local/bin/iris-lamp"), m.lamp_bin())
    os.environ["IRIS_LAMP_BIN"] = "/opt/x/lamp"
    check(m.lamp_bin() == "/opt/x/lamp", "IRIS_LAMP_BIN")
    os.environ.pop("IRIS_LAMP_BIN")


def refused_for_the_tv(text, origin):
    """The lamp command `text` is never run for a session without a wake phrase."""
    got = intents.match(text, origin)
    check(
        got is None or not intents.allowed(got, origin), f"{text!r} allowed: {origin}"
    )
    check(intents.heard_command(text) is None, f"{text!r} is a heard command")
    raw = {"name": got.name, "args": {k: v for k, v in got.args.items() if v}}
    _, why = intents.listener_intent(raw, text, origin)
    check(why == "origin", f"{text!r} from {origin}: {why!r}")


def test_the_lamp_answers_wake_and_follow_but_never_the_tv():
    for text in LAMP_COMMANDS:
        for origin in ("wake", "follow"):
            got = intents.match(text, origin)
            check(got is not None and got.name.startswith("lamp_"), f"{text} {origin}")
        for origin in ("heard", "armed"):
            refused_for_the_tv(text, origin)
    check(
        not any(n.startswith("lamp_") for n in intents.HEARD_OK),
        "HEARD_OK has a lamp row",
    )
    check(
        not any(n.startswith("lamp_") for n in m.REPAIR_LOCAL), "a repair runs the lamp"
    )
    fake = FakeLamp()
    r = new_relay(fake)
    say_to(r, "turn off the lights", origin="heard")
    check(fake.cmds == [], "the TV switched the lamp off")


def test_the_lamp_takes_a_verb_and_a_mode_without_a_repair():
    """The relay-only phrasings (LAMP_EXTRA) need no mishearing to be repaired first: a verb
    and a party mode, or music mode, with the lamp's name. Only wake and follow sessions."""
    for row in case_rows("lamp-extra"):
        text, origin, want = row["text"], row.get("origin", "wake"), row["want"]
        if want is None:
            got = intents.match(text, "wake")
            check(got is None or not got.name.startswith("lamp_"), f"{text!r}: {got}")
        elif origin in ("wake", "follow"):
            got = run_case(row)
            check(
                got is not None and got.name == want["name"],
                f"{text!r} {origin}: {got}",
            )
            check(got.args == want["args"], f"{text!r}: {got.args}")
        else:
            refused_for_the_tv(text, origin)


def test_lamp_words_do_not_collide_with_the_music_commands():
    for row in case_rows("lamp-vs-music"):
        got = run_case(row)
        want = row["want"]
        check(
            (got.name if got else None) == (want["name"] if want else None),
            f"{row['text']!r}: want {want}, got {got}",
        )
    for text in ("party", "party mode", "start the party", "disco mode"):
        got = intents.match(text)
        check(got.handler == "lamp_party", f"{text!r} is not a music command: {got}")


def test_the_listener_may_send_lamp_intents_with_checked_arguments():
    ok = {"name": "lamp_look", "args": {"look": "warm"}}
    got, why = intents.listener_intent(ok, "lamp warm", "wake")
    check(got is not None and got.handler == "lamp_look" and why == "", f"{got} {why}")
    for raw in (
        {"name": "lamp_look", "args": {"look": "rm -rf"}},
        {"name": "lamp_look", "args": {}},
        {"name": "lamp_look", "args": {"look": "dim"}},
        {"name": "lamp_level", "args": {"n": "150"}},
        {"name": "lamp_level", "args": {"n": "x"}},
        {"name": "lamp_party", "args": {"mode": "off"}},
        {"name": "lamp_on", "args": {"look": "red"}},
    ):
        got, why = intents.listener_intent(raw, "lamp warm", "wake")
        check(got is None and why, f"{raw} was accepted")
    for raw in (
        {"name": "lamp_party", "args": {}},
        {"name": "lamp_party", "args": {"mode": "disco"}},
        {"name": "lamp_level", "args": {"n": "40"}},
        {"name": "lamp_on", "args": {}},
    ):
        got, why = intents.listener_intent(raw, "x", "follow")
        check(got is not None, f"{raw}: {why}")


def test_the_lamp_vocabulary():
    check(
        intents.PARTY_MODES == ("party", "disco", "chill", "rainbow", "breathe"),
        "modes",
    )
    check("warm" in intents.LOOKS and "default" in intents.LOOKS, "looks")
    check("dim" not in intents.LOOKS, '"lamp dim" is a request for dimmer')
    for look in intents.LOOKS:
        got = intents.match(f"lamp {look}")
        check(got and got.args == {"look": look}, f"lamp {look}: {got}")
    for mode in intents.PARTY_MODES:
        got = intents.match(f"{mode} mode")
        check(got and got.name == "lamp_party", f"{mode} mode: {got}")


def write_learned(path, entries):
    """Write a learned-aliases file and move its mtime forward so a cache keyed on it sees
    a change even when the size is the same."""
    body = json.dumps({"about": "test", "learned": entries})
    path.write_text(body, encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


class LearnedRig:
    """A learned-aliases file in a temp dir, the cache reading it and a counted playing probe."""

    def __init__(self, directory):
        self.path = pathlib.Path(directory) / "aliases.learned.json"
        self.learned = intents.LearnedAliases(str(self.path))
        self.calls = []

    def playing_yes(self):
        self.calls.append(1)
        return True

    def match(self, text, origin="wake", playing=None):
        return intents.match(text, origin, playing, learned=self.learned)


def check_learned_matching(rig):
    check(rig.match("Zork the bar.") is None, "no file: no learned match")
    write_learned(
        rig.path,
        [
            {
                "heard": "zork the bar",
                "to": "skip the song",
                "while_playing": True,
                "count": 2,
                "added": "2026-11-27",
            },
            {"heard": "lights please now", "to": "louder", "while_playing": False},
            {"heard": "bad one", "to": "no such command", "while_playing": False},
            "junk",
        ],
    )
    got = rig.match("Zork the bar.", "wake", rig.playing_yes)
    check(got is not None and got.name == "next", f"learned match: {got}")
    check(len(rig.calls) == 1, f"playing called once: {len(rig.calls)}")
    check(rig.match("Zork the bar.") is None, "while_playing needs a playing probe")
    check(
        rig.match("Zork the bar.", "wake", lambda: False) is None,
        "while_playing needs music playing",
    )
    check(
        rig.match("Zork the bar and more", "wake", rig.playing_yes) is None,
        "learned entries cover the whole utterance",
    )
    rig.calls.clear()
    check(rig.match("something else", "wake", rig.playing_yes) is None, "unrelated")
    check(not rig.calls, "playing is not called when no entry matched")
    check(rig.match("bad one") is None, "an entry whose command is unknown is skipped")
    check(rig.match("zork the bar", "wake", rig.playing_yes) is not None, "again")
    check(len(rig.calls) == 1, "one playing call per match")


def check_learned_origins(rig):
    got = rig.match("Lights please now!", "follow")
    check(got is not None and got.name == "volume_up", f"not tied to playing: {got}")
    for origin in ("heard", "armed"):
        check(
            rig.match("lights please now", origin) is None,
            f"an entry not tied to playing skips origin {origin}",
        )


def check_learned_reload(rig):
    write_learned(rig.path, [{"heard": "zork the bar", "to": "pause the music"}])
    check(rig.match("zork the bar", "heard") is None, "not tied to playing: no heard")
    got = rig.match("zork the bar", "wake")
    check(got is not None and got.name == "pause", f"reloaded entry: {got}")
    write_learned(rig.path, [])
    check(rig.match("zork the bar") is None, "reloaded to empty")


def check_learned_malformed(rig):
    for bad in ("{not json", '{"learned": 5}', "[]", '{"learned": [1, null]}'):
        rig.path.write_text(bad, encoding="utf-8")
        st = rig.path.stat()
        os.utime(rig.path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            check(rig.match("zork the bar") is None, f"malformed {bad!r} ignored")
            check(rig.match("zork the bar") is None, "still ignored")
        want = 0 if bad == '{"learned": [1, null]}' else 1
        check(
            err.getvalue().count("ignoring") == want,
            f"malformed {bad!r} logged once: {err.getvalue()!r}",
        )
    write_learned(rig.path, [{"heard": "zork the bar", "to": "pause the music"}])
    check(rig.match("zork the bar") is not None, "recovers after a bad file")
    rig.path.unlink()
    check(rig.match("zork the bar") is None, "a removed file means no entries")


def check_learned_never_overrides(rig):
    write_learned(
        rig.path,
        [
            {"heard": "play lamb of god", "to": "pause the music"},
            {"heard": "pause the music", "to": "louder"},
        ],
    )
    got = rig.match("play lamb of god")
    check(got is not None and got.name == "play_named", f"free text play: {got}")
    got = rig.match("pause the music")
    check(got is not None and got.name == "pause", f"curated first: {got}")


def check_learned_location():
    """The learned file is in the data directory, never beside the commands (a PATH
    directory); one left beside the module by an earlier install is read only while the data
    directory has none."""
    data = pathlib.Path(os.environ["IRIS_DATA_DIR"])
    check(
        pathlib.Path(intents.LEARNED_PATH) == data / "aliases.learned.json",
        f"learned path {intents.LEARNED_PATH}",
    )
    here = pathlib.Path(intents.__file__).resolve().parent
    check(
        pathlib.Path(intents.LEARNED_PATH).parent != here,
        "learned file beside the module",
    )
    check(
        intents.LEARNED.paths == (intents.LEARNED_PATH, intents.LEGACY_LEARNED_PATH),
        f"{intents.LEARNED.paths}",
    )
    with tempfile.TemporaryDirectory() as d:
        new, old = pathlib.Path(d, "data.json"), pathlib.Path(d, "old.json")
        cache = intents.LearnedAliases(str(new), str(old))
        check(cache.current() == (), "neither file: no entries")
        write_learned(old, [{"heard": "zork the bar", "to": "pause the music"}])
        check([e.heard for e in cache.current()] == ["zork the bar"], "legacy fallback")
        write_learned(new, [{"heard": "blip the bar", "to": "skip the song"}])
        check([e.heard for e in cache.current()] == ["blip the bar"], "data dir wins")
        new.unlink()
        check([e.heard for e in cache.current()] == ["zork the bar"], "back to legacy")


def test_learned_aliases():
    with tempfile.TemporaryDirectory() as d:
        rig = LearnedRig(d)
        check_learned_matching(rig)
        check_learned_origins(rig)
        check_learned_reload(rig)
        check_learned_malformed(rig)
        check_learned_never_overrides(rig)
    check_learned_location()
    check(intents.match("Zork the bar.") is None, "the live learned file is not read")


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
test_a_failed_music_command_is_spoken()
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
test_soloist_takes_over_when_another_device_is_active()
test_play_artist_plays_the_artist_on_soloist()
test_match_playlist_on_a_fixture_list()
test_play_playlist_plays_one_of_his_playlists_on_soloist()
test_a_heard_playlist_needs_a_music_context()
test_a_heard_playlist_must_be_his_voice()
test_only_a_heard_playlist_is_scored_without_a_wake_phrase()
test_a_number_in_a_name_must_be_the_number_said()
test_an_exact_name_wins_outright()
test_a_one_character_name_is_said_exactly()
test_a_place_in_the_queue_is_not_a_playlist_name()
test_play_list_is_one_word_after_the_same_words_everywhere()
test_the_heard_gate_is_allowed_with_a_context_probe()
test_play_named_finds_the_track_and_plays_it_on_soloist()
test_timers_and_reminders()
test_hermes_python_from_facts()
test_soloist_failure_is_spoken()
test_test_mode_runs_nothing()
test_yes_no_has_priority()
test_stop_speech()
test_replies()
test_volume_step_announces_the_target()
test_heard_command_rule()
test_heard_command_tests_the_media_word_on_what_was_said()
test_a_context_row_is_no_intent_the_listener_can_send()
test_friday_is_a_wake_word_at_the_start()
test_follow_runs_local_commands_but_not_bare_play()
test_origin_comes_from_the_session_file()
test_progress_phrases_are_well_formed_and_match_the_kinds()
test_iris_does_not_trigger_herself()
test_aliases_fix_the_words_the_recogniser_gets_wrong()
test_aliases_never_rewrite_a_play_request()
test_aliases_never_rewrite_the_text_of_a_reminder()
test_no_table_of_misheard_words_lives_in_the_module()
test_aliases_json_holds_every_lamp_mishearing()
test_a_bent_pause_needs_the_music_and_the_whole_utterance()
test_a_longer_sentence_is_not_a_bent_pause()
test_a_malformed_or_missing_alias_file()
test_lamp_commands_run_the_cli_silently()
test_a_lamp_that_does_not_answer_is_one_short_sentence()
test_the_lamp_command_comes_from_the_environment()
test_the_lamp_answers_wake_and_follow_but_never_the_tv()
test_the_lamp_takes_a_verb_and_a_mode_without_a_repair()
test_lamp_words_do_not_collide_with_the_music_commands()
test_the_listener_may_send_lamp_intents_with_checked_arguments()
test_the_lamp_vocabulary()
test_learned_aliases()
test_env()
n = len(CASES["cases"])
print(f"ok: {n} phrases and the relay fast path")

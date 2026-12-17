"""Properties of what the relay says, when it keeps quiet, and how it posts.
Run: python3 -I services/iris-voice-relay/tests/test_prop_voice.py (from the repo root).

  follow-up chains     FollowChain counts answered follow-ups since the last wake or local
                       command and reopens the window only below its limit
  the fast tier        a request that carries only its text is read as it is; a repair that
                       only drops words stands, one that rewrites does not, a local command
                       built from his own words stands; a stall is never said
  due timers           a timer or reminder that fires is said once, never after a cancel, and
                       opens the follow window when it has been said
  waiting              no clip plays while a run works unless IRIS_WAIT_CLIPS=1; a tool
                       clip waits for its timer and is skipped when the tool ends first
  synthesis            a synthesis that failed, timed out or raised leaves no file behind
  posting              every Matrix post is one iris-matrix-send argv, never `hermes send`
"""

import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import typing

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import prop
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).resolve().parent.parent / (name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load("iris_voice_relay")
LOGS = []
m.log = LOGS.append
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-prop-voice-"))
os.environ.pop("IRIS_FOLLOW_CHAIN", None)


# ---- follow-up chains -----------------------------------------------------------------------
def gen_chain(rng):
    """(limit, events): wake, follow, heard, armed, local."""
    events = prop.sample(
        rng,
        ["wake", "follow", "follow", "answered", "answered", "heard", "armed", "local"],
        1,
        14,
    )
    return rng.randint(1, 4), events


def chain_reopens_below_the_limit(case):
    limit, events = case
    chain, count = m.FollowChain(limit), 0
    for ev in events:
        if ev == "local":
            chain.local()
            count = 0
        elif ev == "answered":
            chain.answered()
            count += 1
        else:  # a follow session arriving is not counted, only its spoken reply is
            chain.heard(ev)
            count = 0 if ev == "wake" else count
        if chain.reopens() != (count < limit):
            return (
                f"after {ev}: reopens {chain.reopens()} with {count} answers of {limit}"
            )
    return None


def test_a_chain_of_follow_ups_stops_reopening_the_window_and_a_wake_starts_it_again():
    prop.forall(
        gen_chain,
        chain_reopens_below_the_limit,
        cases=300,
        name="FollowChain counts follow-ups since a wake",
    )


# ---- fast tier: a request with only its text -------------------------------------------------
def gen_fast_input(rng):
    text = prop.words(
        rng, ["what", "time", "is", "it", "play", "[x]", "=>", "now", "é"], 0, 8
    )
    return (
        text,
        rng.choice(["text-only", "plain", "weak", "weak-busy"]),
        rng.randint(0, 6),
    )


def fast_input_reads_any_request(case):
    text, kind, busy = case
    if kind == "text-only":  # the phone endpoint's shape: nothing but `text`
        got = m.fast_input(types.SimpleNamespace(text=text))
        ok = got.endswith(f"]\n\n{text}") and m.WEAK_NOTE not in got
        return ok or f"{got!r} is not the line and {text!r}"
    req = m.Utterance(
        text,
        "wake",
        weak=kind.startswith("weak"),
        busy=busy if kind == "weak-busy" else 0,
    )
    got = m.fast_input(req)
    noted = req.weak_busy()
    if noted != (f"\n\n[{m.WEAK_NOTE}]\n\n" in got):
        return f"weak_busy {noted} but the input is {got!r}"
    return got.endswith(text) or f"the words are lost: {got!r}"


def test_the_fast_tier_takes_a_request_that_carries_only_its_text():
    prop.forall(
        gen_fast_input,
        fast_input_reads_any_request,
        cases=200,
        name="fast_input reads a request of any shape",
    )


# ---- fast tier: repairs ------------------------------------------------------------------------
SAID = [
    "uh",
    "could",
    "you",
    "tell",
    "me",
    "the",
    "weather",
    "in",
    "leeds",
    "right",
    "now",
    "please",
    "thanks",
]
FRESH = ["qwx", "zrp", "blorf", "vint", "krell", "jove", "mund", "pask"]


def gen_repair(rng):
    """(said words, kind, parameter): a repair made by dropping words, by replacing `k`, or
    a timer command built on garbled words."""
    said = rng.sample(
        SAID, rng.randint(5, 12)
    )  # no repeats: the diff has one alignment
    kind = rng.choice(["drop", "replace", "timer"])
    return said, kind, rng.randint(0, 20)


def repair_stands_by_the_rules(case):
    said_words, kind, n = case
    said = " ".join(said_words)
    if kind == "drop":
        keep = [
            w for i, w in enumerate(said_words) if (i * 7 + n) % 3 != 0
        ] or said_words[:1]
        request = " ".join(keep)
        got = m.repaired_text(said, request)
        if m.same_words(request, said):
            return got is None or "an unchanged transcript was kept as a repair"
        return (
            got is not None and got.startswith(request)
        ) or f"dropping words did not stand: {got!r}"
    if kind == "replace":
        k = 1 + n % len(said_words)
        idx = sorted({(i * 5 + n) % len(said_words) for i in range(k)})
        request = " ".join(
            FRESH[j % len(FRESH)] if j in idx else w for j, w in enumerate(said_words)
        )
        allowed = max(m.REPAIR_FREE_WORDS, len(said_words) // 3)
        got = m.repaired_text(said, request)
        return (got is not None) == (len(idx) <= allowed) or (
            f"{len(idx)} replaced of {len(said_words)}: allowed {allowed}, repaired {got!r}"
        )
    count, unit = (["five", "ten", "two"][n % 3], ["minutes", "seconds"][n % 2])
    garbled = (
        " ".join(FRESH[(n + i) % len(FRESH)] for i in range(6)) + f" {count} {unit}"
    )
    request = f"set a timer for {count} {unit}"
    if m.repaired_text(garbled, request) is None:
        return "a timer built from his own count and unit was discarded"
    other = {"five": "nine", "ten": "nine", "two": "nine"}[count]
    invented = f"set a timer for {other} {unit}"
    return (
        m.repaired_text(garbled, invented) is None
        or "a timer with a count he never said stood"
    )


def test_a_repair_that_only_drops_words_or_builds_a_command_from_his_own_stands():
    prop.forall(
        gen_repair,
        repair_stands_by_the_rules,
        cases=400,
        name="a repair stands by the rules",
        shrinks=False,
    )


# ---- fast tier: a stall is never said ----------------------------------------------------------
STALLS = [
    "One moment.",
    "Let me check.",
    "Sure, one second.",
    "Checking now.",
    "On it.",
    "Hold on.",
    "Give me a second.",
    "Just a moment.",
    "Okay, let me look into it.",
    "Working on it.",
]
CONTENT = [
    "It is half past two.",
    "The capital is Paris.",
    "Rain is likely tonight.",
    "Yes.",
]


def gen_stall(rng):
    return (
        rng.choice(["stall", "stall+rest", "content", "content+stall"]),
        rng.choice(STALLS),
        rng.choice(CONTENT),
    )


def stall_is_never_said(case):
    kind, stall, content = case
    if kind == "stall":
        say_final, say_open = m.after_stall(stall, True), m.after_stall(stall, False)
        return (
            say_final == "" and say_open is None
        ) or f"stall {stall!r}: final {say_final!r}, open {say_open!r}"
    if kind == "stall+rest":
        got = m.after_stall(f"{stall} {content}", True)
        return got == content or f"{stall!r} then {content!r} gave {got!r}"
    if kind == "content":
        got = m.after_stall(content, True)
        return got is True or f"{content!r} gave {got!r}"
    got = m.after_stall(f"{content} {stall}", True)
    return got is True or f"a stall after content was cut: {got!r}"


def test_an_answer_that_only_stalls_is_never_said():
    prop.forall(
        gen_stall,
        stall_is_never_said,
        cases=200,
        name="a leading stall is dropped and nothing else is",
        shrinks=False,
    )


# ---- due timers ---------------------------------------------------------------------------------
class FakeClock:
    """threading.Timer that never runs by itself: the test fires it."""

    def __init__(self, seconds, fn, args=()):
        self.fn, self.args, self.daemon, self.cancelled = fn, args, False, False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


class FakeVoice:
    def __init__(self):
        self.said, self.posted = [], []

    def say(self, text, seq=0, question=None, owner=None):
        self.said.append((text, owner))

    def post(self, text, media=None, room=None, spoken=None):
        self.posted.append(text)


def gen_timers(rng):
    """Timers set (some reminders) and then cancelled or fired, in any order."""
    events = []
    for _ in range(rng.randint(1, 8)):
        events.append(
            rng.choice(
                [
                    ("add", ""),
                    ("add", "feed the cat"),
                    ("fire", rng.randint(0, 5)),
                    ("cancel",),
                    ("fire", rng.randint(0, 5)),
                ]
            )
        )
    return events


def due_timers_are_said_once_and_open_the_follow_window(events):
    m.FOLLOW = TMP / ".follow"
    voice = FakeVoice()
    timers = m.Timers(voice, FakeClock)
    live, due = [], []  # items running, items that fired
    for ev in events:
        if ev[0] == "add":
            live.append(timers.add(60, ev[1]))
        elif ev[0] == "cancel":
            gone = timers.cancel_latest()
            if gone is not None:
                live.remove(gone)
        elif ev[0] == "fire" and live:
            item = live[ev[1] % len(live)]
            timers.fire(item)
            timers.fire(item)  # a second firing says nothing more
            live.remove(item)
            due.append(item)
    if len(voice.said) != len(due):
        return f"{len(due)} timers fired, {len(voice.said)} spoken"
    for (text, owner), item in zip(voice.said, due):
        if (item["what"] and item["what"] not in text) or not text:
            return f"{text!r} does not say {item!r}"
        m.FOLLOW.unlink(missing_ok=True)
        if owner is None:
            return f"{text!r} has no owner: his answer would need the wake word"
        owner.spoken()
        if not m.FOLLOW.exists():
            return f"{text!r} was said but the follow window was not opened"
    return None


def test_a_due_timer_is_said_once_and_opens_the_follow_window():
    prop.forall(
        gen_timers,
        due_timers_are_said_once_and_open_the_follow_window,
        cases=200,
        name="due timers are said once and open the follow window",
    )


# ---- waiting: no filler clips ---------------------------------------------------------------------
class Timer:
    """threading.Timer that records its delay and runs only when fired."""

    made: typing.ClassVar[list] = []

    def __init__(self, seconds, fn, args=()):
        self.seconds, self.fn, self.args, self.daemon, self.cancelled = (
            seconds,
            fn,
            args,
            False,
            False,
        )
        Timer.made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


class SyncThread:
    """threading.Thread that runs its target when started, on the calling thread."""

    def __init__(self, target=None, args=(), daemon=None, **kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class ClipVoice:
    def __init__(self):
        self.clips, self.working, self.said = [], 0, []

    def say(self, text, *args, **kwargs):
        self.said.append(text)  # the 40 s "Hermes is slow" notice: not a clip

    @staticmethod
    def is_paused(owner):
        return False  # nothing is held

    @staticmethod
    def progress_clip(kind):
        return pathlib.Path(f"/nonexistent/{kind}.wav")

    def play_progress(self, kind):
        self.clips.append(kind)

    def play_working(self):
        self.working += 1


class NoStream:
    handed = 0
    timing = types.SimpleNamespace(marks={})


TOOLS = ["terminal", "mail_search", "web_search", "read_file"]


def gen_waiting(rng):
    events = [("start", rng.choice(TOOLS))]
    for _ in range(rng.randint(0, 8)):
        events.append(
            rng.choice(
                [
                    ("start", rng.choice(TOOLS)),
                    ("done", rng.choice(TOOLS)),
                    ("fire", rng.randint(0, 3)),
                    ("speak",),
                    ("idle", rng.choice([5, 90])),
                ]
            )
        )
    return rng.random() < 0.5, events


def waiting_plays_nothing_unless_asked(case):
    on, events = case
    os.environ["IRIS_WAIT_CLIPS"] = "1" if on else "0"
    real_timer, real_thread = m.threading.Timer, m.threading.Thread
    m.threading.Timer, m.threading.Thread = Timer, SyncThread
    del Timer.made[:]
    try:
        relay = types.SimpleNamespace(
            voice=ClipVoice(),
            runs={},
            requests=m.Requests(),
            call=types.SimpleNamespace(active=lambda: False),
        )
        w = m.RunWatcher(relay, "r1", "s1", False, 1)
        w.stream = NoStream()
        w.stream.handed = 0
        for ev in events:
            if ev[0] == "start":
                w.progress({"tool": ev[1]})
            elif ev[0] == "done":
                w.tool_done({"tool": ev[1]})
            elif ev[0] == "fire" and Timer.made:
                t = Timer.made[ev[1] % len(Timer.made)]
                if not t.cancelled:
                    t.fn(*t.args)
            elif ev[0] == "speak":
                w.stream.handed = 1
            elif ev[0] == "idle":
                w.started -= ev[1]
                w.idle()
        return check_clips(on, relay, events, w)
    finally:
        m.threading.Timer, m.threading.Thread = real_timer, real_thread
        os.environ["IRIS_WAIT_CLIPS"] = "0"


def check_clips(on, relay, events, w):
    voice = relay.voice
    if not on and (voice.clips or voice.working or Timer.made):
        return f"IRIS_WAIT_CLIPS off, yet clips {voice.clips}, on-it {voice.working}, timers {len(Timer.made)}"
    if len(voice.clips) > 1:
        return f"{len(voice.clips)} tool clips for one run: {voice.clips}"
    if any(
        t.seconds < 1.0 for t in Timer.made
    ):  # a tool that answers within a second plays nothing
        return f"a clip timer waits {[t.seconds for t in Timer.made]}, under a second"
    return None


def test_nothing_is_said_while_a_run_works_unless_wait_clips_is_on():
    prop.forall(
        gen_waiting,
        waiting_plays_nothing_unless_asked,
        cases=300,
        name="no filler clip unless IRIS_WAIT_CLIPS=1, one tool clip at most",
        shrinks=False,
    )


def gen_tool_race(rng):
    return (
        rng.choice(TOOLS),
        rng.choice(["done-first", "fire-first", "other-done"]),
        rng.random() < 0.3,
    )


def a_tool_clip_waits_and_is_skipped_when_the_tool_ends_first(case):
    tool, order, spoke = case
    os.environ["IRIS_WAIT_CLIPS"] = "1"
    real_timer, m.threading.Timer = m.threading.Timer, Timer
    del Timer.made[:]
    try:
        relay = types.SimpleNamespace(
            voice=ClipVoice(),
            runs={},
            requests=m.Requests(),
            call=types.SimpleNamespace(active=lambda: False),
        )
        w = m.RunWatcher(relay, "r1", "s1", False, 1)
        w.stream = NoStream()
        w.progress({"tool": tool})
        if not Timer.made:
            return f"no clip timer for {tool}"
        if spoke:
            w.stream.handed = 1
        if order == "done-first":
            w.tool_done({"tool": tool})
        elif order == "other-done":
            w.tool_done({"tool": "another-tool"})
        t = Timer.made[0]
        if not t.cancelled:
            t.fn(*t.args)
        played = bool(relay.voice.clips)
        want = order != "done-first" and not spoke
        return (
            played == want
            or f"{order}, spoke={spoke}: clip played {played}, want {want}"
        )
    finally:
        m.threading.Timer = real_timer
        os.environ["IRIS_WAIT_CLIPS"] = "0"


def test_a_tool_clip_is_skipped_when_the_tool_finishes_before_its_timer():
    prop.forall(
        gen_tool_race,
        a_tool_clip_waits_and_is_skipped_when_the_tool_ends_first,
        cases=100,
        name="a tool clip is skipped when its tool ends first",
        shrinks=False,
    )


# ---- synthesis leaves nothing behind ------------------------------------------------------------
def gen_synthesis(rng):
    return (
        rng.choice(["ok", "false", "raise"]),
        rng.choice(["ok", "false", "raise"]),
        rng.random() < 0.7,
    )


def synthesis_leaves_no_file(case):
    socket_does, spawn_does, partial = case
    made = []

    def fake(does):
        def tts(text, wav):
            if partial or does == "ok":
                pathlib.Path(wav).write_bytes(b"RIFF")
                made.append(wav)
            if does == "raise":
                raise subprocess.TimeoutExpired("tts", 1)
            return does == "ok"

        return tts

    real = m.tts_via_socket, m.tts_via_spawn
    m.tts_via_socket, m.tts_via_spawn = fake(socket_does), fake(spawn_does)
    try:
        voice = m.Voice(list)
        try:
            wav, _ = voice.synthesize("hello there")
            raised = False
        except subprocess.TimeoutExpired:
            wav, raised = None, True
        left = [p for p in made if os.path.exists(p)]
        ok = socket_does == "ok" or (socket_does != "raise" and spawn_does == "ok")
        if raised or wav is None:
            return not left or f"a failed synthesis left {left}"
        return (ok and wav in made) or f"synthesis said ok ({wav}) though it failed"
    finally:
        m.tts_via_socket, m.tts_via_spawn = real
        for p in made:
            pathlib.Path(p).unlink(missing_ok=True)


def test_a_failed_or_timed_out_synthesis_removes_its_file():
    prop.forall(
        gen_synthesis,
        synthesis_leaves_no_file,
        cases=60,
        name="a failed synthesis leaves no wav behind",
        shrinks=False,
    )


# ---- posting goes through iris-matrix-send ---------------------------------------------------------
def gen_post(rng):
    text = prop.words(
        rng, ["hello", "-q", "--to", "send", "é", "MEDIA:/x", "a\nb", "$(x)"], 1, 6
    )
    return text, rng.choice([None, "/tmp/rec.wav"]), rng.choice(["notes", "work"])


def posts_are_one_matrix_send_argv(case):
    text, media, which = case
    seen = []

    def run(cmd, **kwargs):
        seen.append((list(cmd), kwargs.get("input")))
        return subprocess.CompletedProcess(cmd, 0)

    real_run, real_room, real_work = subprocess.run, m.room_id, m.WORK_ROOM_FILE
    subprocess.run, m.room_id = run, lambda: "!notes:example.org"
    m.WORK_ROOM_FILE = TMP / "work-room"
    m.WORK_ROOM_FILE.write_text("!work:example.org\n")
    try:
        voice = m.Voice(list)
        voice.post(text, media, m.WORK_ROOM if which == "work" else m.NOTES_ROOM)
        voice._post_next()
    finally:
        subprocess.run, m.room_id, m.WORK_ROOM_FILE = real_run, real_room, real_work
    room = "!work:example.org" if which == "work" else "!notes:example.org"
    # his words and the reply go on stdin, marked text-only: whatever they hold ("MEDIA:/x",
    # "-q") is neither an upload nor an option; only the recording is an argument
    send = [m.IRIS_MATRIX_SEND, "-q", "--to", f"matrix:{room}"]
    want = [([*send, "--text-only", "-"], text)]
    if media:
        want.append(([*send, f"MEDIA:{media}"], None))
    return seen == want or f"ran {seen}, want {want}"


def test_a_matrix_post_is_one_iris_matrix_send_command_never_hermes_send():
    prop.forall(
        gen_post,
        posts_are_one_matrix_send_argv,
        cases=100,
        name="a Matrix post is one iris-matrix-send argv",
        shrinks=False,
    )


# ---- a hand-over that raises never loses the request ----------------------------------------------
class Claim:
    """The request's claim on .pending, counting its releases."""

    def __init__(self):
        self.released = 0

    def release(self):
        self.released += 1


def gen_hand_over(rng):
    return rng.random() < 0.6, rng.random() < 0.5


def a_failed_hand_over_goes_to_hermes_or_frees_the_claim(case):
    over_raises, hermes_raises = case
    relay = m.Relay()
    claim, sent = Claim(), []

    def hand_over(req, answer):
        if over_raises:
            raise ValueError("a bug in the hand-over")

    def hand_to_hermes(req, text=None, model=None):
        sent.append((req.text, text, model))
        if hermes_raises:
            raise OSError("hermes down")

    relay.fast.hand_over, relay.hand_to_hermes = hand_over, hand_to_hermes
    req = m.Utterance("what is the capital of france", pend=claim)
    relay.fast.hand_over_kept(req, None)
    if not over_raises:
        return (
            not sent and not claim.released
        ) or f"nothing failed, yet {sent} and {claim.released} releases"
    if sent != [(req.text, None, None)]:
        return f"after a failed hand-over Hermes was asked {sent}, not his words"
    return (
        claim.released == (1 if hermes_raises else 0)
        or f"claim released {claim.released} times, hermes_raises={hermes_raises}"
    )


def test_a_hand_over_that_raises_sends_the_request_to_hermes_as_said_or_frees_its_claim():
    prop.forall(
        gen_hand_over,
        a_failed_hand_over_goes_to_hermes_or_frees_the_claim,
        cases=20,
        name="a failed hand-over never loses the request",
        shrinks=False,
    )


# ---- every docstring is where Python sees it -------------------------------------------------------
def definitions():
    import ast

    found = []
    for path in sorted(pathlib.Path(m.__file__).parent.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                late = [
                    s.lineno
                    for s in node.body[1:]
                    if isinstance(s, ast.Expr)
                    and isinstance(s.value, ast.Constant)
                    and isinstance(s.value.value, str)
                ]
                found.append((path.name, node.name, late))
    return found


DEFS = definitions()


def docstring_comes_first(entry):
    path, name, late = entry
    return (
        not late
        or f"{path}: {name} has a string statement after its first line (line {late[0]}), a misplaced docstring"
    )


def test_no_function_or_class_has_a_docstring_that_is_not_its_first_statement():
    assert len(DEFS) > 300, "the scan found too few definitions"
    prop.forall(
        lambda rng: rng.choice(DEFS),
        docstring_comes_first,
        cases=len(DEFS) * 2,
        name="every docstring is the first statement",
        shrinks=False,
    )


# ---- an acknowledgement the speech engine would spell out ----------------------------------------------
PHRASE_FILES = ("ack.txt", "working.txt")


def clip_phrases():
    folder = pathlib.Path(m.__file__).parent / "phrases"
    return [
        line.strip()
        for name in PHRASE_FILES
        for line in (folder / name).read_text().splitlines()
        if line.strip()
    ]


def no_word_is_spelled_out(phrase):
    for word in phrase.replace("-", "- ").split():
        letters = "".join(c for c in word.lower() if c.isalpha())
        if word.endswith("-") or (letters and not any(c in "aeiouy" for c in letters)):
            return f"{phrase!r}: {word!r} has no vowel or is hyphenated, the speech engine spells it out"
    return None


def test_no_clip_phrase_is_a_sound_the_speech_engine_spells_out():
    phrases = clip_phrases()
    assert phrases, "no phrases found"
    prop.forall(
        lambda rng: rng.choice(phrases),
        no_word_is_spelled_out,
        cases=len(phrases) * 3,
        name="clip phrases are words, not sounds",
        shrinks=False,
    )


prop.run_all(globals(), "test_prop_voice")

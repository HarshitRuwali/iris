"""The bridge line: one request-specific line said while a Hermes run works.
Run: python3 -I services/iris-voice-relay/tests/test_bridge.py (from the repo root).

When the fast tier routes a wake request to Hermes it may end its header with
" || say: <line>". If the run has produced no reply text IRIS_BRIDGE_AFTER_S after the
hand-off, the line is said once ("Checking tomorrow's calendar."). What must hold:

  - the header: the line is cut off the request, parse_header still returns two values, and
    the prompt asks for the line only while IRIS_BRIDGE_LINE is not 0;
  - the line: an answer, a promise, a number, a first-person or future sentence, a question, a
    filler ("on it", "looking into it"), more than eight words and a line that shares no word
    with what he said are all refused, and the relay then says nothing;
  - the timing: said once after the delay when no text has come; not when the reply text came
    first (also text that is still buffered from the held run); not for a held run before the
    fast tier adopts it; not for a follow-up, a weak wake in a busy room, call mode, a muted
    speaker or IRIS_BRIDGE_LINE=0; never when the fast tier gave no line;
  - the speaker: the line is queued under the run's order number, is skipped at its turn when
    the reply's first sentence is already queued, opens the follow window once spoken, and
    does not stop the reply that follows; a second request that comes while the first run
    works is a run of its own, and the first reply is still spoken when it lands.

Everything is faked: no Hermes, no fast tier model, no audio.
"""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import types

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


m = load("iris_voice_relay")
LOGS = []
m.log = LOGS.append

AFTER = 0.15  # IRIS_BRIDGE_AFTER_S in these tests


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


class Hermes:
    """A fake Hermes API. Run h<n>'s event stream waits for gates[rid] (set by a test, or
    pre-set by `reply`) and then plays scripts[rid]."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.posts, self.stops = [], []
        self.scripts, self.status, self.gates, self.ends = {}, {}, {}, {}

    def __call__(self, method, path, body=None, timeout=30):
        if method == "POST" and path == "/v1/runs":
            rid = f"h{len(self.posts) + 1}"
            self.posts.append((rid, json.loads(json.dumps(body))))
            self.gates.setdefault(rid, threading.Event())
            return {"run_id": rid}
        if method == "POST" and path.endswith("/stop"):
            self.stops.append(path.split("/")[3])
            return {"run_id": path.split("/")[3], "status": "stopping"}
        if method == "GET":
            rid = path.rsplit("/", 1)[1]
            return self.status.get(rid, {"status": "completed", "output": ""})
        raise SystemExit(f"FAIL unexpected Hermes call {method} {path}")


H = Hermes()


def fake_read_events(rid, events):
    H.gates.setdefault(rid, threading.Event()).wait(10)
    for ev in H.scripts.get(rid, []):
        events.put(ev)
    if rid in H.ends:  # the run goes on after its events, until the test ends it
        H.ends[rid].wait(10)
    events.put({"event": "relay.stream_closed"})


m.api, m.read_events = H, fake_read_events


def text(delta):
    return {"event": "message.delta", "delta": delta}


def script(rid, words, released=False):
    """Run `rid` answers `words`; its events flow once the gate is set (now when `released`)."""
    H.scripts[rid] = [text(words + " "), {"event": "run.completed"}]
    H.status[rid] = {"status": "completed", "output": words}
    H.gates.setdefault(rid, threading.Event())
    if released:
        H.gates[rid].set()


class FakeStream:
    def __init__(self, chunks):
        self.status = 200
        self.lines = [
            f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n".encode()
            for c in chunks
        ] + [b"\n", b"data: [DONE]\n"]
        self.pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def readline(self):
        if self.pos >= len(self.lines):
            return b""
        self.pos += 1
        return self.lines[self.pos - 1]


class GatedStream(FakeStream):
    def __init__(self, chunks, gate):
        super().__init__(chunks)
        self.gate = gate

    def readline(self):
        self.gate.wait(10)
        return super().readline()


class FakePost:
    def __init__(self, *streams):
        self.streams = list(streams)

    def __call__(self, url, body, timeout):
        return self.streams.pop(0)


def route(said_line):
    """The fast tier's reply: a hermes header with a bridge offer."""
    return FakeStream([f"=> hermes: {said_line}\n"])


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-bridge-test-"))
    m.SPOOL, m.NOTES = tmp / "spool", tmp / "notes"
    m.SPOOL.mkdir()
    m.NOTES.mkdir()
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
    os.environ["IRIS_BG_DIR"] = str(tmp / "background")
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")
    os.environ["IRIS_FAST_URL"] = "http://fast.test/v1/chat/completions"
    for name in ("IRIS_FAST", "IRIS_ROUTE", "IRIS_LOOKUP_MODEL", "IRIS_BUSY_WAKE_MIN"):
        os.environ.pop(name, None)
    os.environ["IRIS_WARM_SESSION"] = "0"
    os.environ["IRIS_PARALLEL_HERMES"] = "1"
    os.environ["IRIS_MEMORY_URL"] = ""
    os.environ["IRIS_BRIDGE_LINE"] = "1"  # the guard pins 0; this file is about it
    os.environ["IRIS_BRIDGE_AFTER_S"] = str(AFTER)
    m.speaker_silent = lambda: False


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


def new_relay(*streams):
    H.reset()
    r = m.Relay()
    r.watchers, r.threads = [], []
    r.fast.post = FakePost(*streams)
    r.fast.weather = lambda: ""
    r.fast.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn, daemon=True)),
        r.threads[-1].start(),
    )
    r.local.runner = forbidden
    del LOGS[:]
    return r


def join(r):
    for t in r.threads:
        t.join(10)
        check(not t.is_alive(), "a relay thread is still running")


def say_to(r, said, origin="wake", weak=False, busy=0):
    r.on_session(
        said,
        pathlib.Path("/nonexistent.wav"),
        origin=origin,
        listened=m.Listened(weak=weak, busy=busy),
    )
    join(r)


def wait_for(cond, what, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise SystemExit(f"FAIL timed out waiting for {what}")


PlainWatcher = m.RunWatcher


class Watched(PlainWatcher):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.relay.watchers.append(self)
        self.over = threading.Event()

    def run(self):
        try:
            super().run()
        finally:
            self.over.set()


m.RunWatcher = Watched


def finished(r):
    return all(w.over.is_set() for w in r.watchers) and r.runs == {} and r.held == []


def queued(r):
    return [item[1] for item in r.voice._q]


def bridged(r):
    return [line for line in LOGS if line == "bridge line said"]


def settle():
    time.sleep(AFTER * 3)  # well past the bridge delay


SAID = "check the latest alert in the homelab"
LINE = "Looking at the latest alert."
ROUTED = f"{SAID} || say: {LINE}"


# ---- the header and the prompt ---------------------------------------------------------------


def test_the_header_carries_the_line_and_parse_header_keeps_its_two_values():
    route, request, say = m.parse_header_say(f"=> hermes: {ROUTED}")
    check((route, request, say) == ("hermes", SAID, LINE), f"{(route, request, say)}")
    check(
        m.parse_header(f"=> hermes: {ROUTED}") == ("hermes", SAID), "request has no say"
    )
    check(
        m.parse_header_say("=> lookup: who won || SAY: Checking the score.")[2], "case"
    )
    check(
        m.parse_header_say("=> hermes || say: Checking the lamp.")[:2]
        == ("hermes", ""),
        "bare",
    )
    check(m.parse_header_say("=> hermes: check mail")[2] == "", "no line")
    check(
        m.parse_header_say('"=> hermes: x || say: Checking mail."')[2]
        == "Checking mail.",
        "quoted",
    )
    check(m.parse_header_say("nothing here") == ("unknown", "", ""), "unknown")


def test_the_prompt_asks_for_a_line_only_while_the_switch_is_on():
    check(m.BRIDGE_PROMPT in m.fast_prompt(""), "on: the prompt asks for a line")
    os.environ["IRIS_BRIDGE_LINE"] = "0"
    try:
        check(m.BRIDGE_PROMPT not in m.fast_prompt(""), "off: no paragraph")
    finally:
        os.environ["IRIS_BRIDGE_LINE"] = "1"
    os.environ["IRIS_ROUTE"] = "0"
    try:
        check(m.BRIDGE_PROMPT not in m.fast_prompt(""), "no header prompt, no line")
    finally:
        del os.environ["IRIS_ROUTE"]
    check(len(m.BRIDGE_PROMPT.split(" || say: ")) >= 2, "the prompt shows the syntax")
    for verb in m.BRIDGE_VERBS:
        check(verb in m.BRIDGE_PROMPT, f"the prompt names {verb}")
    check(
        "only looks something up" in m.BRIDGE_PROMPT
        and "changes something" in m.BRIDGE_PROMPT
        and "leave ' || say:' out" in m.BRIDGE_PROMPT,
        "the prompt limits the line to look-up requests",
    )
    check(
        m.BRIDGE_PROMPT not in m.fast_prompt("", bridge=False),
        "no paragraph for the phone",
    )


# ---- which lines are accepted ------------------------------------------------------------------


def test_good_lines_are_kept():
    for line, said in (
        ("Looking at the latest alert.", "check the latest alert in the homelab"),
        ("Checking tomorrow's calendar", "what's on my calendar tomorrow"),
        ('"Reading your unread mail."', "any new mail for me"),
        ("Searching the web for the score.", "look up the score of the match"),
        ("Checking the lamp status.", "is the lamp on"),
    ):
        got = m.bridge_line(line, said)
        check(got.endswith(".") and got[0].isupper(), f"{line!r} -> {got!r}")
    check(
        m.bridge_line("Checking tomorrow's calendar", "calendar tomorrow")
        == "Checking tomorrow's calendar.",
        "stop added",
    )


def test_only_look_up_verbs_start_a_line():
    for verb in m.BRIDGE_VERBS:
        line = m.bridge_line(
            f"{verb} tomorrow's calendar.", "what's on my calendar tomorrow"
        )
        check(line == f"{verb} tomorrow's calendar.", f"{verb}: {line!r}")
    check(
        set(m.BRIDGE_VERBS)
        == {
            "Checking",
            "Looking",
            "Searching",
            "Reading",
            "Finding",
            "Fetching",
            "Pulling",
        },
        f"{m.BRIDGE_VERBS}",
    )
    # the lead verb must be the whole first word
    check(
        m.bridge_line("Checkingly the calendar tomorrow.", "calendar tomorrow") == "",
        "prefix",
    )


def test_an_answer_a_promise_a_number_or_a_filler_is_refused():
    said = "what's on my calendar tomorrow"
    for bad in (
        "It is five o'clock.",  # an answer
        "You have two meetings tomorrow.",  # an answer
        "Checking tomorrow's calendar, you have two meetings.",  # an answer in the line
        "Found nothing on the calendar.",  # a result
        "Checking your calendar for 3 events.",  # a number is a result
        "I will check your calendar tomorrow.",  # first person, a promise
        "Checking your calendar, I'll be right back.",
        "I'm checking tomorrow's calendar.",
        "Going to check tomorrow's calendar.",  # no -ing lead word of work, a promise
        "Done checking tomorrow's calendar.",
        "Checking tomorrow's calendar now, one moment please.",  # too long and a stall
        "Checking it.",  # filler
        "Looking into it.",  # filler
        "Working on it.",  # filler
        "On it.",
        "Checking.",  # one word
        "",
        "Checking tomorrow's calendar?",  # a question
        "Checking the weather in Paris today for you right now.",  # nine words
        "Checking the weather.",  # shares no word with what he said
        "Checking the calendar I just opened.",  # first person
        "Friday checking tomorrow's calendar.",  # her wake word
        "=> Checking tomorrow's calendar.",
        "Checking tomorrow's calendar || and more.",
        # a noun or an adjective ending in -ing, or any verb that is not a look-up verb, is an
        # answer or a claim, never a line about the work
        "Nothing on your calendar tomorrow.",
        "Raining tomorrow afternoon.",
        "Morning standup cancelled tomorrow.",
        "Everything looks clear tomorrow.",
        "Bring tomorrow's calendar.",
        "Getting tomorrow's calendar.",
        "Evening calendar tomorrow.",
        # an action verb claims a side effect that Hermes may refuse or ask approval for
        "Deleting tomorrow's calendar events.",
        "Sending the message to Mom.",
        "Turning off the lamp.",
        "Booking the flight.",
        "Restarting the calendar sync tomorrow.",
        "Playing tomorrow's calendar.",
        "Setting a calendar reminder tomorrow.",
    ):
        check(m.bridge_line(bad, said) == "", f"{bad!r} was kept")
    check(
        m.bridge_line(
            "Checking tomorrow's calendar and then your mail and the lamp.", said
        )
        == "",
        "more than eight words",
    )
    words = len(m.bridge_line("Checking tomorrow's calendar.", said).split())
    check(words <= m.BRIDGE_MAX_WORDS, "the limit")


# ---- timing --------------------------------------------------------------------------------------


def test_the_line_is_said_once_after_the_delay_when_no_text_came():
    r = new_relay(route(ROUTED))
    script("h1", "All quiet. Nothing is firing.")
    started = time.monotonic()
    say_to(r, SAID)
    wait_for(lambda: LINE in queued(r), "the bridge line")
    check(time.monotonic() - started >= AFTER * 0.9, "said before the delay")
    check(
        len(r.held) == 0 and len(r.runs) == 1,
        f"adopted before it spoke: {r.held} {r.runs}",
    )
    settle()
    check(
        queued(r).count(LINE) == 1 and bridged(r) == ["bridge line said"],
        f"{queued(r)} {LOGS}",
    )
    check("fast: bridge line kept" in LOGS, f"{LOGS}")
    check(not any(LINE in line for line in LOGS), "the line was logged")
    H.gates["h1"].set()
    wait_for(lambda: finished(r), "the run to finish")
    check(
        queued(r) == [LINE, "All quiet.", "Nothing is firing."],
        f"the line, then the reply: {queued(r)}",
    )
    check(len(bridged(r)) == 1, "once")


def test_it_is_not_said_when_the_reply_text_came_first():
    r = new_relay(route(ROUTED))
    script("h1", "All quiet. Nothing is firing.", released=True)  # text at once
    say_to(r, SAID)
    wait_for(lambda: finished(r), "the run to finish")
    settle()
    check(queued(r) == ["All quiet.", "Nothing is firing."], f"{queued(r)}")
    check(bridged(r) == [], f"{LOGS}")


def test_it_is_not_said_when_text_arrives_before_the_delay_but_the_run_goes_on():
    r = new_relay(route(ROUTED))
    H.scripts["h1"] = [text("Let me look. ")]  # no end yet: the run goes on
    H.status["h1"] = {"status": "completed", "output": "Let me look."}
    H.gates["h1"] = threading.Event()
    H.ends["h1"] = threading.Event()
    say_to(r, SAID)
    H.gates["h1"].set()
    wait_for(lambda: "Let me look." in queued(r), "the first sentence")
    settle()
    check(queued(r) == ["Let me look."] and bridged(r) == [], f"{queued(r)} {LOGS}")
    H.ends["h1"].set()
    wait_for(lambda: finished(r), "the run to finish")


def test_it_is_not_said_for_a_held_run_before_it_is_adopted():
    gate = threading.Event()
    r = new_relay(GatedStream([f"=> hermes: {ROUTED}\n"], gate))
    script("h1", "All quiet.")
    r.on_session(SAID, pathlib.Path("/x.wav"), origin="wake")
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    settle()  # the fast tier is still deciding: the run is held
    check(
        len(r.held) == 1 and queued(r) == [] and bridged(r) == [], f"{queued(r)} {LOGS}"
    )
    gate.set()
    join(r)
    wait_for(lambda: LINE in queued(r), "the line after adoption")
    H.gates["h1"].set()
    wait_for(lambda: finished(r), "the run to finish")


def test_a_stopped_held_run_says_nothing():
    r = new_relay(FakeStream(["=> answer\nIt is four."]))
    script("h1", "Wrong held reply.")
    say_to(r, "what is two plus two")
    settle()
    check(H.stops == ["h1"] and bridged(r) == [], f"{H.stops} {LOGS}")
    check(queued(r) == ["It is four."], f"{queued(r)}")
    H.gates["h1"].set()


def test_it_is_said_for_a_normal_run_too():
    """No held run (IRIS_PARALLEL_HERMES=0): the run starts after the decision and the
    delay counts from there."""
    os.environ["IRIS_PARALLEL_HERMES"] = "0"
    try:
        r = new_relay(route(ROUTED))
        script("h1", "All quiet.")
        say_to(r, SAID)
        wait_for(lambda: LINE in queued(r), "the bridge line")
        H.gates["h1"].set()
        wait_for(lambda: finished(r), "the run to finish")
        check(queued(r) == [LINE, "All quiet."], f"{queued(r)}")
    finally:
        os.environ["IRIS_PARALLEL_HERMES"] = "1"


def test_it_is_not_said_in_the_excluded_cases():
    cases = []
    cases.append(("a follow-up", lambda r: say_to(r, SAID, origin="follow")))
    cases.append(
        ("a weak wake in a busy room", lambda r: say_to(r, SAID, weak=True, busy=5))
    )

    def call_mode(r):
        r.voice.call.active = lambda: True
        say_to(r, SAID)

    cases.append(("call mode", call_mode))

    def muted(r):
        m.speaker_silent = lambda: True
        say_to(r, SAID)

    cases.append(("a muted speaker", muted))

    def switched_off(r):
        os.environ["IRIS_BRIDGE_LINE"] = "0"
        say_to(r, SAID)

    cases.append(("IRIS_BRIDGE_LINE=0", switched_off))
    for label, run in cases:
        sandbox()
        r = new_relay(route(ROUTED))
        script("h1", "All quiet.")
        try:
            run(r)
            settle()
            check(len(H.posts) >= 1, f"{label}: the request still went to Hermes")
            check(bridged(r) == [], f"{label}: {LOGS}")
            check(not any(LINE in t for t in queued(r)), f"{label}: {queued(r)}")
        finally:
            H.gates.get("h1", threading.Event()).set()
            os.environ["IRIS_BRIDGE_LINE"] = "1"
            m.speaker_silent = lambda: False


def test_it_is_not_said_when_the_fast_tier_gave_no_line_or_a_refused_one():
    for label, header in (
        ("no line", f"=> hermes: {SAID}\n"),
        ("an answer", f"=> hermes: {SAID} || say: It is all quiet.\n"),
        (
            "too long",
            f"=> hermes: {SAID} || say: Looking at the latest alert in the homelab right now please.\n",
        ),
        (
            "a promise",
            f"=> hermes: {SAID} || say: Looking at the latest alert, I will tell you.\n",
        ),
    ):
        r = new_relay(FakeStream([header]))
        script("h1", "All quiet.")
        say_to(r, SAID)
        settle()
        check(bridged(r) == [] and queued(r) == [], f"{label}: {queued(r)} {LOGS}")
        if label != "no line":
            check("fast: bridge line refused" in LOGS, f"{label}: {LOGS}")
        H.gates["h1"].set()
        wait_for(lambda r=r: finished(r), "the run to finish")
        check(queued(r) == ["All quiet."], f"{label}: {queued(r)}")
    # the fast tier did not run at all: nothing is invented
    os.environ["IRIS_FAST"] = "0"
    try:
        r = new_relay()
        script("h1", "All quiet.")
        say_to(r, SAID)
        settle()
        check(bridged(r) == [] and queued(r) == [], f"{queued(r)} {LOGS}")
        H.gates["h1"].set()
        wait_for(lambda: finished(r), "the run to finish")
    finally:
        del os.environ["IRIS_FAST"]


def test_bridge_allowed_reads_the_request():
    ok = m.Utterance(SAID, "wake", bridge=m.Bridge(LINE))
    check(m.bridge_allowed(ok), "a wake request with a line")
    check(not m.bridge_allowed(None), "no request")
    check(not m.bridge_allowed(m.Utterance(SAID, "wake")), "no line")
    check(not m.bridge_allowed(ok._replace(origin="follow")), "a follow-up")
    check(
        not m.bridge_allowed(ok._replace(weak=True, busy=9)), "a weak wake, busy room"
    )
    # a session a local model judged was meant for her (a field of the wake-free listener, not
    # of every build): the line is not said, and a request without the field counts as not judged
    judged = types.SimpleNamespace(
        bridge=ok.bridge, origin="wake", weak_busy=lambda: False, judged=True
    )
    check(not m.bridge_allowed(judged), "a judged session")
    judged.judged = False
    check(m.bridge_allowed(judged), "a session that was not judged")
    os.environ["IRIS_BRIDGE_LINE"] = "0"
    try:
        check(not m.bridge_allowed(ok), "switched off")
    finally:
        os.environ["IRIS_BRIDGE_LINE"] = "1"


def approval_run(rid="h1"):
    """Run `rid` asks for an approval and then waits for him."""
    H.scripts[rid] = [{"event": "approval.request", "description": "restart the proxy"}]
    H.status[rid] = {"status": "completed", "output": "Done."}
    H.ends[rid] = threading.Event()
    H.gates.setdefault(rid, threading.Event())


def test_no_line_after_an_approval_question_direct():
    os.environ["IRIS_PARALLEL_HERMES"] = "0"
    try:
        r = new_relay(route(ROUTED))
        approval_run()
        H.gates["h1"].set()
        say_to(r, SAID)
        wait_for(lambda: len(r.questions) == 1, "the approval question")
        settle()
        check(bridged(r) == [], f"{LOGS}")
        check(not any(t == LINE for t in queued(r)), f"{queued(r)}")
        check(
            any("approval" in t for t in queued(r)),
            f"the question is asked: {queued(r)}",
        )
        H.ends["h1"].set()
    finally:
        os.environ["IRIS_PARALLEL_HERMES"] = "1"


def test_no_line_after_an_approval_question_replayed_at_adoption():
    gate = threading.Event()
    r = new_relay(GatedStream([f"=> hermes: {ROUTED}\n"], gate))
    approval_run()
    H.gates["h1"].set()  # the held run asks while the fast tier still decides
    r.on_session(SAID, pathlib.Path("/x.wav"), origin="wake")
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    time.sleep(0.2)  # the approval request is in the buffer
    check(queued(r) == [] and r.questions == [], "nothing reaches him while held")
    gate.set()
    join(r)
    wait_for(lambda: len(r.questions) == 1, "the approval asked on adoption")
    settle()
    check(bridged(r) == [] and LINE not in queued(r), f"{queued(r)} {LOGS}")
    H.ends["h1"].set()


def test_an_ignore_after_a_played_line_is_answered_with_the_not_caught_line():
    for played, expect in ((True, [LINE, m.NOT_CAUGHT]), (False, [LINE])):
        r = new_relay(route(ROUTED))
        script("h1", "[IGNORE]")
        say_to(r, SAID)
        wait_for(lambda r=r: LINE in queued(r), "the bridge line")
        item = next(it for it in r.voice._q if it[1] == LINE)
        if played:
            item[3].on_audio(0.1)  # the speaker started it
            check(item[3].played, "played is recorded")
        H.gates["h1"].set()
        wait_for(lambda r=r: finished(r), "the run to finish")
        got = [t for t in queued(r) if t in (LINE, m.NOT_CAUGHT)]
        check(got == expect, f"played={played}: {queued(r)}")
        if not played:
            check(item[3].cut, "an unplayed line is skipped once the run was ignored")


def test_a_line_waiting_behind_another_item_is_skipped_when_the_run_ends_done():
    r = new_relay(route(ROUTED))
    script("h1", "Done.")
    say_to(r, SAID)
    wait_for(lambda: LINE in queued(r), "the bridge line")
    item = next(it for it in r.voice._q if it[1] == LINE)
    check(not item[3].cut and not r.voice._skipped(item), "fresh while the run works")
    H.gates["h1"].set()
    wait_for(lambda: finished(r), "the run to finish")
    check(queued(r) == [LINE], f"'Done.' is not spoken: {queued(r)}")
    check(
        item[3].cut and r.voice._skipped(item), "the line is stale once the run is over"
    )


def test_a_line_is_stale_when_the_reply_is_too_late_to_speak():
    stream = m.ReplyStream(m.Relay(), "h9", 1, t0=time.time() - 10_000)
    check(stream.late() and m.BridgeMark(stream).cut, "late")
    check(not m.BridgeMark(m.ReplyStream(m.Relay(), "h9", 1)).cut, "fresh")


def test_held_back_text_counts_as_the_reply_having_begun():
    """The first delta came ("[IGN" may be [IGNORE], held until the run ends) but nothing
    is queued yet: no line."""
    for first in ("[IGN", "Hm"):  # also text under MIN_STREAM_CHARS
        r = new_relay(route(ROUTED))
        H.scripts["h1"] = [text(first)]
        H.status["h1"] = {"status": "completed", "output": "[IGNORE]"}
        H.gates["h1"] = threading.Event()
        H.ends["h1"] = threading.Event()
        say_to(r, SAID)
        H.gates["h1"].set()
        time.sleep(0.05)
        check(queued(r) == [], f"{first!r}: text is held back: {queued(r)}")
        settle()
        check(bridged(r) == [] and queued(r) == [], f"{first!r}: {queued(r)} {LOGS}")
        H.ends["h1"].set()
        wait_for(lambda r=r: finished(r), "the run to finish")


def test_a_bridge_line_is_never_posted_to_the_room():
    r = m.Relay()
    stream = m.ReplyStream(r, "h9", 1)
    m.speaker_silent = lambda: True
    try:
        r.voice._note_unposted(LINE, m.BridgeMark(stream))
        check(r.voice._posts.empty(), "a bridge line was posted")
        r.voice._note_unposted("Some other line.", None)
        check(
            not r.voice._posts.empty(),
            "a plain line is posted when the speaker is muted",
        )
    finally:
        m.speaker_silent = lambda: False


def test_no_on_it_clip_after_a_bridge_line():
    os.environ["IRIS_WAIT_CLIPS"] = "1"
    plain = m.WORKING_AFTER_S
    m.WORKING_AFTER_S = 0.4
    played = []
    try:
        r = new_relay(route(ROUTED))
        r.voice.play_working = lambda: played.append("on it")
        script("h1", "All quiet.")
        say_to(r, SAID)
        wait_for(lambda: LINE in queued(r), "the bridge line")
        time.sleep(
            1.6
        )  # past WORKING_AFTER_S and a watcher pass (it wakes every second)
        check(played == [], f"the generic clip followed the line: {played}")
        H.gates["h1"].set()
        wait_for(lambda: finished(r), "the run to finish")
        # control: without a line the clip still plays
        r = new_relay(FakeStream(["=> hermes\n"]))
        r.voice.play_working = lambda: played.append("on it")
        script("h1", "All quiet.")
        say_to(r, SAID)
        time.sleep(1.6)
        check(played == ["on it"], f"the clip still plays without a line: {played}")
        H.gates["h1"].set()
        wait_for(lambda: finished(r), "the run to finish")
    finally:
        m.WORKING_AFTER_S = plain
        os.environ["IRIS_WAIT_CLIPS"] = "0"


def test_the_line_is_said_at_most_once_per_request():
    bridge = m.Bridge(LINE)
    check(bridge.take() and not bridge.take() and not bridge.take(), "take is once")
    # a retried run (a lookup that failed and starts again) shares the request's bridge
    r = new_relay(route(ROUTED))
    script("h1", "All quiet.")
    say_to(r, SAID)
    wait_for(lambda: LINE in queued(r), "the bridge line")
    req = r.watchers[0].req
    check(req.bridge is not None and req.bridge.used, "the request's bridge is used up")
    watcher = r.watchers[0]
    watcher.say_bridge()  # a second timer firing for the same request
    check(queued(r).count(LINE) == 1, f"{queued(r)}")
    H.gates["h1"].set()
    wait_for(lambda: finished(r), "the run to finish")


# ---- the speaker -----------------------------------------------------------------------------------


def test_the_line_opens_the_follow_window_and_is_skipped_once_the_reply_began():
    r = new_relay(route(ROUTED))
    script("h1", "All quiet.")
    say_to(r, SAID)
    wait_for(lambda: LINE in queued(r), "the bridge line")
    item = next(it for it in r.voice._q if it[1] == LINE)
    seq, _, question, owner, _ = item
    check(question is None and isinstance(owner, m.BridgeMark), f"{item}")
    check(seq == min(r.runs[k]["seq"] for k in r.runs), "queued under the run's number")
    check(not owner.cut, "nothing else said yet")
    # spoken: the follow window opens like after any line
    m.FOLLOW.unlink(missing_ok=True)
    owner.spoken(False)
    check(m.FOLLOW.exists(), "the follow window opens after the line")
    # the same line, when the reply has begun by its turn, is skipped and opens nothing
    m.FOLLOW.unlink(missing_ok=True)
    stream = owner.stream
    owner2 = m.BridgeMark(stream)
    stream.feed(
        "All quiet right now. "
    )  # the reply's first sentence is handed to the speaker
    check(stream.handed >= 1 and owner2.cut, "the line is stale once the reply began")
    owner2.spoken(False)
    check(not m.FOLLOW.exists(), "a skipped line opens no window")
    H.gates["h1"].set()
    wait_for(lambda: finished(r), "the run to finish")


def test_a_second_request_runs_in_parallel_and_the_first_reply_is_still_spoken():
    r = new_relay(route(ROUTED), route("what is on my calendar tomorrow"))
    script("h1", "All quiet.")
    script("h2", "Nothing tomorrow.")
    say_to(r, SAID)
    wait_for(lambda: LINE in queued(r), "the bridge line")
    # the line is said, the first run still works: he asks something else
    say_to(r, "what is on my calendar tomorrow")
    wait_for(lambda: len(H.posts) == 2, "the second run")
    check(len(r.runs) + len(r.held) == 2, f"two runs in parallel: {r.runs} {r.held}")
    H.gates["h2"].set()
    wait_for(lambda: "Nothing tomorrow." in queued(r), "the second reply")
    H.gates["h1"].set()
    wait_for(lambda: finished(r), "both runs to finish")
    check("All quiet." in queued(r), f"the first reply is still spoken: {queued(r)}")
    first = next(it for it in r.voice._q if it[1] == "All quiet.")
    second = next(it for it in r.voice._q if it[1] == "Nothing tomorrow.")
    bridge = next(it for it in r.voice._q if it[1] == LINE)
    check(bridge[0] == first[0] < second[0], f"request order: {r.voice._q}")
    check(sum(1 for it in r.voice._q if it[1] == LINE) == 1, "one bridge line only")
    check(len(bridged(r)) == 1, f"{LOGS}")


def run(*tests):
    for test in tests:
        sandbox()
        test()


run(
    test_the_header_carries_the_line_and_parse_header_keeps_its_two_values,
    test_the_prompt_asks_for_a_line_only_while_the_switch_is_on,
    test_good_lines_are_kept,
    test_an_answer_a_promise_a_number_or_a_filler_is_refused,
    test_the_line_is_said_once_after_the_delay_when_no_text_came,
    test_it_is_not_said_when_the_reply_text_came_first,
    test_it_is_not_said_when_text_arrives_before_the_delay_but_the_run_goes_on,
    test_it_is_not_said_for_a_held_run_before_it_is_adopted,
    test_a_stopped_held_run_says_nothing,
    test_it_is_said_for_a_normal_run_too,
    test_it_is_not_said_in_the_excluded_cases,
    test_it_is_not_said_when_the_fast_tier_gave_no_line_or_a_refused_one,
    test_only_look_up_verbs_start_a_line,
    test_bridge_allowed_reads_the_request,
    test_no_line_after_an_approval_question_direct,
    test_no_line_after_an_approval_question_replayed_at_adoption,
    test_an_ignore_after_a_played_line_is_answered_with_the_not_caught_line,
    test_a_line_waiting_behind_another_item_is_skipped_when_the_run_ends_done,
    test_a_line_is_stale_when_the_reply_is_too_late_to_speak,
    test_held_back_text_counts_as_the_reply_having_begun,
    test_a_bridge_line_is_never_posted_to_the_room,
    test_no_on_it_clip_after_a_bridge_line,
    test_the_line_is_said_at_most_once_per_request,
    test_the_line_opens_the_follow_window_and_is_skipped_once_the_reply_began,
    test_a_second_request_runs_in_parallel_and_the_first_reply_is_still_spoken,
)
print(
    "ok: the bridge line (header, checks, timing, excluded cases, once, follow window, "
    "parallel requests)"
)

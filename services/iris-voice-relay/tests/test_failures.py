"""Failures that must not be hidden or misreported.
Run: python3 -I services/iris-voice-relay/tests/test_failures.py [test name ...] (from the
repo root; with names it runs only those).

A refused answer to a Hermes approval is said in one line, and the question is closed or
asked again by what the gateway still holds. "Sorry, something went wrong reaching Hermes."
is for a gateway or network error only; a bad spool file or a bug in the relay says "Sorry,
something went wrong." and is logged with its traceback. A fast tier hand-over that raises
still gets the request to Hermes and never strands its claim on .pending. A failed
synthesis leaves no file in /dev/shm. Every function has its docstring where Python looks
for it. Everything is stubbed: no Hermes, no synthesiser, no audio; only files in a
temporary directory (and the empty or partial wav the synthesis stubs write).
"""

import ast
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.error

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker

RELAY_DIR = pathlib.Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, RELAY_DIR / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load("iris_voice_relay")
LOGS = []
m.log = LOGS.append
WAV = pathlib.Path("/nonexistent.wav")
GATEWAY_LINE = "Sorry, something went wrong reaching Hermes."
PLAIN_LINE = "Sorry, something went wrong."
APPROVAL_LINE = "That did not go through."


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-failures-test-"))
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
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")  # never a real synthesiser
    return tmp


class Gateway:
    """A fake Hermes API (m.api): records every call and raises what `errors` holds, one per
    call, before it answers."""

    def __init__(self):
        self.calls, self.errors = [], []

    def __call__(self, method, path, body=None, timeout=30):
        self.calls.append((method, path, body))
        if self.errors:
            raise self.errors.pop(0)
        return {"run_id": f"h{len(self.calls)}"}


G = Gateway()
m.api = G


class NoWatcher:
    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


m.RunWatcher = NoWatcher


def new_relay():
    r = m.Relay()
    G.calls.clear()
    G.errors.clear()
    del LOGS[:]
    return r


def queued(r):
    return [item[1] for item in r.voice._q]


def http_error(code):
    return urllib.error.HTTPError("http://gateway.test/", code, "refused", {}, None)


def open_approval(r):
    """An approval question of run r7 that has been said, so a yes or no can answer it."""
    q = m.new_question("approval", "r7", "s7", "Hermes needs your approval. Yes or no?")
    r.add_question(q)
    q["spoken_at"] = time.time() - 1
    return q


def hear(r, text):
    r.on_session(text, WAV)


def yes_goes_through(r):
    """Say yes and let its grace window pass."""
    hear(r, "Yes.")
    r.pending_yes["due"] = time.time() - 1
    r.flush_pending()


def test_a_refused_yes_is_said_and_the_question_follows_the_gateway():
    # 409: the approval is not pending any more (it timed out as a deny, or was answered):
    # nothing is left to answer, so the question stays closed
    r = new_relay()
    q = open_approval(r)
    G.errors.append(http_error(409))
    yes_goes_through(r)
    check(queued(r) == [APPROVAL_LINE], f"409: said {queued(r)}")
    check(r.questions == [] and q["closed"], f"409: left open {r.questions}")
    check(
        G.calls == [("POST", "/v1/runs/r7/approval", {"choice": "once"})], f"{G.calls}"
    )
    # 500: the gateway failed and still holds the approval: asked again, and the next yes
    # is tried again
    r = new_relay()
    q = open_approval(r)
    G.errors.append(http_error(500))
    yes_goes_through(r)
    check(queued(r) == [APPROVAL_LINE], f"500: said {queued(r)}")
    check(r.questions == [q] and not q["closed"], f"500: not asked again {r.questions}")
    check(r.voice._q[-1][2] is q, "the line did not carry the question (mic not armed)")
    yes_goes_through(r)
    check([c[2] for c in G.calls] == [{"choice": "once"}] * 2, f"{G.calls}")
    check(r.questions == [] and queued(r) == [APPROVAL_LINE], f"{queued(r)}")
    # a refused no: said, and nothing to ask again (the approval lapses as a deny itself)
    r = new_relay()
    open_approval(r)
    G.errors.append(http_error(500))
    hear(r, "No.")
    check(queued(r) == [APPROVAL_LINE] and r.questions == [], f"no: {queued(r)}")
    # a lapse is silent, as before: nothing was said to him, so nothing is told
    r = new_relay()
    q = open_approval(r)
    q["spoken_at"] = time.time() - m.YESNO_LAPSE_S - 5
    G.errors.append(http_error(500))
    with r.lock:
        r.expire_questions()
    check(queued(r) == [] and r.questions == [], f"lapse: {queued(r)}")
    check(any("approval post failed" in line for line in LOGS), f"{LOGS}")


def spool(r, content):
    path = m.SPOOL / "1700000000001.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def test_the_failure_line_names_hermes_only_for_a_gateway_error():
    # a spool file that is no JSON: a local problem
    r = new_relay()
    r.take_job(spool(r, "{not json"))
    check(queued(r) == [PLAIN_LINE], f"bad json: {queued(r)}")
    check(any("Traceback" in line for line in LOGS), f"no traceback in {LOGS}")
    # the same step failing on the gateway
    for exc in (
        urllib.error.URLError("refused"),
        http_error(502),
        ConnectionRefusedError("no"),
        TimeoutError("slow"),
    ):
        r = new_relay()
        r.on_session = lambda *a, exc=exc, **kw: (_ for _ in ()).throw(exc)
        r.take_job(spool(r, {"text": "hello there", "audio": "x.wav"}))
        check(queued(r) == [GATEWAY_LINE], f"{type(exc).__name__}: {queued(r)}")
        check(not any("Traceback" in line for line in LOGS), f"{LOGS}")
    # a bug in the relay while handling a session
    r = new_relay()
    r.on_session = lambda *a, **kw: 1 / 0
    r.take_job(spool(r, {"text": "hello there", "audio": "x.wav"}))
    check(queued(r) == [PLAIN_LINE], f"bug: {queued(r)}")
    check(any("ZeroDivisionError" in line for line in LOGS), f"{LOGS}")
    # the serve loop's steps
    for exc, line in (
        (ValueError("bad"), PLAIN_LINE),
        (urllib.error.URLError("down"), GATEWAY_LINE),
    ):
        r = new_relay()
        r.housekeeping(lambda exc=exc: (_ for _ in ()).throw(exc))
        check(queued(r) == [line], f"{type(exc).__name__}: {queued(r)}")
    # starting the run for a request the fast tier declined
    for exc, line in (
        (ZeroDivisionError("bug"), PLAIN_LINE),
        (urllib.error.URLError("down"), GATEWAY_LINE),
    ):
        r = new_relay()
        r.start_run = lambda *a, exc=exc, **kw: (_ for _ in ()).throw(exc)
        pend = r.pending.claim()
        r.hand_to_hermes(m.Utterance("what is up", "wake", WAV, None, pend=pend))
        check(queued(r) == [line], f"{type(exc).__name__}: {queued(r)}")
        check(r.pending.tokens == set(), "the claim on .pending was kept")


def test_a_hand_over_that_raises_still_sends_the_request_to_hermes():
    # the model gave no answer and hand_over fails: Hermes gets his words
    r = new_relay()
    r.fast.decide = lambda req, history, answer: False

    def broken(req, answer):
        raise KeyError("a bug in hand_over")

    r.fast.hand_over = broken
    pend = r.pending.claim()
    req = m.Utterance("check the alerts", "wake", WAV, None, pend=pend)
    r.fast.answer(req, [])  # raised out of the thread before
    posts = [c for c in G.calls if c[:2] == ("POST", "/v1/runs")]
    check(len(posts) == 1 and posts[0][2]["input"] == "check the alerts", f"{G.calls}")
    check(any("hand over failed: KeyError" in line for line in LOGS), f"{LOGS}")
    # and when Hermes is down too, the claim is released at once, not by the sweep
    r = new_relay()
    r.fast.decide = lambda req, history, answer: False
    r.fast.hand_over = broken
    pend = r.pending.claim()
    req = m.Utterance("check the alerts", "wake", WAV, None, pend=pend)
    G.errors.extend([urllib.error.URLError("down")] * 3)
    r.fast.answer(req, [])
    check(r.pending.tokens == set(), f"claim held: {r.pending.tokens}")
    check(queued(r) == [GATEWAY_LINE], f"{queued(r)}")


def test_a_failed_synthesis_leaves_no_file():
    r = new_relay()
    made = []
    real_socket, real_spawn = m.tts_via_socket, m.tts_via_spawn

    def partial(text, wav):
        made.append(wav)
        pathlib.Path(wav).write_bytes(b"RIFF")  # what a synthesiser that died leaves
        return False

    def timeout(text, wav):
        made.append(wav)
        pathlib.Path(wav).write_bytes(b"RIFF")
        raise subprocess.TimeoutExpired("iris-tts", 120)

    def fine(text, wav):
        made.append(wav)
        pathlib.Path(wav).write_bytes(b"RIFF")
        return True

    try:
        m.tts_via_socket = lambda text, wav: False
        m.tts_via_spawn = partial
        wav, seconds = r.voice.synthesize("hello there")
        check(wav is None and seconds >= 0, f"{wav}")
        check(not pathlib.Path(made[-1]).exists(), "a failed synthesis left its file")
        m.tts_via_spawn = timeout
        raised = []
        try:
            r.voice.synthesize("hello there")
        except subprocess.TimeoutExpired as e:
            raised.append(e)
        check(len(raised) == 1, "the timeout was swallowed or never raised")
        check(
            not pathlib.Path(made[-1]).exists(), "a timed out synthesis left its file"
        )
        m.tts_via_spawn = (
            fine  # the file of a good one is the caller's to play and delete
        )
        wav, _ = r.voice.synthesize("hello there")
        check(wav == made[-1] and pathlib.Path(wav).exists(), "a good file was removed")
        pathlib.Path(wav).unlink()
    finally:
        m.tts_via_socket, m.tts_via_spawn = real_socket, real_spawn
        for path in made:
            pathlib.Path(path).unlink(missing_ok=True)


def misplaced_docstrings(path):
    """(function or class, line) of every bare string statement that is not the first
    statement of its body: text meant as a docstring that Python does not see as one."""
    found = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for i, stmt in enumerate(node.body[1:], 1):
                is_text = isinstance(stmt, ast.Expr) and isinstance(
                    stmt.value, ast.Constant
                )
                if is_text and isinstance(stmt.value.value, str):
                    found.append((node.name, stmt.lineno))
    return found


def test_every_docstring_is_where_python_sees_it():
    check(m.Relay.hand_to_hermes.__doc__, "hand_to_hermes has no docstring")
    for path in sorted(RELAY_DIR.glob("*.py")):
        check(
            misplaced_docstrings(path) == [],
            f"{path.name}: {misplaced_docstrings(path)}",
        )
    sample = pathlib.Path(tempfile.mkdtemp(prefix="iris-doc-")) / "sample.py"
    sample.write_text('def f():\n    x = 1\n    """not a docstring"""\n')
    check(misplaced_docstrings(sample) == [("f", 3)], "the scan misses a misplaced one")


TESTS = [
    test_a_refused_yes_is_said_and_the_question_follows_the_gateway,
    test_the_failure_line_names_hermes_only_for_a_gateway_error,
    test_a_hand_over_that_raises_still_sends_the_request_to_hermes,
    test_a_failed_synthesis_leaves_no_file,
    test_every_docstring_is_where_python_sees_it,
]

sandbox()
wanted = sys.argv[1:]
for test in TESTS:
    if not wanted or test.__name__ in wanted:
        test()
print(
    "ok: failures are said once and by their kind, nothing is stranded or left behind"
)

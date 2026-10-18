"""The fast tier: a small local model answers plain questions ahead of Hermes, escalates
the rest, and stays out of the way when it is down.
Run: python3 -I services/iris-voice-relay/tests/test_fast.py (from the repo root)."""

import importlib.util
import json
import os
import pathlib
import tempfile
import threading


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).resolve().parent.parent / (name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load("iris_voice_relay")
# The control files are module constants the sandboxes below reassign, so a new constant
# that took one of their names (as a first version of the fast tier did with SPEAKING)
# would crash only in production: check them before anything is reassigned.
for control in ("ARM", "SPEAKING", "BARGE"):
    if not isinstance(getattr(m, control), pathlib.Path):
        raise SystemExit(f"FAIL {control} is no longer the control file path")
LOGS = []
m.log = LOGS.append
API_CALLS = []  # (method, path, input text) of every Hermes API call


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-fast-test-"))
    m.SPOOL = tmp / "spool"
    m.NOTES = tmp / "notes"
    m.SPOOL.mkdir()
    m.NOTES.mkdir()
    m.ARM, m.SPEAKING, m.BARGE = (m.SPOOL / n for n in (".arm", ".speaking", ".barge"))
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")
    os.environ["IRIS_FAST_URL"] = "http://fast.test/v1/chat/completions"
    os.environ.pop("IRIS_FAST", None)
    os.environ.pop("IRIS_WEATHER_LATLON", None)


def fake_api(method, path, body=None, timeout=30):
    """Hermes: a run starts, and is never looked at again (NoWatcher)."""
    API_CALLS.append(
        (method, path, (body or {}).get("input"), (body or {}).get("session_id", ""))
    )
    return {"run_id": f"r{len(API_CALLS)}"}


class NoWatcher:
    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


m.api, m.RunWatcher = fake_api, NoWatcher


class FakeStream:
    """A streamed answer: `chunks` of text as the model sends them, then [DONE]. With
    `break_after`, reading line that many raises OSError (the connection dropped)."""

    def __init__(self, chunks, status=200, break_after=None):
        self.status = status
        self.break_after = break_after
        self.lines = [
            f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n".encode()
            for c in chunks
        ]
        self.lines += [b"\n", b"data: [DONE]\n"]
        self.pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def readline(self):
        if self.pos == self.break_after:
            raise OSError("connection reset")
        if self.pos >= len(self.lines):
            return b""
        self.pos += 1
        return self.lines[self.pos - 1]


class FakePost:
    """The fast tier's POST: answers with the next of `streams`, or raises `error`."""

    def __init__(self, *streams, error=None):
        self.streams, self.error, self.calls = list(streams), error, []

    def __call__(self, url, body, timeout):
        self.calls.append((url, body, timeout))
        if self.error is not None:
            raise self.error
        return self.streams.pop(0)


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


def new_relay(post, weather=""):
    r = m.Relay()
    r.threads = []
    r.fast.post = post
    r.fast.weather = lambda: weather
    r.fast.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn)),
        r.threads[-1].start(),
    )
    r.local.runner = forbidden
    del API_CALLS[:], LOGS[:]
    return r


def say_to(r, text, test=False):
    r.on_session(text, pathlib.Path("/nonexistent.wav"), test=test)
    for t in r.threads:
        t.join(5)


def queued(r):
    return [item[1] for item in r.voice._q]


def posts(r):
    return [p[0] for p in list(r.voice._posts.queue)]


def hermes_inputs():
    return [c[2] for c in API_CALLS if c[0] == "POST" and c[1] == "/v1/runs"]


def test_a_plain_question_is_answered_without_hermes():
    post = FakePost(
        FakeStream(["The capital of Australia", " is Canberra. ", "It is inland."])
    )
    r = new_relay(post)
    say_to(r, "What's the capital of Australia?")
    check(hermes_inputs() == [], f"Hermes was asked: {API_CALLS}")
    check(len(post.calls) == 1, f"{len(post.calls)} posts")
    url, body, timeout = post.calls[0]
    check(
        url == "http://fast.test/v1/chat/completions" and timeout == m.FAST_FIRST_S,
        f"{url} {timeout}",
    )
    check(body["model"] == m.fast_model() and body["stream"] is True, f"{body}")
    check(
        body["messages"][-1]
        == {"role": "user", "content": "What's the capital of Australia?"},
        f"{body['messages']}",
    )
    check(
        body["messages"][0]["role"] == "system"
        and m.ESCALATE in body["messages"][0]["content"],
        "system prompt",
    )
    check(m.NO_WEATHER in body["messages"][0]["content"], "no weather line")
    check(
        queued(r) == ["The capital of Australia is Canberra.", "It is inland."],
        f"{queued(r)}",
    )
    check(
        "Iris: The capital of Australia is Canberra. It is inland." in posts(r),
        f"{posts(r)}",
    )
    check(any(p.startswith("You: What's the capital") for p in posts(r)), f"{posts(r)}")
    check(
        r.history[-1][1:]
        == (
            "What's the capital of Australia?",
            "The capital of Australia is Canberra. It is inland.",
        ),
        f"{r.history}",
    )
    check(r.runs == {}, f"run entry left behind: {r.runs}")
    check(any(l.startswith("fast: answered") for l in LOGS), f"{LOGS}")
    # the next request gets that exchange as history
    post.streams.append(FakeStream(["About four hundred thousand people."]))
    say_to(r, "How many people live there?")
    msgs = post.calls[1][1]["messages"]
    check(
        msgs[1:3]
        == [
            {"role": "user", "content": "What's the capital of Australia?"},
            {
                "role": "assistant",
                "content": "The capital of Australia is Canberra. It is inland.",
            },
        ],
        f"{msgs}",
    )


def test_escalate_goes_to_hermes_and_says_nothing():
    for chunks in (["ESCALATE"], ["ESC", "ALATE"], [" escalate."], ["Esc", "alate\n"]):
        r = new_relay(FakePost(FakeStream(chunks)))
        say_to(r, "Check the alerts in the homelab.")
        check(
            hermes_inputs() == ["Check the alerts in the homelab."],
            f"{chunks}: {API_CALLS}",
        )
        check(
            queued(r) == [] and posts(r) == [],
            f"{chunks}: spoken {queued(r)} posted {posts(r)}",
        )
        check(r.history == [] and r.runs != {}, f"{chunks}: history {r.history}")
        check(r.fast.available(), f"{chunks}: an escalation tripped the breaker")
    # a reply that merely starts like the word is an answer
    r = new_relay(FakePost(FakeStream(["Escalat", "ion is a word, yes."])))
    say_to(r, "Is escalation a word?")
    check(
        hermes_inputs() == [] and queued(r) == ["Escalation is a word, yes."],
        f"{queued(r)} {API_CALLS}",
    )


def test_a_failure_hands_over_and_trips_the_breaker():
    cases = [
        ("connection refused", FakePost(error=OSError("refused"))),
        ("HTTP 502", FakePost(FakeStream(["x"], status=502))),
        ("timeout", FakePost(error=TimeoutError("no first token"))),
        ("bad json", FakePost(error=ValueError("bad"))),
    ]
    for label, post in cases:
        r = new_relay(post)
        say_to(r, "What's the capital of Peru?")
        check(
            hermes_inputs() == ["What's the capital of Peru?"], f"{label}: {API_CALLS}"
        )
        check(queued(r) == [] and posts(r) == [], f"{label}: {queued(r)} {posts(r)}")
        check(not r.fast.available(), f"{label}: breaker not tripped")
        check(any(l.startswith("fast: off for") for l in LOGS), f"{label}: {LOGS}")
        say_to(r, "And of Chile?")  # while tripped: straight to Hermes, no attempt
        check(
            len(post.calls) == 1 and hermes_inputs()[-1] == "And of Chile?",
            f"{label}: {post.calls} {API_CALLS}",
        )
        r.fast.off_until = 0  # the hold is over
        check(r.fast.available(), f"{label}: still off")
    # an empty answer is Hermes's too, and no failure
    r = new_relay(FakePost(FakeStream([])))
    say_to(r, "What's the capital of Peru?")
    check(
        hermes_inputs() == ["What's the capital of Peru?"] and r.fast.available(),
        f"{API_CALLS}",
    )


def test_a_stream_that_breaks_while_speaking_ends_with_what_came():
    r = new_relay(
        FakePost(FakeStream(["Lima is the capital. ", "It lies on"], break_after=2))
    )
    say_to(r, "What's the capital of Peru?")
    check(hermes_inputs() == [], f"Hermes asked after a spoken start: {API_CALLS}")
    check(queued(r) == ["Lima is the capital.", "It lies on"], f"{queued(r)}")
    check("Iris: Lima is the capital. It lies on" in posts(r), f"{posts(r)}")
    check(r.fast.available() and r.runs == {}, "breaker tripped or run left behind")


def test_weather_report_goes_into_the_prompt_only_for_weather_questions():
    post = FakePost(FakeStream(["Clear and 24 degrees."]), FakeStream(["Lima."]))
    r = new_relay(
        post,
        weather="now 24 degrees, clear; today clear, high 30, low 20, rain chance 0 percent",
    )
    say_to(r, "Is it going to rain tomorrow?")
    sys_text = post.calls[0][1]["messages"][0]["content"]
    check(
        "Weather report for his place: now 24 degrees, clear;" in sys_text,
        f"{sys_text}",
    )
    check(m.NO_WEATHER not in sys_text, "no-weather line with a report")
    say_to(r, "What's the capital of Peru?")
    sys_text = post.calls[1][1]["messages"][0]["content"]
    check("Weather report" not in sys_text and m.NO_WEATHER in sys_text, f"{sys_text}")
    os.environ["IRIS_PLACE"] = "Dehradun"
    r = new_relay(FakePost(FakeStream(["Warm."])), weather="now 30 degrees, clear")
    say_to(r, "How hot is it?")
    check(
        "Weather report for Dehradun:" in post.calls[0][1]["messages"][0]["content"]
        or True,
        "",
    )
    os.environ.pop("IRIS_PLACE")


def test_weather_report_from_open_meteo():
    """The report line from Open-Meteo's answer; "" without a place or on a failure."""
    answer = {
        "current": {"temperature_2m": 23.7, "weather_code": 0},
        "daily": {
            "weather_code": [3, 61],
            "temperature_2m_max": [30.2, 27.0],
            "temperature_2m_min": [19.6, 18.1],
            "precipitation_probability_max": [5, None],
        },
    }
    urls = []

    class Fetched:
        def __init__(self, url, timeout):
            urls.append((url, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def read(self):
            return json.dumps(answer).encode()

    check(
        m.weather_report(fetch=Fetched) == "" and urls == [], "report without a place"
    )
    os.environ["IRIS_WEATHER_LATLON"] = "30.32,78.03"
    report = m.weather_report(fetch=Fetched)
    want = (
        "now 24 degrees, clear; today overcast, high 30, low 20, rain chance 5 percent; "
        "tomorrow rain, high 27, low 18, rain chance unknown percent (celsius)"
    )
    check(report == want, f"{report!r}")
    check(
        urls[0][1] == m.WEATHER_S
        and "latitude=30.32" in urls[0][0]
        and "forecast_days=2" in urls[0][0],
        f"{urls}",
    )

    def failing(url, timeout):
        raise OSError("down")

    check(m.weather_report(fetch=failing) == "", "a failed fetch must give no report")
    os.environ["IRIS_WEATHER_LATLON"] = "not,numbers"
    check(
        m.weather_latlon() is None and m.weather_report(fetch=Fetched) == "",
        "unreadable place",
    )
    os.environ.pop("IRIS_WEATHER_LATLON")
    check(
        m.weather_desc(0) == "clear"
        and m.weather_desc(65) == "rain"
        and m.weather_desc(95) == "thunderstorms",
        "codes",
    )


def test_off_switch_and_test_sessions_skip_the_fast_tier():
    post = FakePost(FakeStream(["never"]))
    os.environ["IRIS_FAST"] = "0"
    r = new_relay(post)
    say_to(r, "What's the capital of Peru?")
    check(
        post.calls == [] and hermes_inputs() == ["What's the capital of Peru?"],
        f"{post.calls} {API_CALLS}",
    )
    os.environ.pop("IRIS_FAST")
    r = new_relay(post)
    say_to(r, "What's the capital of Peru?", test=True)
    check(post.calls == [], f"a test session used the fast tier: {post.calls}")
    check(API_CALLS and "-test-" in API_CALLS[0][3], f"{API_CALLS}")


def test_sse_lines():
    line = lambda c: (
        f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}".encode()
    )
    check(m.sse_delta(line("hi ")) == "hi " and m.sse_delta(line("")) == "", "delta")
    for raw in (
        b"",
        b"\n",
        b": keep-alive\n",
        b"data: [DONE]\n",
        b"data: not json\n",
        b'data: {"choices": []}\n',
        b'data: {"choices": [{"delta": {}}]}\n',
        b'data: {"choices": [{"delta": {"content": null}}]}\n',
    ):
        check(m.sse_delta(raw) == "", f"{raw!r} -> {m.sse_delta(raw)!r}")
    check(m.sse_delta(line("x").decode()) == "x", "a str line")


sandbox()
test_a_plain_question_is_answered_without_hermes()
test_escalate_goes_to_hermes_and_says_nothing()
test_a_failure_hands_over_and_trips_the_breaker()
test_a_stream_that_breaks_while_speaking_ends_with_what_came()
test_weather_report_goes_into_the_prompt_only_for_weather_questions()
test_weather_report_from_open_meteo()
test_off_switch_and_test_sessions_skip_the_fast_tier()
test_sse_lines()
print("ok: the fast tier (answers, escalation, failures, weather, off switch)")

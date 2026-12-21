"""Run: python3 -I services/iris-voice-relay/tests/test_warm_session.py (from the repo root).

Checks the warm desk session (IRIS_WARM_SESSION), the voice reasoning effort
(IRIS_VOICE_REASONING) and the memory pre-fetch (IRIS_MEMORY_URL, IRIS_MEMORY_MIN_SCORE,
IRIS_MEMORY_AGENTS) against a fake Hermes that keeps what a session stores: a run's input and
reply, and nothing of a conversation_history, which Hermes uses for the one turn it arrives with:

  - requests share one desk session "iris-voice-desk-<stamp>", later ones send no history and
    the instructions are the same bytes every time (the parallel-requests line and the
    background note ride in the input);
  - a new desk session starts with the recent conversation as a note in its input, so the
    second and third turn in it still know what came before the rollover;
  - a request that arrives while a run is in flight on the desk session, while a question asked
    in it is open, a lookup, a test run and an answer keep sessions of their own; the
    exchanges the desk session did not take part in are told to its next turn;
  - the desk session rolls over after HISTORY_TTL_S idle, after an announcement (whose words
    the new session is told), after an [IGNORE]d run in it, after IRIS_WARM_MAX_TURNS turns or
    IRIS_WARM_MAX_CHARS characters and when its first run could not be posted;
  - with IRIS_WARM_SESSION=0 the relay sends what it sent before the
    warm session; the defaults are warm on, memory off, reasoning low;
  - the memory block holds only hits above the score (the first three), goes in the input, is
    scoped to the agent ids, never waited for under the relay's lock or longer than
    MEMORY_WAIT_S, a failure logs no content, and a failure pauses the searches;
  - the reasoning effort is sent in model_options, and not when the variable is empty.

Everything is faked: no Hermes, no memory service, no audio.
"""

import contextlib
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker

spec = importlib.util.spec_from_file_location(
    "iris_voice_relay",
    pathlib.Path(__file__).resolve().parent.parent / "iris_voice_relay.py",
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
TIME_NOTE = m.NOW_NOTE
m.NOW_NOTE = ""  # varies by the minute: tested on its own below

LOGS = []
m.log = LOGS.append
os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)
SECRET_WORDS = "my private sentence about the router"


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def restore(before):
    """Put the environment variables in `before` back."""
    for key, old in before.items():
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old


@contextlib.contextmanager
def settings(**values):
    """Environment variables for the block, restored after it."""
    before = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        restore(before)


@contextlib.contextmanager
def unset(*names):
    """The environment variables `names` removed for the block (their defaults apply)."""
    before = {k: os.environ.get(k) for k in names}
    for name in names:
        os.environ.pop(name, None)
    try:
        yield
    finally:
        restore(before)


WARM = {"IRIS_WARM_SESSION": "1", "IRIS_VOICE_REASONING": "", "IRIS_MEMORY_URL": ""}
MEMORY = {
    "IRIS_MEMORY_URL": "http://memory.test:1",
    "IRIS_WARM_SESSION": "1",
    "IRIS_VOICE_REASONING": "",
}


class Quiet:
    """A run watcher that does nothing."""

    def __init__(self, relay, rid, session, test, seq):
        pass

    def run(self):
        pass


class Hermes:
    """Hermes as far as the relay can tell, from what was verified on state.db: a run sees
    the stored transcript of its session, the conversation_history of its own body (for that
    turn only) and its input; afterwards the session holds the input and the reply, and
    nothing of the history. `context[rid]` is what the run could read."""

    def __init__(self):
        self.store = {}
        self.context = {}
        self.pending = {}
        self.fail = 0  # the next POSTs that raise
        self.n = 0

    def api(self, method, path, body=None, timeout=30):
        if self.fail > 0:
            self.fail -= 1
            raise OSError("down")
        self.n += 1
        rid = f"r{self.n}"
        sid = body["session_id"]
        shown = [h["content"] for h in body.get("conversation_history", [])]
        self.context[rid] = "\n".join([*self.store.get(sid, []), *shown, body["input"]])
        self.pending[rid] = (sid, body["input"])
        return {"run_id": rid}

    def replied(self, rid, reply):
        sid, text = self.pending.pop(rid)
        self.store.setdefault(sid, []).extend([text, reply])


def new_relay(fail=0):
    """A relay with the real run start and a fake Hermes that records every POST /v1/runs in
    r.posted (the first `fail` of them raise); r.hermes holds what the sessions store."""
    r = m.Relay()
    r.hermes = Hermes()
    r.hermes.fail = fail
    r.posted = []

    def api(method, path, body=None, timeout=30):
        answer = r.hermes.api(method, path, body, timeout)
        r.posted.append(body)
        return answer

    m.api = api
    m.RunWatcher = Quiet
    return r


def ask(r, text, **kw):
    """A new request from his wake phrase; returns the body posted for it (None if none)."""
    n = len(r.posted)
    with r.lock:
        r.start_run(m.Utterance(text, "wake", at=time.time(), **kw), fast=False)
    return r.posted[-1] if len(r.posted) > n else None


def posting_fails(r, text):
    """True when the request's POST raised (the fake Hermes was told to fail once)."""
    r.hermes.fail = 1
    try:
        ask(r, text)
    except OSError as e:
        LOGS.append(f"post failed: {type(e).__name__}")
        return True
    return False


def finish(r, rid, reply="Done for now."):
    r.hermes.replied(rid, reply)
    r.finish_run(rid, r.runs[rid]["session"], reply, False, r.runs[rid]["seq"])


def talk(r, text, reply="Done for now."):
    """One request and its reply; returns (body posted, what the run could read)."""
    body = ask(r, text)
    rid = f"r{r.hermes.n}"
    seen = r.hermes.context[rid]
    finish(r, rid, reply)
    return body, seen


def test_the_desk_session_is_reused_and_the_instructions_never_change():
    with settings(**WARM):
        r = new_relay()
        bodies = []
        for i, words in enumerate(["one", "two", "three"]):
            bodies.append(ask(r, words))
            finish(r, f"r{i + 1}")
        ids = {b["session_id"] for b in bodies}
        check(len(ids) == 1, f"sessions {ids}")
        sid = ids.pop()
        check(sid.startswith("iris-voice-desk-"), sid)
        check(
            all("conversation_history" not in b for b in bodies),
            "a desk session was sent a history it would use for one turn only",
        )
        check(len({b["instructions"] for b in bodies}) == 1, "instructions changed")
        check([b["input"] for b in bodies] == ["one", "two", "three"], "input changed")
        check(any("(session new)" in l for l in LOGS), f"no new log {LOGS[-6:]}")
        check(any("(session reused)" in l for l in LOGS), "no reused log")


def test_variable_notes_move_out_of_the_instructions():
    folder = pathlib.Path(tempfile.mkdtemp(prefix="iris-warm-bg-"))
    job = folder / "j1.json"
    job.write_text(
        '{"id": "j1", "title": "Build the thing", "status": "running", '
        f'"started_ts": {time.time() - 120}, "pid": {os.getpid()}, "steps": 2}}'
    )
    with settings(IRIS_BG_DIR=str(folder), **WARM):
        r = new_relay()
        plain = ask(r, "plain request")
        finish(r, "r1")
        check("Build the thing" not in plain["instructions"], "note in instructions")
        check(plain["input"].startswith("[Background jobs"), plain["input"][:40])
        check(plain["input"].endswith("\n\nplain request"), "his words are not last")
        check("Other requests" not in plain["input"], "parallel line without others")
        job.unlink()
        busy = ask(r, "first, long")  # stays in flight
        second = ask(r, "second")  # fresh session while the desk one is busy
        check(
            busy["instructions"] == second["instructions"] == plain["instructions"], ""
        )
        check(
            "[Other requests from him are being handled in parallel right now, do not do "
            "them here: first, long]" in second["input"],
            second["input"],
        )
        check("parallel" not in second["instructions"], "parallel line in instructions")
        check(r.runs["r2"]["ask"] == "first, long", r.runs["r2"]["ask"])
        check(r.runs["r3"]["ask"] == "second", "ask holds the notes")


def test_a_busy_desk_session_gets_a_fresh_one_beside_it():
    with settings(**WARM):
        r = new_relay()
        a = ask(r, "long job")
        b = ask(r, "quick one")
        check(a["session_id"].startswith("iris-voice-desk-"), "")
        check(
            b["session_id"].startswith("iris-voice-1")
            and "desk" not in b["session_id"],
            b["session_id"],
        )
        check("conversation_history" in b, "the fresh session got no history")
        check(any("(session busy)" in l for l in LOGS), "busy not logged")
        finish(r, "r1")
        c = ask(r, "after")
        check(c["session_id"] == a["session_id"], "the desk session was not reused")
        check("conversation_history" not in c, "history on reuse")


def test_lookup_test_and_answer_runs_keep_their_own_sessions():
    with settings(**WARM):
        r = new_relay()
        desk = ask(r, "hello")
        finish(r, "r1")
        n = len(r.posted)
        with r.lock:
            r.start_run(
                m.Utterance("who won", "wake"), fast=False, model="claude-haiku-5-5"
            )
            r.start_run(m.Utterance("test words", "wake"), test=True, fast=False)
            r.start_run(m.Utterance("Yes."), session="iris-voice-77", fast=False)
        look, test, answer = r.posted[n:]
        check("desk" not in look["session_id"] and "conversation_history" in look, look)
        check("-test-" in test["session_id"], test["session_id"])
        check(answer["session_id"] == "iris-voice-77", answer["session_id"])
        check("conversation_history" not in answer, "history into an answer")
        again = ask(r, "back")
        check(
            again["session_id"] == desk["session_id"], "a lookup moved the desk session"
        )


def test_a_test_run_is_remembered_with_its_spool_files_id():
    r = new_relay()
    note = pathlib.Path("/voice-notes/1700000000123.json")
    with r.lock:
        r.start_run(m.Utterance("test words", "wake", note=note), test=True, fast=False)
        r.start_run(m.Utterance("real words", "wake", note=note), fast=False)
    check(sorted(r.test_ids.values()) == ["1700000000123"], f"{r.test_ids}")


def test_what_the_desk_session_did_not_see_is_told_to_its_next_turn():
    with settings(**WARM):
        r = new_relay()
        ask(r, "first")
        finish(r, "r1", "First reply.")
        r.record_local("what time is it", "Half past ten.")
        look = ask(r, "who won")  # runs in the desk session; nothing missed by it yet?
        check(
            'he said "what time is it", Iris replied "Half past ten."' in look["input"],
            look["input"],
        )
        check("First reply" not in look["input"], "its own exchange was repeated")
        finish(r, "r2", "Chelsea.")
        later = ask(r, "and then")
        check(later["input"] == "and then", f"told again: {later['input']!r}")
        r = new_relay()
        ask(r, "long job")  # holds the desk session
        ask(r, "side question")  # runs in a session of its own
        finish(r, "r2", "Side answer.")
        finish(r, "r1", "Long answer.")
        nxt = ask(r, "next")
        check(
            'he said "side question", Iris replied "Side answer."' in nxt["input"],
            f"a run in another session was not told: {nxt['input']!r}",
        )
        check("Long answer" not in nxt["input"], "the desk session's own exchange")


def test_rollover_after_idle_an_announcement_and_a_failed_first_post():
    with settings(**WARM):
        r = new_relay()
        first = ask(r, "one")
        finish(r, "r1")
        r.desk["at"] -= m.HISTORY_TTL_S + 5
        second = ask(r, "two")
        finish(r, "r2")
        check(second["session_id"] != first["session_id"], "no rollover when idle")
        check(
            second["input"].startswith(
                '[Recent conversation, oldest first: he said "one", Iris replied '
                '"Done for now."]\n\ntwo'
            ),
            f"a new desk session got no recent conversation: {second['input']!r}",
        )
        check("conversation_history" not in second, "history, not a note")
        third = ask(r, "three")
        finish(r, "r3")
        check(third["session_id"] == second["session_id"], "rolled over too early")
        check(third["input"] == "three", f"seeded twice: {third['input']!r}")
        j = pathlib.Path(tempfile.mkdtemp(prefix="iris-warm-ann-")) / "1.json"
        j.write_text("{}")
        r.take_announcement(j, {"announce": "Good morning. It is Wednesday."})
        fourth = ask(r, "four")
        finish(r, "r4")
        check(
            fourth["session_id"] != third["session_id"], "no rollover after the brief"
        )
        check(
            'Iris said aloud "Good morning. It is Wednesday."' in fourth["input"],
            f"the new session is not told what she said: {fourth['input']!r}",
        )
        check('he said "three"' in fourth["input"], "the recent exchanges are missing")
        j.write_text("{}")
        r.take_announcement(j, {"announce": "Test line", "test": True})
        fifth = ask(r, "five")
        check(
            fifth["session_id"] == fourth["session_id"], "a test announce rolled over"
        )
        finish(r, "r5")
        sixth = ask(r, "six")
        check("Good morning" not in sixth["input"], "the announcement was told twice")
    with settings(**WARM):
        r = new_relay()
        ask(r, "one")
        finish(r, "r1")
        r.desk["at"] -= m.HISTORY_TTL_S + 5
        check(posting_fails(r, "never posted"), "the failed post did not raise")
        again = ask(r, "retry")
        check("Recent conversation" in again["input"], "a desk never posted was reused")
        finish(r, "r2")
        later = ask(r, "next")
        check(later["input"] == "next", f"a note after the first post: {later}")


def test_context_survives_the_rollover_on_the_second_and_third_desk_turn():
    with settings(**WARM):
        r = new_relay()
        talk(r, "turn on the living room lights", "The lights are on.")
        r.desk["at"] -= m.HISTORY_TTL_S + 5  # a pause long enough for a rollover
        second, seen2 = talk(r, "and turn them off at ten", "Done, off at ten.")
        third, seen3 = talk(r, "and the bedroom ones", "Bedroom set too.")
        fourth, seen4 = talk(r, "what did you set so far", "Both rooms.")
        check(
            len({second["session_id"], third["session_id"], fourth["session_id"]}) == 1,
            "",
        )
        for turn, text in enumerate((seen2, seen3, seen4), 2):
            check(
                "turn on the living room lights" in text
                and "The lights are on." in text,
                f"turn {turn} of the new desk session lost the lights exchange: {text!r}",
            )
        check("conversation_history" not in third, "history on a reused session")


def test_the_desk_session_rolls_over_after_its_turns_or_its_characters():
    check(m.warm_max_turns() == 12 and m.warm_max_chars() == 40000, "defaults")
    with settings(IRIS_WARM_MAX_TURNS="abc", IRIS_WARM_MAX_CHARS="0"):
        check(m.warm_max_turns() == 12 and m.warm_max_chars() == 40000, "junk")
    with settings(IRIS_WARM_MAX_TURNS="3", **WARM):
        r = new_relay()
        sessions = []
        for i in range(5):
            body, seen = talk(r, f"question {i}")
            sessions.append(body["session_id"])
        check(len(set(sessions[:3])) == 1, f"rolled over early: {sessions}")
        check(sessions[3] != sessions[2] and sessions[3] == sessions[4], f"{sessions}")
        check("question 0" in seen, "the exchanges before the rollover are not in it")
        check("desk session: rolled over (turns)" in LOGS, f"{LOGS[-8:]}")
    with settings(IRIS_WARM_MAX_CHARS="300", **WARM):
        r = new_relay()
        a = ask(r, "x" * 100)
        finish(r, "r1", "y" * 100)
        b = ask(r, "z")  # 200 characters so far
        finish(r, "r2", "ok")
        check(b["session_id"] == a["session_id"], "rolled over below the budget")
        c = ask(r, "w" * 100)  # 305 now, over the budget with this reply
        finish(r, "r3", "fine")
        d = ask(r, "next")
        check(d["session_id"] != c["session_id"], "no rollover over the budget")
        check("desk session: rolled over (size)" in LOGS, f"{LOGS[-8:]}")


def test_an_ignored_run_in_the_desk_session_rolls_it_over():
    with settings(**WARM):
        r = new_relay()
        talk(r, "hello", "Hi.")
        tv = ask(r, "the senator said the bill passes")
        finish(r, "r2", "[IGNORE]")
        check("desk session: rolled over (ignored)" in LOGS, f"{LOGS[-6:]}")
        nxt, seen = talk(r, "and what time is it")
        check(nxt["session_id"] != tv["session_id"], "the desk session was kept")
        check("senator" not in seen, f"TV speech steers the next turn: {seen!r}")
        check("hello" in seen, "the real conversation was lost with it")
        # an ignored run in a session of its own leaves the desk session alone
        desk = nxt["session_id"]
        ask(r, "long one")
        side = ask(r, "side words from the tv")
        check(side["session_id"] != desk, "not a session of its own")
        finish(r, f"r{r.hermes.n}", "[IGNORE]")
        finish(r, f"r{r.hermes.n - 1}", "Long reply.")
        again = ask(r, "after")
        check(again["session_id"] == desk, "an ignored side run rolled the desk over")


def test_a_yes_follows_its_question_directly():
    with settings(**WARM):
        r = new_relay()
        talk(r, "hello", "Hi.")
        asked = ask(r, "tidy the server")
        finish(r, f"r{r.hermes.n}", "Delete the backups, yes or no?")
        check(len(r.questions) == 1, "no question was queued")
        q = r.questions[0]
        check(q["session"] == asked["session_id"], "the question is not the desk's")
        other, seen = talk(r, "what time is it", "Half past ten.")
        check(
            other["session_id"] != asked["session_id"], "an unrelated turn in the desk"
        )
        check("conversation_history" in other, "the side session got no history")
        check(any("(session asked)" in l for l in LOGS), "no asked log")
        r.answer_question("yes")  # in its grace window
        again = ask(r, "and the weather")
        check(again["session_id"] != asked["session_id"], "grace window: desk used")
        r.pending_yes["due"] = 0
        with r.lock:
            r.deliver_due_yes()
        answer = r.posted[-1]
        check(answer["session_id"] == asked["session_id"], "the yes went elsewhere")
        check(answer["input"].endswith("\n\nYes."), answer["input"])
        seen = r.hermes.context[f"r{r.hermes.n}"]
        check("Delete the backups, yes or no?" in seen, "the yes lost its question")
        check(
            "what time" not in seen, "an unrelated turn sits between question and yes"
        )
        finish(r, f"r{r.hermes.n}", "Deleted.")
        finish(r, f"r{r.hermes.n - 1}", "It is sunny.")
        after = ask(r, "thanks")
        check(after["session_id"] == asked["session_id"], "the desk is not back")


def test_a_restart_starts_a_new_desk_session():
    with settings(**WARM):
        sa = ask(new_relay(), "x")["session_id"]
        time.sleep(0.01)
        sb = ask(new_relay(), "x")["session_id"]  # a relay restarted
        check(sa != sb and sa.startswith("iris-voice-desk-"), f"{sa} {sb}")


def before_instructions():
    """The instructions of a request as the relay built them before the warm session, spelled
    out here and not taken from the relay."""
    text = m.INSTRUCTIONS.replace("{device}", m.spotify_device())
    return text.replace("{device_id}", m.spotify_device_arg())


def test_with_only_the_warm_switch_off_the_body_is_what_it_was_before():
    folder = pathlib.Path(tempfile.mkdtemp(prefix="iris-warm-off-"))
    (folder / "j1.json").write_text(
        '{"id": "j1", "title": "Build the thing", "status": "running", '
        f'"started_ts": {time.time() - 120}, "pid": {os.getpid()}, "steps": 2}}'
    )
    note, _ = m.background_report(str(folder), time.time(), lambda s: None)
    check("Build the thing" in note, f"{note!r}")
    # nothing else set: the memory pre-fetch and the other warm settings at their defaults
    memory = ("IRIS_MEMORY_URL", "IRIS_MEMORY_MIN_SCORE", "IRIS_MEMORY_AGENTS")
    off = {"IRIS_WARM_SESSION": "0", "IRIS_BG_DIR": str(folder)}
    # reasoning is a switch of its own: it stays at its default, low
    with unset(*memory, "IRIS_VOICE_REASONING"), settings(**off):
        r = new_relay()
        a = ask(r, "one")
        b = ask(r, "two")
        want = {"input", "instructions", "session_id", "conversation_history"}
        for body in (a, b):
            effort = {"model_options": {"reasoning": {"effort": "low"}}}
            check(set(body) == want | set(effort), f"keys {sorted(body)}")
            check(body["model_options"] == effort["model_options"], "")
            check("desk" not in body["session_id"], body["session_id"])
            check(m.CONTEXT_NOTE not in body["instructions"], "context note")
        check(a["session_id"] != b["session_id"], "a session was reused")
        check(a["input"] == "one" and b["input"] == "two", (a["input"], b["input"]))
        check(
            a["instructions"] == before_instructions() + " " + note,
            a["instructions"][-160:],
        )
        check(
            b["instructions"]
            == before_instructions()
            + " Other requests from him are being handled in parallel right now, do "
            "not do them here: one " + note,
            b["instructions"][-160:],
        )
        check("[" not in b["input"], "a note in the input")
        check(m.instructions() == before_instructions(), "instructions() changed")


def test_the_defaults_are_warm_on_memory_off_reasoning_low():
    names = (
        "IRIS_WARM_SESSION",
        "IRIS_MEMORY_URL",
        "IRIS_MEMORY_MIN_SCORE",
        "IRIS_MEMORY_AGENTS",
        "IRIS_VOICE_REASONING",
    )
    with unset(*names):
        check(m.warm_session(), "the warm session is off by default")
        check(m.memory_url() == "", "the memory pre-fetch is on by default")
        check(m.memory_min_score() == 0.75, f"{m.memory_min_score()}")
        check(m.memory_agents() == "hermes", f"{m.memory_agents()!r}")
        check(m.voice_reasoning() == "low", "the default is not low")
        r = new_relay()
        body = r.request_body("hi", None, False)
        check(body["model_options"] == {"reasoning": {"effort": "low"}}, f"{body}")
        check(
            r.with_memory(m.Utterance("hi", "wake")).memory is None,
            "a search started by default",
        )
    with settings(IRIS_WARM_SESSION="0"):
        check(not m.warm_session(), "0 turns the warm session off")
    with settings(IRIS_WARM_SESSION="true"):
        check(m.warm_session(), "only 0 turns the warm session off")


def test_the_reasoning_effort():
    with settings(
        IRIS_WARM_SESSION="0", IRIS_MEMORY_URL="", IRIS_VOICE_REASONING="low"
    ):
        body = new_relay().request_body("hi", None, False)
        check(body["model_options"] == {"reasoning": {"effort": "low"}}, f"{body}")
        test = new_relay().request_body("hi", None, True)
        check("model_options" in test, "a test run is a voice run too")
    with settings(IRIS_VOICE_REASONING="", IRIS_MEMORY_URL=""):
        check(
            "model_options" not in new_relay().request_body("hi", None, False), "sent"
        )


CHUNKS = [
    {
        "score": 0.81,
        "chunk_text": "The router is a UniFi\nDream Machine at 10.0.0.1.",
    },
    {"score": 0.74, "chunk_text": "Backups run at 03:00."},
    {"score": 0.51, "chunk_text": "Below the score."},
    {"score": 0.70, "chunk_text": "Third above."},
    {"score": 0.69, "chunk_text": "Fourth above, past the three."},
    {"score": "x", "chunk_text": "no score"},
]


def fake_search(chunks=CHUNKS, calls=None):
    def post(base, query, timeout):
        if calls is not None:
            calls.append((base, query, timeout))
        return chunks

    return post


def posted_after(r, n, seconds=3):
    """The body posted after the first `n` (a request waiting for its search is launched in a
    thread); None if none comes."""
    end = time.monotonic() + seconds
    while len(r.posted) <= n and time.monotonic() < end:
        time.sleep(0.01)
    return r.posted[n] if len(r.posted) > n else None


def memory_run(post, text="what is on the router", relay=None, **kw):
    """A request through Relay.new_input (as on_session calls it, under the lock) with the
    memory search `post`; returns the relay and the body posted for it."""
    r = relay or new_relay()
    r.memory_post = post
    n = len(r.posted)
    with r.lock:
        r.new_input(m.Utterance(text, "wake", at=time.time(), **kw))
    body = posted_after(r, n)
    if body:  # the run ends, so the next request has no other in flight
        finish(r, f"r{r.hermes.n}")
    return r, body


def lock_is_free(r):
    """True when another thread can take the relay's lock right now."""
    got = []

    def grab():
        got.append(r.lock.acquire(timeout=0.1))
        if got[0]:
            r.lock.release()

    t = threading.Thread(target=grab)
    t.start()
    t.join()
    return got[0]


def test_memory_block_holds_only_hits_above_the_score():
    calls = []
    with settings(IRIS_MEMORY_MIN_SCORE="0.7", **MEMORY):
        _, body = memory_run(fake_search(calls=calls))
        want = (
            "What you remember:\n- The router is a UniFi Dream Machine at 10.0.0.1.\n"
            "- Backups run at 03:00.\n- Third above."
        )
        check(body["input"] == want + "\n\nwhat is on the router", repr(body["input"]))
        check("remember" not in body["instructions"].replace(m.CONTEXT_NOTE, ""), "")
        check(
            calls
            == [("http://memory.test:1", "what is on the router", m.MEMORY_TIMEOUT_S)],
            calls,
        )
    with settings(IRIS_MEMORY_MIN_SCORE="0.6", **MEMORY):
        _, body = memory_run(fake_search())
        check(body["input"].count("\n- ") == m.MEMORY_HITS, "more than three hits")
        check("Fourth above" not in body["input"], "the fourth hit was used")
    with settings(IRIS_MEMORY_MIN_SCORE="0.9", **MEMORY):
        _, body = memory_run(fake_search())
        check(body["input"] == "what is on the router", "a low score reached the input")
    with settings(IRIS_MEMORY_MIN_SCORE="abc", **MEMORY):
        check(m.memory_min_score() == m.MEMORY_MIN_SCORE_DEFAULT, "no default for junk")
        _, body = memory_run(
            fake_search([{"score": 0.74, "chunk_text": "Just below."}])
        )
        check(body["input"] == "what is on the router", "0.74 passed the 0.75 default")
        _, body = memory_run(
            fake_search([{"score": 0.76, "chunk_text": "Just above."}])
        )
        check(body["input"].startswith("What you remember:\n- Just above."), body)


class Resp:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *a):
        return self.data


def test_the_search_is_scoped_to_the_agents():
    sent = []

    def urlopen(req, timeout=None):
        sent.append((req.full_url, json.loads(req.data), timeout))
        return Resp(b'{"chunks": [{"score": 0.9, "chunk_text": "x"}]}')

    real = m.urllib.request.urlopen
    m.urllib.request.urlopen = urlopen
    try:
        with unset("IRIS_MEMORY_AGENTS"):
            check(
                m.memory_post("http://memory.test:1/", "q", 1.5)[0]["score"] == 0.9, ""
            )
        with settings(IRIS_MEMORY_AGENTS="hermes, claude-code"):
            m.memory_post("http://memory.test:1", "q", 1.5)
        with settings(IRIS_MEMORY_AGENTS=" , "):
            m.memory_post("http://memory.test:1", "q", 1.5)
    finally:
        m.urllib.request.urlopen = real
    check(sent[0][0] == "http://memory.test:1/memory/search", sent[0][0])
    check(
        sent[0][1] == {"query": "q", "top_k": m.MEMORY_ASK, "agent_id": "hermes"},
        sent[0],
    )
    check(sent[1][1]["agent_id"] == ["hermes", "claude-code"], sent[1])
    check(sent[2][1]["agent_id"] == "hermes", "an empty scope searched everything")


def test_memory_is_for_new_requests_only_and_can_be_switched_off():
    calls = []
    with settings(
        IRIS_MEMORY_URL="", IRIS_MEMORY_MIN_SCORE="0.5", IRIS_WARM_SESSION="1"
    ):
        _, body = memory_run(fake_search(calls=calls))
        check(calls == [] and body["input"] == "what is on the router", "ran while off")
    with settings(IRIS_MEMORY_MIN_SCORE="0.5", **MEMORY):
        r = new_relay()
        r.memory_post = fake_search(calls=calls)
        req = r.with_memory(m.Utterance("question", "wake"))
        req.memory.done.wait(2)
        with r.lock:
            r.start_run(req._replace(text="Yes."), session="iris-voice-5", fast=False)
            r.start_run(req, test=True, fast=False)
        check(len(r.posted) == 2, f"{len(r.posted)} runs")
        check(
            not any("remember" in b["input"] for b in r.posted),
            "memory in an answer or a test",
        )
        check(r.with_memory(m.Utterance("")).memory is None, "empty text searched")


def test_the_relay_is_not_locked_while_a_request_waits_for_its_search():
    release = threading.Event()

    def slow(base, query, timeout):
        release.wait(5)
        return CHUNKS

    with settings(IRIS_MEMORY_MIN_SCORE="0.5", **MEMORY):
        r = new_relay()
        r.memory_post = slow
        t = time.monotonic()
        with r.lock:
            r.new_input(m.Utterance("what is on the router", "wake", at=time.time()))
        check(time.monotonic() - t < 0.2, "new_input waited for the search")
        check(r.posted == [], "posted before the search was back")
        check(lock_is_free(r), "the lock is held while the request waits")
        release.set()
        body = posted_after(r, 0)
        check(body and "What you remember" in body["input"], f"{body}")
        # the same through the fast tier's hand-over, which takes the lock itself
        release.clear()
        r2 = new_relay()
        r2.memory_post = slow
        with r2.lock:
            req = r2.with_memory(m.Utterance("what is on the router", "wake"))
        threading.Thread(target=r2.hand_to_hermes, args=(req,), daemon=True).start()
        time.sleep(0.1)
        check(lock_is_free(r2), "hand_to_hermes holds the lock while it waits")
        release.set()
        check(posted_after(r2, 0) is not None, "hand_to_hermes never posted")


def test_a_slow_memory_search_costs_at_most_the_wait_and_pauses_the_searches():
    release = threading.Event()
    calls = []

    def slow(base, query, timeout):
        calls.append(query)
        release.wait(5)
        return CHUNKS

    with settings(IRIS_MEMORY_MIN_SCORE="0.5", **MEMORY):
        del LOGS[:]
        r = new_relay()
        t = time.monotonic()
        _, body = memory_run(slow, text=SECRET_WORDS, relay=r)
        spent = time.monotonic() - t
        release.set()
        check(spent < m.MEMORY_WAIT_S + 0.3, f"waited {spent:.2f} s")
        check(body["input"] == SECRET_WORDS, "a late search reached the input")
        late = [l for l in LOGS if l.startswith("memory: search not back in time")]
        check(len(late) == 1, f"{LOGS}")
        t = time.monotonic()
        _, body = memory_run(slow, text="next question", relay=r)
        check(
            time.monotonic() - t < 0.2 and len(calls) == 1, "searched during the pause"
        )
        check(body["input"] == "next question", body["input"])


def test_a_down_service_is_paid_for_once_and_logs_no_content():
    calls = []

    def broken(base, query, timeout):
        calls.append(query)
        raise OSError(f"cannot reach {query}")

    check(m.MEMORY_BACKOFF_S == 300, "the pause is not 300 s")
    with settings(IRIS_MEMORY_MIN_SCORE="0.5", **MEMORY):
        del LOGS[:]
        r = new_relay()
        t = time.monotonic()
        _, body = memory_run(broken, text=SECRET_WORDS, relay=r)
        check(body["input"] == SECRET_WORDS, "failure changed the input")
        check(time.monotonic() - t < m.MEMORY_WAIT_S + 0.3, "waited for a dead service")
        fails = [l for l in LOGS if l.startswith("memory: search failed (OSError)")]
        check(len(fails) == 1, f"{LOGS}")
        check(not any(SECRET_WORDS in l for l in LOGS), "a log line holds his words")
        del LOGS[:]
        for i in range(3):
            t = time.monotonic()
            _, body = memory_run(broken, text=f"again {i}", relay=r)
            check(time.monotonic() - t < 0.2, "a request paid for the dead service")
            check(body["input"] == f"again {i}", body["input"])
        check(len(calls) == 1, f"{len(calls)} searches in the pause")
        check(not [l for l in LOGS if l.startswith("memory")], f"logged: {LOGS}")
        r.memory_off_until = time.monotonic() - 1  # the 300 s are over
        memory_run(broken, text="later", relay=r)
        check(len(calls) == 2, "no search after the pause")
        check(not any("later" in l for l in LOGS), "a log line holds his words")
        r.memory_off_until = 0.0
        del LOGS[:]
        _, body = memory_run(
            fake_search([{"score": 0.99, "chunk_text": "Remembered fact."}]),
            text=SECRET_WORDS,
            relay=r,
        )
        check("Remembered fact." in body["input"], "the hit is missing")
        check(not any("Remembered" in l or SECRET_WORDS in l for l in LOGS), f"{LOGS}")


def test_every_run_carries_the_time_now():
    """The time now is a sentence of the instructions today and a bracketed note of the
    input in the warm mode (so the instructions stay the same bytes), on every run."""
    m.NOW_NOTE = TIME_NOTE
    try:
        stamp = time.strftime("%A %d %B %Y")
        with settings(
            IRIS_WARM_SESSION="0", IRIS_VOICE_REASONING="", IRIS_MEMORY_URL=""
        ):
            body = ask(new_relay(), "what day is it")
            note = m.now_note()
            check(note.startswith("It is now ") and stamp in note, note)
            check(
                body["instructions"].endswith(" " + note), body["instructions"][-120:]
            )
            check(body["input"] == "what day is it", body["input"])
        with settings(**WARM):
            body = ask(new_relay(), "what day is it")
            check(m.instructions() == body["instructions"], "warm instructions changed")
            check(f"[{m.now_note()}]" in body["input"], body["input"])
            check(body["input"].endswith("\n\nwhat day is it"), body["input"])
        m.NOW_NOTE = ""
        check(m.now_note() == "", "an empty note is not switched off")
    finally:
        m.NOW_NOTE = ""


test_every_run_carries_the_time_now()
test_the_desk_session_is_reused_and_the_instructions_never_change()
test_variable_notes_move_out_of_the_instructions()
test_a_busy_desk_session_gets_a_fresh_one_beside_it()
test_lookup_test_and_answer_runs_keep_their_own_sessions()
test_a_test_run_is_remembered_with_its_spool_files_id()
test_what_the_desk_session_did_not_see_is_told_to_its_next_turn()
test_rollover_after_idle_an_announcement_and_a_failed_first_post()
test_context_survives_the_rollover_on_the_second_and_third_desk_turn()
test_the_desk_session_rolls_over_after_its_turns_or_its_characters()
test_an_ignored_run_in_the_desk_session_rolls_it_over()
test_a_yes_follows_its_question_directly()
test_a_restart_starts_a_new_desk_session()
test_with_only_the_warm_switch_off_the_body_is_what_it_was_before()
test_the_defaults_are_warm_on_memory_off_reasoning_low()
test_the_reasoning_effort()
test_memory_block_holds_only_hits_above_the_score()
test_the_search_is_scoped_to_the_agents()
test_memory_is_for_new_requests_only_and_can_be_switched_off()
test_the_relay_is_not_locked_while_a_request_waits_for_its_search()
test_a_slow_memory_search_costs_at_most_the_wait_and_pauses_the_searches()
test_a_down_service_is_paid_for_once_and_logs_no_content()
print("ok: warm desk session, reasoning effort and memory pre-fetch")
